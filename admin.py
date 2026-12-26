# Owner-only bot and Mini App. Runs inside the main bot process.
import asyncio, os, re, sqlite3
from pathlib import Path
from aiohttp import web
from telegram import InlineKeyboardButton as Btn, InlineKeyboardMarkup as KB, WebAppInfo, MenuButtonWebApp
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, filters
import web as site

TOKEN = os.environ["ADMIN_BOT_TOKEN"]


async def decide_deposit(b, bot, dep, ok):
    with b.db:
        if not b.db.execute("UPDATE deposits SET status=? WHERE id=? AND status='pending'",
                            ("approved" if ok else "declined", dep)).rowcount:
            return "Already handled."
        user, cents, msg_id, utr = b.one("SELECT uid,cents,msg,utr FROM deposits WHERE id=?", dep)
        if ok:
            b.db.execute("UPDATE users SET bal=bal+? WHERE id=?", (cents, user))
    note = (f"✅ Payment successful. {b.usd(cents)} added." if ok else
            f"❌ Payment with UTR {utr} was declined. If you paid, contact Support.")
    try:
        await bot.edit_message_text(note, chat_id=user, message_id=msg_id)
    except TelegramError:
        pass
    await b.notify(bot, user, note)
    return "Approved." if ok else "Declined."


async def decide_order(b, bot, oid, action):
    old, new = {"ook": ("pending", "delivered"), "ono": ("pending", "rejected"),
                "odone": ("delivered", "completed")}[action]
    with b.db:
        if not b.db.execute("UPDATE orders SET status=? WHERE id=? AND status=?",
                            (new, oid, old)).rowcount:
            return "Already handled."
        user, d, e, price = b.one("SELECT uid,domain,email,price FROM orders WHERE id=?", oid)
        if action == "ono":
            b.db.execute("UPDATE users SET bal=bal+? WHERE id=?", (price, user))
            b.db.execute("DELETE FROM coupon_uses WHERE oid=?", (oid,))
    if action == "ook":
        await b.notify(bot, user, f"{d} has been sent to {e}.\n👉 Accept it on https://ola.cv using this email, "
                       "then tap the button below.",
                       KB([[Btn("Received, Accept", callback_data=f"accept:{oid}")]]))
    elif action == "ono":
        await b.notify(bot, user, f"Your order for {d} was rejected. {b.usd(price)} refunded.")
    return f"Order #{oid} {new}."


def build(b, main):
    url = b.WEBAPP_URL.rstrip("/") + "/admin"
    owner = filters.User(b.OWNER) & filters.ChatType.PRIVATE

    async def start(u, c):
        markup = KB([[Btn("Open Panel", web_app=WebAppInfo(url))]]) if b.WEBAPP_URL else None
        await u.message.reply_text("Admin bot. Alerts will arrive here.", reply_markup=markup)

    async def button(u, c):
        q = u.callback_query
        if q.from_user.id != b.OWNER:
            return
        await q.answer()
        action, _, num = q.data.partition(":")
        if action in ("dok", "dno"):
            result = await decide_deposit(b, main.bot, int(num), action == "dok")
        else:
            result = await decide_order(b, main.bot, int(num), action)
        await q.edit_message_text(f"{q.message.text}\n\n{result}")

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start, filters=owner))
    app.add_handler(CallbackQueryHandler(button))
    return app


def routes(server, b, main, panel):
    def rows(sql, *a):
        return [list(r) for r in b.db.execute(sql, a).fetchall()]

    async def broadcast(text):
        for (uid,) in rows("SELECT id FROM users"):
            await b.notify(main.bot, uid, text)
            await asyncio.sleep(0.05)

    async def handle(name, j):
        if name == "data":
            users, wallets = b.one("SELECT COUNT(*),COALESCE(SUM(bal),0) FROM users")
            done, sales = b.one("SELECT COUNT(*),COALESCE(SUM(price),0) FROM orders "
                                "WHERE status IN ('delivered','completed')")
            return {
                "stats": f"Users: {users} | Wallets: {b.usd(wallets)} | Orders done: {done} | Sales: {b.usd(sales)}",
                "deposits": rows("SELECT id,uid,inr,upi,utr FROM deposits WHERE status='pending' ORDER BY id LIMIT 30"),
                "orders": rows("SELECT id,uid,domain,email,status FROM orders "
                               "WHERE status IN ('pending','delivered') ORDER BY id LIMIT 30"),
                "coupons": rows("SELECT code,percent,max_uses FROM coupons"),
                "settings": {k: b.get(k) for k in b.DEFAULTS}}
        if name == "deposit":
            return {"ok": await decide_deposit(b, main.bot, int(j["id"]), j["ok"] is True)}
        if name == "order":
            return {"ok": await decide_order(b, main.bot, int(j["id"]), str(j["action"]))}
        if name == "setting":
            k, v = str(j["key"]), str(j["value"]).strip()
            if k in ("price_min", "price_max", "list_price", "max_cost", "rate"):
                valid = v.isdigit() and 0 < int(v) < 1000000
            elif k in ("upi", "crypto", "maintenance"):
                valid = v in ("0", "1")
            elif k == "upi_ids":
                ids = v.split()
                valid = len(ids) <= 5 and all(re.fullmatch(r"[\w.\-]+@[A-Za-z]+", i) for i in ids)
                v = "\n".join(ids)
            elif k == "channel":
                valid = v == "" or bool(re.fullmatch(r"@[A-Za-z]\w{3,31}", v))
            elif k == "support":
                if re.fullmatch(r"@[A-Za-z]\w{3,31}", v):
                    v = "https://t.me/" + v[1:]
                valid = v == "" or bool(re.fullmatch(r"https://t\.me/[\w+/-]{4,64}", v))
            else:
                valid = k == "terms" and 0 < len(v) <= 3500
            if not valid:
                return {"error": "Invalid value."}
            b.put(k, v)
            return {"ok": "Saved."}
        if name == "coupon":
            code = str(j["code"]).strip().upper()
            pct, uses = int(j.get("percent") or 0), int(j.get("uses") or 0)
            if not re.fullmatch(r"[A-Z0-9]{3,20}", code) or not 0 <= pct <= 90:
                return {"error": "Code: 3-20 letters or digits. Discount: 1-90."}
            with b.db:
                if pct and uses > 0:
                    b.db.execute("INSERT OR REPLACE INTO coupons VALUES(?,?,?)", (code, pct, uses))
                else:
                    b.db.execute("DELETE FROM coupons WHERE code=?", (code,))
            return {"ok": "Coupon saved." if pct and uses > 0 else "Coupon removed."}
        if name == "broadcast":
            text = str(j["text"]).strip()[:3500]
            if not text:
                return {"error": "Empty message."}
            panel.create_task(broadcast(text))
            return {"ok": "Broadcast started."}
        if name == "backup":
            copy = sqlite3.connect("/tmp/backup.db")
            b.db.backup(copy)
            copy.close()
            with open("/tmp/backup.db", "rb") as f:
                await panel.bot.send_document(b.OWNER, f, filename="backup.db")
            return {"ok": "Backup sent to admin bot."}

        uid = int(j["uid"])  # everything below is about one user
        row = b.one("SELECT bal FROM users WHERE id=?", uid)
        if not row:
            return {"error": "User not found."}
        if name == "balance":
            delta = round(float(j["amount"]) * 100)
            if not 0 < abs(delta) <= 10_000_000:
                return {"error": "Invalid amount."}
            with b.db:
                if not b.db.execute("UPDATE users SET bal=bal+? WHERE id=? AND bal+?>=0",
                                    (delta, uid, delta)).rowcount:
                    return {"error": "Insufficient balance."}
                b.db.execute("INSERT INTO ledger(uid,cents) VALUES(?,?)", (uid, delta))
            await b.notify(main.bot, uid, f"Your wallet was updated. Balance: {b.usd(b.balance(uid))}")
        elif name in ("ban", "unban"):
            with b.db:
                b.db.execute("INSERT OR IGNORE INTO banned VALUES(?)" if name == "ban"
                             else "DELETE FROM banned WHERE id=?", (uid,))
        elif name == "message":
            sent = await b.notify(main.bot, uid, f"Support: {str(j['text'])[:3500]}")
            return {"ok": "Sent."} if sent else {"error": "Could not send."}
        elif name != "user":
            return {"error": "Unknown action."}
        banned = "yes" if b.one("SELECT 1 FROM banned WHERE id=?", uid) else "no"
        history = rows("SELECT id,domain,status FROM orders WHERE uid=? ORDER BY id DESC LIMIT 10", uid)
        return {"ok": f"User {uid} | Wallet {b.usd(b.balance(uid))} | Banned: {banned}\n"
                      + "\n".join(f"#{i} {d} - {s}" for i, d, s in history)}

    async def api(req):
        if site.user_id(req.headers.get("X-Init-Data", ""), TOKEN) != b.OWNER:
            return web.json_response({"error": "Not allowed."}, status=403)
        try:
            out = await handle(req.match_info["name"], await req.json())
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            out = {"error": "Invalid input."}
        return web.json_response(out)

    async def page(_):
        return web.FileResponse(Path(__file__).with_name("admin.html"))

    server.add_routes([web.get("/admin", page), web.post("/api/admin/{name}", api)])
