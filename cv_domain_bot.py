# .cv domain selling bot (Railway)
# Variables: BOT_TOKEN, OWNER_ID, NAMESILO_KEY, OXAPAY_KEY
# Volume mount /data, start command: python cv_domain_bot.py
# Owner panel: /admin
import os, re, sqlite3, secrets, asyncio
import httpx
from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as KB, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

TOKEN = os.environ["BOT_TOKEN"]
OWNER = int(os.environ["OWNER_ID"])
NAMESILO = os.environ["NAMESILO_KEY"]
OXAPAY = os.environ["OXAPAY_KEY"]

DEFAULTS = {
    "price": "350",        # selling price in cents
    "rate": "101",         # INR per 1 USD for UPI
    "max_cost": "1000",    # max NameSilo cost in cents
    "upi_ids": "", "upi": "1", "crypto": "1", "maintenance": "0",
    "terms": "Domains are registered for 1 year. Renewal is not included. "
             "Rejected orders are refunded to your wallet.",
}


def usd(cents):
    return f"${cents / 100:.2f}"


db = sqlite3.connect(os.getenv("DB_PATH", "/data/bot.db"))
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, bal INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, uid INTEGER, gateway TEXT,
  cents INTEGER, inr INTEGER, track TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, uid INTEGER, domain TEXT,
  email TEXT, price INTEGER, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS banned(id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY, uid INTEGER, cents INTEGER,
  at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS deposits(id INTEGER PRIMARY KEY, uid INTEGER, upi TEXT,
  cents INTEGER, inr INTEGER, utr TEXT, msg INTEGER, status TEXT DEFAULT 'waiting');
CREATE UNIQUE INDEX IF NOT EXISTS utr_once ON deposits(utr) WHERE status!='declined';
""")


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def get(key):
    row = one("SELECT v FROM settings WHERE k=?", key)
    return row[0] if row else DEFAULTS[key]


def put(key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, str(value)))


def balance(uid):
    with db:
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    return one("SELECT bal FROM users WHERE id=?", uid)[0]


def blocked(uid):
    """Returns a message if this user may not use the bot right now."""
    if uid == OWNER:
        return None
    if one("SELECT 1 FROM banned WHERE id=?", uid):
        return "You are banned from using this bot."
    if get("maintenance") == "1":
        return "The bot is under maintenance. Please try again later."
    return None


async def notify(bot, chat_id, text, markup=None):
    try:
        await bot.send_message(chat_id, text, reply_markup=markup)
        return True
    except TelegramError:
        return False


# ---------- external APIs ----------
async def is_available(domain):
    """True = free and within max cost, False = taken/premium, None = could not check."""
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get("https://www.namesilo.com/api/checkRegisterAvailability",
                            params={"version": 1, "type": "json", "key": NAMESILO, "domains": domain})
        reply = r.json()["reply"]
        if str(reply["code"]) != "300":
            return None
        found = reply.get("available") or []
        if isinstance(found, dict):
            found = found.get("domain", found)
        if isinstance(found, dict):
            found = [found]
        for d in found:
            if d.get("domain") == domain:
                return (int(d.get("premium", 1)) == 0
                        and float(d["price"]) * 100 <= int(get("max_cost")))
        return False if reply.get("unavailable") else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None


async def create_payment(pid, cents):
    """Crypto invoice. Returns (payment_url, track_id)."""
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post("https://api.oxapay.com/v1/payment/invoice",
                         headers={"merchant_api_key": OXAPAY},
                         json={"amount": cents / 100, "currency": "USD", "lifetime": 30,
                               "under_paid_coverage": 0, "order_id": pid})
        data = r.json()["data"]
        return data["payment_url"], str(data["track_id"])


async def is_paid(track, cents):
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.get(f"https://api.oxapay.com/v1/payment/{track}",
                        headers={"merchant_api_key": OXAPAY})
        d = r.json()["data"]
        return str(d["status"]).lower() == "paid" and float(d["amount"]) >= cents / 100


async def late_notice(bot, dep, delay=300):
    await asyncio.sleep(delay)
    row = one("SELECT uid,msg FROM deposits WHERE id=? AND status='pending'", dep)
    if row:
        try:
            await bot.edit_message_text(
                "Your payment is not confirmed yet. It is still pending, so please do not pay again. "
                "Contact admin using the Support button.", chat_id=row[0], message_id=row[1],
                reply_markup=MENU)
        except TelegramError:
            pass


# ---------- user commands ----------
def button_of(label, key):
    return Btn(label, callback_data=f"m:{key}")


MENU = KB([[button_of("🔍 Search", "search"), button_of("➕ Add Funds", "add")],
           [button_of("💰 Wallet", "wallet"), button_of("📦 My Orders", "orders")],
           [button_of("💬 Support", "support"), button_of("📝 Terms", "terms")]])


async def ask_method(message, amt):
    row = []
    if get("upi") == "1":
        row.append(Btn(f"UPI (₹{amt * int(get('rate'))})", callback_data=f"zap:{amt}"))
    if get("crypto") == "1":
        row.append(Btn("Crypto", callback_data=f"oxa:{amt}"))
    if not row:
        return await message.reply_text("Payments are currently disabled.")
    await message.reply_text(f"How would you like to add ${amt}?", reply_markup=KB([row]))


async def menu_tap(message, uid, c, choice):
    reply = message.reply_text
    c.user_data.clear()
    if choice == "terms":
        return await reply(get("terms"), reply_markup=MENU)
    if msg := blocked(uid):
        return await reply(msg)
    if choice == "search":
        c.user_data["step"] = "search"
        return await reply("Send the name you want, e.g. johnsmith.cv")
    if choice == "add":
        return await reply("Choose an amount, or type /add AMOUNT", reply_markup=KB([[
            Btn(f"${n}", callback_data=f"amt:{n}") for n in (4, 5, 10, 20)]]))
    if choice == "wallet":
        return await reply(f"Wallet: {usd(balance(uid))}", reply_markup=MENU)
    if choice == "orders":
        rows = db.execute("SELECT id,domain,status FROM orders WHERE uid=? "
                          "ORDER BY id DESC LIMIT 10", (uid,)).fetchall()
        return await reply("\n".join(f"#{i} {d} - {st}" for i, d, st in rows) or "No orders yet.",
                           reply_markup=MENU)
    if choice == "support":
        c.user_data["step"] = "support"
        await reply("Type your message for support.")


async def start(u: Update, c):
    uid = u.effective_user.id
    bal = balance(uid)
    c.user_data.clear()
    if msg := blocked(uid):
        return await u.message.reply_text(msg)
    # removes the old bottom keyboard for existing users
    await u.message.reply_text("Welcome!", reply_markup=ReplyKeyboardRemove())
    await u.message.reply_text(
        f".cv domains for {usd(int(get('price')))} (1 year)\nWallet: {usd(bal)}",
        reply_markup=MENU)


async def terms(u: Update, c):
    await u.message.reply_text(get("terms"))


async def add(u: Update, c):
    if msg := blocked(u.effective_user.id):
        return await u.message.reply_text(msg)
    a = c.args
    if len(a) != 1 or not re.fullmatch(r"[1-9]\d{0,2}", a[0]):
        return await u.message.reply_text("Usage: /add 5 (1 to 999 USD)")
    await ask_method(u.message, int(a[0]))


async def text(u: Update, c):
    uid, raw = u.effective_user.id, u.message.text.strip()
    if uid == OWNER and c.user_data.get("wait"):
        return await admin_input(u, c, raw)
    step = c.user_data.get("step")
    if not step:
        return  # ignore any text unless a button asked for it
    if msg := blocked(uid):
        return await u.message.reply_text(msg)
    balance(uid)

    if step == "utr":
        if not re.fullmatch(r"\d{12}", raw):
            return await u.message.reply_text("Send the 12 digit UTR number only.")
        dep = c.user_data.get("dep")
        try:
            with db:
                ok = db.execute("UPDATE deposits SET utr=?, status='pending' "
                                "WHERE id=? AND uid=? AND status='waiting'", (raw, dep, uid)).rowcount
        except sqlite3.IntegrityError:
            return await u.message.reply_text("This UTR has already been submitted.")
        c.user_data.clear()
        if not ok:
            return
        wait = await u.message.reply_text("⏳ Processing... your payment is being verified.")
        with db:
            db.execute("UPDATE deposits SET msg=? WHERE id=?", (wait.message_id, dep))
        upi, inr, cents = one("SELECT upi,inr,cents FROM deposits WHERE id=?", dep)
        await notify(c.bot, OWNER,
                     f"UPI deposit #{dep}\nUser: {uid}\nAmount: ₹{inr} ({usd(cents)})\n"
                     f"UPI ID: {upi}\nUTR: {raw}\nCheck your bank before approving.",
                     KB([[Btn("Approve", callback_data=f"dok:{dep}"),
                          Btn("Decline", callback_data=f"dno:{dep}")]]))
        c.application.create_task(late_notice(c.bot, dep))
        return

    if step == "support":
        c.user_data.pop("step")
        sent = await notify(c.bot, OWNER, f"Support message from {uid}:\n\n{raw[:3500]}\n\n"
                                          f"Reply with: /reply {uid} your message")
        return await u.message.reply_text("Sent to support." if sent else "Could not send, try again.",
                                          reply_markup=MENU)
    msg = raw.lower()

    if step == "email":
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", msg):
            return await u.message.reply_text("Invalid email, please send it again.")
        c.user_data["email"] = msg
        c.user_data.pop("step")
        return await u.message.reply_text(
            f"Domain: {c.user_data['domain']}\nEmail: {msg}\nPrice: {usd(int(get('price')))}",
            reply_markup=KB([[Btn("Place order", callback_data="buy")]]))

    name = msg.removesuffix(".cv")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        return await u.message.reply_text("Send a .cv name only, e.g. johnsmith.cv")
    domain = name + ".cv"
    free = await is_available(domain)
    if free is None:
        return await u.message.reply_text("Could not check right now. Please try again shortly.")
    if not free:
        return await u.message.reply_text(f"{domain} is not available (taken or premium).")
    c.user_data.clear()
    c.user_data["domain"] = domain
    c.user_data["step"] = "email"
    await u.message.reply_text(
        f"{domain} is available!\nPrice: {usd(int(get('price')))} (1 year)\n\n"
        "Send your email address to order.")


# ---------- admin panel ----------
def menu():
    def flag(k):
        return "ON" if get(k) == "1" else "OFF"

    def b(label, key):
        return Btn(label, callback_data=f"a:{key}")

    return KB([
        [b("📊 Stats", "stats"), b("📦 Orders", "orders")],
        [b("➕ Add balance", "addbal"), b("➖ Deduct", "subbal")],
        [b("👤 User info", "user"), b("💳 Payments", "pays")],
        [b("🚫 Ban", "ban"), b("✅ Unban", "unban")],
        [b("💲 Price", "price"), b("₹ UPI rate", "rate")],
        [b("Max cost", "max_cost"), b("📝 Terms", "terms")],
        [b("🏦 UPI IDs", "upi_ids"), b("⏳ Pending UPI", "deps")],
        [b(f"UPI: {flag('upi')}", "t_upi"), b(f"Crypto: {flag('crypto')}", "t_crypto")],
        [b(f"Maintenance: {flag('maintenance')}", "t_maintenance")],
        [b("📢 Broadcast", "cast"), b("💾 Backup", "backup")],
    ])


PROMPTS = {
    "addbal": "Send: USER_ID AMOUNT  (e.g. 123456789 5.50)",
    "subbal": "Send: USER_ID AMOUNT to deduct",
    "user": "Send the user ID",
    "ban": "Send the user ID to ban",
    "unban": "Send the user ID to unban",
    "price": "Send the new selling price in USD (e.g. 6.99)",
    "rate": "Send the new INR rate per 1 USD (whole number)",
    "max_cost": "Send the max NameSilo cost in USD you will accept",
    "terms": "Send the new terms text",
    "upi_ids": "Send 1 to 5 UPI IDs, one per line. This replaces the old list.",
    "cast": "Send the broadcast message",
}


def cents_from(s):
    if not re.fullmatch(r"\d{1,5}(\.\d{1,2})?", s):
        return None
    return round(float(s) * 100) or None


async def admin(u: Update, c):
    if u.effective_user.id != OWNER:
        return
    c.user_data.pop("wait", None)
    c.user_data.pop("confirm", None)
    await u.message.reply_text("Admin panel", reply_markup=menu())


async def cancel(u: Update, c):
    c.user_data.pop("wait", None)
    c.user_data.pop("confirm", None)
    await u.message.reply_text("Cancelled.")


async def reply_user(u: Update, c):
    if u.effective_user.id != OWNER:
        return
    a = u.message.text.split(maxsplit=2)
    if len(a) != 3 or not a[1].isdigit():
        return await u.message.reply_text("Usage: /reply USER_ID message")
    sent = await notify(c.bot, int(a[1]), f"Support: {a[2]}")
    await u.message.reply_text("Sent." if sent else "Could not send.")


async def ask_confirm(u, c, data, question):
    token = secrets.token_hex(3)
    c.user_data["confirm"] = (token, data)
    await u.message.reply_text(question, reply_markup=KB([[
        Btn("Confirm", callback_data=f"a:yes-{token}"),
        Btn("Cancel", callback_data="a:no")]]))


async def admin_input(u, c, raw):
    key = c.user_data.pop("wait")
    reply = u.message.reply_text

    if key in ("addbal", "subbal"):
        parts = raw.split()
        cents = cents_from(parts[1]) if len(parts) == 2 else None
        if not cents or not re.fullmatch(r"\d{1,15}", parts[0]):
            return await reply("Wrong format. Open /admin and try again.")
        uid = int(parts[0])
        row = one("SELECT bal FROM users WHERE id=?", uid)
        if not row:
            return await reply("User not found. They must /start the bot first.")
        delta = cents if key == "addbal" else -cents
        return await ask_confirm(u, c, ("bal", uid, delta),
                                 f"User {uid}\nWallet: {usd(row[0])}\n"
                                 f"Change: {'+' if delta > 0 else '-'}{usd(cents)}")
    if key == "cast":
        return await ask_confirm(u, c, ("cast", raw), f"Send this to all users?\n\n{raw[:3500]}")
    if key in ("user", "ban", "unban"):
        if not re.fullmatch(r"\d{1,15}", raw):
            return await reply("Invalid user ID.")
        uid = int(raw)
        if key == "user":
            row = one("SELECT bal FROM users WHERE id=?", uid)
            if not row:
                return await reply("User not found.")
            orders = db.execute("SELECT id,domain,status FROM orders WHERE uid=? "
                                "ORDER BY id DESC LIMIT 15", (uid,)).fetchall()
            banned = "yes" if one("SELECT 1 FROM banned WHERE id=?", uid) else "no"
            lines = [f"#{i} {d} - {s}" for i, d, s in orders]
            return await reply(f"User {uid}\nWallet: {usd(row[0])}\nBanned: {banned}\n"
                               + "\n".join(lines))
        if uid == OWNER:
            return await reply("You cannot ban yourself.")
        with db:
            db.execute("INSERT OR IGNORE INTO banned VALUES(?)" if key == "ban"
                       else "DELETE FROM banned WHERE id=?", (uid,))
        return await reply(f"User {uid} {key}ned.")
    if key in ("price", "max_cost"):
        cents = cents_from(raw)
        if not cents:
            return await reply("Invalid amount.")
        put(key, cents)
    elif key == "rate":
        if not re.fullmatch(r"[1-9]\d{1,3}", raw):
            return await reply("Invalid rate.")
        put(key, raw)
    elif key == "upi_ids":
        ids = raw.split()
        if len(ids) > 5 or not all(re.fullmatch(r"[\w.\-]+@[A-Za-z]+", i) for i in ids):
            return await reply("Invalid. Send up to 5 valid UPI IDs.")
        put(key, "\n".join(ids))
    elif key == "terms":
        put(key, raw[:3500])
    await reply("Saved.", reply_markup=menu())


async def admin_button(q, c, key):
    send = q.message.reply_text

    if key in PROMPTS:
        c.user_data["wait"] = key
        return await send(PROMPTS[key] + "\n/cancel to stop")
    if key.startswith("t_"):
        k = key[2:]
        put(k, "0" if get(k) == "1" else "1")
        return await q.edit_message_reply_markup(menu())
    if key == "no":
        c.user_data.pop("confirm", None)
        return await q.edit_message_text("Cancelled.")
    if key.startswith("yes-"):
        token, data = c.user_data.get("confirm", (None, None))
        if token != key[4:]:
            return await q.edit_message_text("This request has expired.")
        c.user_data.pop("confirm")
        if data[0] == "bal":
            _, uid, delta = data
            with db:
                ok = db.execute("UPDATE users SET bal=bal+? WHERE id=? AND bal+?>=0",
                                (delta, uid, delta)).rowcount
                if ok:
                    db.execute("INSERT INTO ledger(uid,cents) VALUES(?,?)", (uid, delta))
            if not ok:
                return await q.edit_message_text("Failed: insufficient wallet balance.")
            await notify(c.bot, uid, f"Your wallet was updated by admin. Balance: {usd(balance(uid))}")
            return await q.edit_message_text(f"Done. User {uid} wallet: {usd(balance(uid))}")
        await q.edit_message_text("Broadcasting...")
        sent = 0
        for (uid,) in db.execute("SELECT id FROM users").fetchall():
            sent += await notify(c.bot, uid, data[1])
            await asyncio.sleep(0.05)
        return await send(f"Broadcast sent to {sent} users.")
    if key == "deps":
        rows = db.execute("SELECT id,uid,inr,upi,utr FROM deposits WHERE status='pending' "
                          "ORDER BY id LIMIT 10").fetchall()
        for dep, uid, inr, upi, utr in rows:
            await send(f"UPI deposit #{dep}\nUser: {uid}\nAmount: ₹{inr}\nUPI ID: {upi}\nUTR: {utr}",
                       reply_markup=KB([[Btn("Approve", callback_data=f"dok:{dep}"),
                                         Btn("Decline", callback_data=f"dno:{dep}")]]))
        return None if rows else await send("No pending UPI deposits.")
    if key == "stats":
        users, wallets = one("SELECT COUNT(*), COALESCE(SUM(bal),0) FROM users")
        done, sales = one("SELECT COUNT(*), COALESCE(SUM(price),0) FROM orders "
                          "WHERE status IN ('delivered','completed')")
        pending = one("SELECT COUNT(*) FROM orders WHERE status='pending'")[0]
        deposits = one("SELECT COALESCE(SUM(cents),0) FROM payments WHERE status='paid'")[0]
        deposits += one("SELECT COALESCE(SUM(cents),0) FROM deposits WHERE status='approved'")[0]
        manual = one("SELECT COALESCE(SUM(cents),0) FROM ledger")[0]
        return await send(f"Users: {users}\nWallet total: {usd(wallets)}\n"
                          f"Deposits: {usd(deposits)}\nManual adjustments: {usd(manual)}\n"
                          f"Delivered orders: {done}\nSales: {usd(sales)}\nPending orders: {pending}")
    if key == "orders":
        rows = db.execute("SELECT id,uid,domain,email,status FROM orders "
                          "WHERE status IN ('pending','delivered') ORDER BY id LIMIT 10").fetchall()
        if not rows:
            return await send("No open orders.")
        for oid, uid, d, e, status in rows:
            buttons = ([Btn("Success", callback_data=f"ook:{oid}"),
                        Btn("Reject + Refund", callback_data=f"ono:{oid}")]
                       if status == "pending" else
                       [Btn("Mark completed", callback_data=f"odone:{oid}")])
            await send(f"Order #{oid} ({status})\nUser: {uid}\nDomain: {d}\nEmail: {e}",
                       reply_markup=KB([buttons]))
        return
    if key == "pays":
        rows = db.execute("SELECT uid,gateway,cents,status,id FROM payments "
                          "ORDER BY rowid DESC LIMIT 15").fetchall()
        return await send("\n".join(f"{u} | {g} | {usd(a)} | {s} | {p}"
                                    for u, g, a, s, p in rows) or "No payments yet.")
    if key == "backup":
        db.commit()
        path = "/tmp/backup.db"
        copy = sqlite3.connect(path)
        db.backup(copy)
        copy.close()
        with open(path, "rb") as f:
            await c.bot.send_document(OWNER, f, filename="backup.db")


# ---------- buttons ----------
async def button(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    uid = q.from_user.id
    await q.answer()
    action, _, num = q.data.partition(":")

    if q.message.chat.type != "private":
        return
    if action == "m":
        c.user_data.pop("wait", None)
        return await menu_tap(q.message, uid, c, num)

    if action == "a":
        if uid == OWNER:
            await admin_button(q, c, num)
        return

    if action in ("zap", "oxa", "buy", "amt") and (msg := blocked(uid)):
        return await c.bot.send_message(uid, msg)

    if action == "amt":
        c.user_data.pop("step", None)
        return await ask_method(q.message, int(num))

    if action == "zap":
        ids = get("upi_ids").split()
        if get("upi") != "1" or not ids:
            return await q.edit_message_text("UPI is not available right now.")
        upi = secrets.choice(ids)
        inr = int(num) * int(get("rate"))
        balance(uid)
        with db:
            dep = db.execute("INSERT INTO deposits(uid,upi,cents,inr) VALUES(?,?,?,?)",
                             (uid, upi, int(num) * 100, inr)).lastrowid
        c.user_data.clear()
        c.user_data.update(step="utr", dep=dep)
        return await q.edit_message_text(
            f"Pay ₹{inr} to this UPI ID:\n<code>{upi}</code>\n\n"
            "After paying, send the 12 digit UTR number here.", parse_mode="HTML")

    if action == "oxa":
        if get("crypto") != "1":
            return await q.edit_message_text("This payment method is disabled.")
        cents = int(num) * 100
        pid = f"cv{uid}{secrets.token_hex(4)}"
        try:
            url, track = await create_payment(pid, cents)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return await q.edit_message_text("Could not create a payment link. Try again later.")
        balance(uid)
        with db:
            db.execute("INSERT INTO payments(id,uid,gateway,cents,inr,track) VALUES(?,?,?,?,?,?)",
                       (pid, uid, action, cents, 0, track))
        return await q.edit_message_text(
            "After paying, tap 'Check'.",
            reply_markup=KB([[Btn("Pay", url=url)], [Btn("Check", callback_data=f"chk:{pid}")]]))

    if action == "chk":
        row = one("SELECT track,cents FROM payments "
                  "WHERE id=? AND uid=? AND gateway='oxa' AND status='pending'", num, uid)
        if not row:
            return
        try:
            paid = await is_paid(*row)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            paid = False
        if not paid:
            return await c.bot.send_message(uid, "Payment not confirmed yet. Tap Check again shortly.")
        with db:
            ok = db.execute("UPDATE payments SET status='paid' WHERE id=? AND status='pending'",
                            (num,)).rowcount
            if ok:
                db.execute("UPDATE users SET bal=bal+? WHERE id=?", (row[1], uid))
        return await q.edit_message_text(f"Funds added. Wallet: {usd(balance(uid))}")

    if action == "buy":
        d, e = c.user_data.get("domain"), c.user_data.get("email")
        if not d or not e:
            return await q.edit_message_text("Please search again.")
        if one("SELECT 1 FROM orders WHERE domain=? AND status!='rejected'", d):
            return await q.edit_message_text("An order for this domain already exists.")
        free = await is_available(d)  # second check, right before charging
        if free is None:
            return await c.bot.send_message(uid, "Could not verify the domain. Tap the button again shortly.")
        if not free:
            c.user_data.clear()
            return await q.edit_message_text(f"{d} is no longer available. You have not been charged.")
        price = int(get("price"))
        balance(uid)
        with db:
            paid = db.execute("UPDATE users SET bal=bal-? WHERE id=? AND bal>=?",
                              (price, uid, price)).rowcount
            if paid:
                oid = db.execute("INSERT INTO orders(uid,domain,email,price) VALUES(?,?,?,?)",
                                 (uid, d, e, price)).lastrowid
        if not paid:
            return await c.bot.send_message(uid, "Insufficient balance. Use /add, then tap the button again.")
        c.user_data.clear()
        await notify(c.bot, OWNER,
                     f"Order #{oid}\nUser: {uid}\nDomain: {d}\nEmail: {e}\nPaid: {usd(price)}\n"
                     "Buy and transfer the domain, then tap Success.",
                     KB([[Btn("Success", callback_data=f"ook:{oid}"),
                          Btn("Reject + Refund", callback_data=f"ono:{oid}")]]))
        return await q.edit_message_text(f"Order #{oid} placed.")

    if action == "accept":
        with db:
            ok = db.execute("UPDATE orders SET status='completed' WHERE id=? AND uid=? AND status='delivered'",
                            (num, uid)).rowcount
        if ok:
            await q.edit_message_text("Order complete. Thank you!")
            await notify(c.bot, OWNER, f"Order #{num}: buyer accepted.")
        return

    if uid != OWNER:
        return
    if action in ("dok", "dno"):
        with db:
            ok = db.execute("UPDATE deposits SET status=? WHERE id=? AND status='pending'",
                            ("approved" if action == "dok" else "declined", num)).rowcount
            if not ok:
                return
            user, cents, msg_id, utr = one("SELECT uid,cents,msg,utr FROM deposits WHERE id=?", num)
            if action == "dok":
                db.execute("UPDATE users SET bal=bal+? WHERE id=?", (cents, user))
        note = (f"✅ Payment successful. {usd(cents)} added. Wallet: {usd(balance(user))}"
                if action == "dok" else
                f"❌ Payment with UTR {utr} was declined. If you paid, contact admin via Support.")
        try:
            await c.bot.edit_message_text(note, chat_id=user, message_id=msg_id, reply_markup=MENU)
        except TelegramError:
            pass
        await notify(c.bot, user, note)  # edits do not send a notification
        return await q.edit_message_text(
            q.message.text + ("\n\n✔ Approved" if action == "dok" else "\n\n✖ Declined"))
    if action == "odone":
        with db:
            ok = db.execute("UPDATE orders SET status='completed' WHERE id=? AND status='delivered'",
                            (num,)).rowcount
        if not ok:
            return
    elif action in ("ook", "ono"):
        with db:
            ok = db.execute("UPDATE orders SET status=? WHERE id=? AND status='pending'",
                            ("delivered" if action == "ook" else "rejected", num)).rowcount
            if not ok:
                return
            user, d, e, price = one("SELECT uid,domain,email,price FROM orders WHERE id=?", num)
            if action == "ono":
                db.execute("UPDATE users SET bal=bal+? WHERE id=?", (price, user))
        if action == "ook":
            await notify(c.bot, user, f"{d} has been transferred to {e}. Check your email, then accept.",
                         KB([[Btn("Received, Accept", callback_data=f"accept:{num}")]]))
        else:
            await notify(c.bot, user, f"Your order for {d} was rejected. {usd(price)} refunded to your wallet.")
    else:
        return
    await q.edit_message_text(q.message.text + "\n\n✔ Done")


app = Application.builder().token(TOKEN).build()
for cmd, fn in (("start", start), ("add", add), ("terms", terms),
                ("admin", admin), ("cancel", cancel), ("reply", reply_user)):
    app.add_handler(CommandHandler(cmd, fn, filters=filters.ChatType.PRIVATE))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, text))
app.add_handler(CallbackQueryHandler(button))
app.run_polling()
