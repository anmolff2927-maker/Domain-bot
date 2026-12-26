# .cv domain selling bot (Railway)
# Variables: BOT_TOKEN, OWNER_ID, NAMESILO_KEY, OXAPAY_KEY
# Volume mount /data, start command: python cv_domain_bot.py
# Owner panel: /admin
import os, re, sqlite3, secrets, asyncio, sys
import httpx
import web
from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as KB, ReplyKeyboardRemove, WebAppInfo, MenuButtonWebApp
from telegram.error import TelegramError
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

TOKEN = os.environ["BOT_TOKEN"]
OWNER = int(os.environ["OWNER_ID"])
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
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
CREATE TABLE IF NOT EXISTS coupons(code TEXT PRIMARY KEY, percent INTEGER, max_uses INTEGER);
CREATE TABLE IF NOT EXISTS coupon_uses(code TEXT, uid INTEGER, oid INTEGER, UNIQUE(code, uid));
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


# ---------- shared by bot and Mini App ----------
def price_for(uid, code):
    """Price in cents, or None if the coupon cannot be used."""
    price = int(get("price"))
    if not code:
        return price
    row = one("SELECT percent,max_uses FROM coupons WHERE code=?", code)
    if (not row or one("SELECT 1 FROM coupon_uses WHERE code=? AND uid=?", code, uid)
            or one("SELECT COUNT(*) FROM coupon_uses WHERE code=?", code)[0] >= row[1]):
        return None
    return price * (100 - row[0]) // 100


async def place_order(bot, uid, d, e, code=""):
    """Returns (order_id or None, message)."""
    free = await is_available(d)  # second check, right before charging
    if free is None:
        return None, "Could not verify the domain. Try again shortly."
    if not free:
        return None, f"{d} is no longer available. You have not been charged."
    if one("SELECT 1 FROM orders WHERE domain=? AND status!='rejected'", d):
        return None, "An order for this domain already exists."
    price = price_for(uid, code)
    if price is None:
        return None, "Invalid or used coupon."
    balance(uid)
    with db:
        if not db.execute("UPDATE users SET bal=bal-? WHERE id=? AND bal>=?",
                          (price, uid, price)).rowcount:
            return None, "Insufficient balance. Add funds and try again."
        oid = db.execute("INSERT INTO orders(uid,domain,email,price) VALUES(?,?,?,?)",
                         (uid, d, e, price)).lastrowid
        if code:
            db.execute("INSERT INTO coupon_uses VALUES(?,?,?)", (code, uid, oid))
    await notify(bot, OWNER,
                 f"Order #{oid}\nUser: {uid}\nDomain: {d}\nEmail: {e}\nPaid: {usd(price)}\n"
                 f"Coupon: {code or '-'}\nBuy and transfer the domain, then tap Success.",
                 KB([[Btn("Success", callback_data=f"ook:{oid}"),
                      Btn("Reject + Refund", callback_data=f"ono:{oid}")]]))
    return oid, f"Order #{oid} placed."


def new_deposit(uid, amt):
    ids = get("upi_ids").split()
    if get("upi") != "1" or not ids:
        return None
    upi, inr = secrets.choice(ids), amt * int(get("rate"))
    balance(uid)
    with db:
        dep = db.execute("INSERT INTO deposits(uid,upi,cents,inr) VALUES(?,?,?,?)",
                         (uid, upi, amt * 100, inr)).lastrowid
    return dep, upi, inr


async def submit_utr(app, uid, dep, utr):
    """Returns an error message, or None on success."""
    if not re.fullmatch(r"[0-9]{12}", utr):
        return "Send the 12 digit UTR number only."
    try:
        with db:
            ok = db.execute("UPDATE deposits SET utr=?, status='pending' "
                            "WHERE id=? AND uid=? AND status='waiting'", (utr, dep, uid)).rowcount
    except sqlite3.IntegrityError:
        return "This UTR has already been submitted."
    if not ok:
        return "This payment request is no longer open."
    upi, inr, cents = one("SELECT upi,inr,cents FROM deposits WHERE id=?", dep)
    try:
        wait = await app.bot.send_message(uid, "⏳ Processing... your payment is being verified.")
        with db:
            db.execute("UPDATE deposits SET msg=? WHERE id=?", (wait.message_id, dep))
    except TelegramError:
        pass
    await notify(app.bot, OWNER,
                 f"UPI deposit #{dep}\nUser: {uid}\nAmount: ₹{inr} ({usd(cents)})\n"
                 f"UPI ID: {upi}\nUTR: {utr}\nCheck your bank before approving.",
                 KB([[Btn("Approve", callback_data=f"dok:{dep}"),
                      Btn("Decline", callback_data=f"dno:{dep}")]]))
    app.create_task(late_notice(app.bot, dep))


async def new_crypto(uid, amt):
    pid = f"cv{uid}{secrets.token_hex(4)}"
    url, track = await create_payment(pid, amt * 100)
    balance(uid)
    with db:
        db.execute("INSERT INTO payments(id,uid,gateway,cents,inr,track) VALUES(?,?,?,?,?,?)",
                   (pid, uid, "oxa", amt * 100, 0, track))
    return url, pid


async def check_crypto(uid, pid):
    row = one("SELECT track,cents FROM payments "
              "WHERE id=? AND uid=? AND gateway='oxa' AND status='pending'", pid, uid)
    if not row:
        return False
    try:
        if not await is_paid(*row):
            return False
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return False
    with db:
        ok = db.execute("UPDATE payments SET status='paid' WHERE id=? AND status='pending'",
                        (pid,)).rowcount
        if ok:
            db.execute("UPDATE users SET bal=bal+? WHERE id=?", (row[1], uid))
    return bool(ok)


async def coupon(u: Update, c):
    """/coupon CODE PERCENT MAXUSES | /coupon CODE off | /coupon"""
    if u.effective_user.id != OWNER:
        return
    a, reply = c.args, u.message.reply_text
    if len(a) == 2 and a[1].lower() == "off":
        with db:
            db.execute("DELETE FROM coupons WHERE code=?", (a[0].upper(),))
        return await reply("Coupon removed.")
    if (len(a) == 3 and re.fullmatch(r"[A-Za-z0-9]{3,20}", a[0]) and a[1].isdigit()
            and a[2].isdigit() and 1 <= int(a[1]) <= 90):
        with db:
            db.execute("INSERT OR REPLACE INTO coupons VALUES(?,?,?)",
                       (a[0].upper(), int(a[1]), int(a[2])))
        return await reply("Coupon saved.")
    rows = db.execute("SELECT code,percent,max_uses FROM coupons").fetchall()
    await reply("Usage: /coupon SAVE10 10 50 (percent, max uses) or /coupon SAVE10 off\n\n"
                + "\n".join(f"{k}: {p}% off, max {m}" for k, p, m in rows))


# ---------- user commands ----------
def button_of(label, key):
    return Btn(label, callback_data=f"m:{key}")


MENU = KB(([[Btn("🌐 Open App", web_app=WebAppInfo(WEBAPP_URL))]] if WEBAPP_URL else []) +
          [[button_of("🔍 Search", "search"), button_of("➕ Add Funds", "add")],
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
        err = await submit_utr(c.application, uid, c.user_data.get("dep"), raw)
        if err:
            return await u.message.reply_text(err)
        c.user_data.clear()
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
        dep = new_deposit(uid, int(num))
        if not dep:
            return await q.edit_message_text("UPI is not available right now.")
        c.user_data.clear()
        c.user_data.update(step="utr", dep=dep[0])
        return await q.edit_message_text(
            f"Pay ₹{dep[2]} to this UPI ID:\n<code>{dep[1]}</code>\n\n"
            "After paying, send the 12 digit UTR number here.", parse_mode="HTML")

    if action == "oxa":
        if get("crypto") != "1":
            return await q.edit_message_text("This payment method is disabled.")
        try:
            url, pid = await new_crypto(uid, int(num))
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return await q.edit_message_text("Could not create a payment link. Try again later.")
        return await q.edit_message_text(
            "After paying, tap 'Check'.",
            reply_markup=KB([[Btn("Pay", url=url)], [Btn("Check", callback_data=f"chk:{pid}")]]))

    if action == "chk":
        if not await check_crypto(uid, num):
            return await c.bot.send_message(uid, "Payment not confirmed yet.")
        return await q.edit_message_text(f"Funds added. Wallet: {usd(balance(uid))}")

    if action == "buy":
        d, e = c.user_data.get("domain"), c.user_data.get("email")
        if not d or not e:
            return await q.edit_message_text("Please search again.")
        oid, msg = await place_order(c.bot, uid, d, e)
        if not oid:
            return await c.bot.send_message(uid, msg)
        c.user_data.clear()
        return await q.edit_message_text(msg)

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
                db.execute("DELETE FROM coupon_uses WHERE oid=?", (num,))
                db.execute("UPDATE users SET bal=bal+? WHERE id=?", (price, user))
        if action == "ook":
            await notify(c.bot, user, f"{d} has been transferred to {e}. Check your email, then accept.",
                         KB([[Btn("Received, Accept", callback_data=f"accept:{num}")]]))
        else:
            await notify(c.bot, user, f"Your order for {d} was rejected. {usd(price)} refunded to your wallet.")
    else:
        return
    await q.edit_message_text(q.message.text + "\n\n✔ Done")


async def on_start(app):
    await web.start(app, sys.modules[__name__])
    if WEBAPP_URL:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("App", WebAppInfo(WEBAPP_URL)))


app = Application.builder().token(TOKEN).post_init(on_start).build()
for cmd, fn in (("start", start), ("add", add), ("terms", terms),
                ("admin", admin), ("cancel", cancel), ("reply", reply_user), ("coupon", coupon)):
    app.add_handler(CommandHandler(cmd, fn, filters=filters.ChatType.PRIVATE))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, text))
app.add_handler(CallbackQueryHandler(button))
app.run_polling()
