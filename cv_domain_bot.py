# .cv domain selling bot (Railway)
# Variables: BOT_TOKEN, OWNER_ID, NAMESILO_KEY, OXAPAY_KEY, ZAPUPI_KEY
# Volume mount /data, start command: python cv_domain_bot.py
import os, re, sqlite3, secrets
import httpx
from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as KB
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

TOKEN = os.environ["BOT_TOKEN"]
OWNER = int(os.environ["OWNER_ID"])
NAMESILO = os.environ["NAMESILO_KEY"]
OXAPAY = os.environ["OXAPAY_KEY"]
ZAPUPI = os.environ["ZAPUPI_KEY"]
UPI_RATE = 101          # UPI: 1 USDT = 101 INR
MAX_USD = 10.0          # only non-premium names up to $10
PRICE = 350             # cents: $10 with 65% off


def usd(cents):
    return f"${cents / 100:.2f}"


db = sqlite3.connect(os.getenv("DB_PATH", "/data/bot.db"))
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, bal INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, uid INTEGER, gateway TEXT,
  cents INTEGER, inr INTEGER, track TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, uid INTEGER, domain TEXT,
  email TEXT, price INTEGER, status TEXT DEFAULT 'pending');
""")


def balance(uid):
    with db:
        db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    return db.execute("SELECT bal FROM users WHERE id=?", (uid,)).fetchone()[0]


async def is_available(domain):
    """True = free and <= $10, False = taken/premium, None = could not check."""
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
                return int(d.get("premium", 1)) == 0 and float(d["price"]) <= MAX_USD
        return False if reply.get("unavailable") else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None


async def create_payment(gateway, pid, cents, inr):
    """Returns (payment_url, track_id)."""
    async with httpx.AsyncClient(timeout=20) as c:
        if gateway == "oxa":
            r = await c.post("https://api.oxapay.com/v1/payment/invoice",
                             headers={"merchant_api_key": OXAPAY},
                             json={"amount": cents / 100, "currency": "USD", "lifetime": 30,
                                   "under_paid_coverage": 0, "order_id": pid})
            data = r.json()["data"]
            return data["payment_url"], str(data["track_id"])
        r = await c.post("https://pay.zapupi.com/api/create-order",
                         json={"zap_key": ZAPUPI, "order_id": pid, "amount": inr})
        return r.json()["payment_url"], pid


async def is_paid(gateway, track, cents, inr):
    async with httpx.AsyncClient(timeout=20) as c:
        if gateway == "oxa":
            r = await c.get(f"https://api.oxapay.com/v1/payment/{track}",
                            headers={"merchant_api_key": OXAPAY})
            d = r.json()["data"]
            return str(d["status"]).lower() == "paid" and float(d["amount"]) >= cents / 100
        r = await c.post("https://pay.zapupi.com/api/order-status",
                         json={"zap_key": ZAPUPI, "order_id": track})
        body = r.json()
        d = body.get("data", body)
        return str(d["status"]).lower() == "success" and float(d["amount"]) >= inr


async def start(u: Update, c):
    bal = balance(u.effective_user.id)
    await u.message.reply_text(
        f".cv domain sirf {usd(PRICE)} mein (65% OFF, 1 saal)\nWallet: {usd(bal)}\n\n"
        "Search: naam bhejo, jaise rahulkumar.cv\nPaise add: /add 5  (amount USD mein)")


async def add(u: Update, c):
    a = c.args
    if len(a) != 1 or not re.fullmatch(r"[1-9]\d{0,2}", a[0]):
        return await u.message.reply_text("Aise bhejo: /add 5  (1 se 999 USD)")
    usd_amt = int(a[0])
    await u.message.reply_text(
        f"${usd_amt} kaise add karoge?\nUPI rate: 1 USDT = ₹{UPI_RATE}",
        reply_markup=KB([[Btn(f"UPI (₹{usd_amt * UPI_RATE})", callback_data=f"zap:{usd_amt}"),
                          Btn("Crypto", callback_data=f"oxa:{usd_amt}")]]))


async def text(u: Update, c):
    uid, msg = u.effective_user.id, u.message.text.strip().lower()

    if "@" in msg and c.user_data.get("domain"):
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", msg):
            return await u.message.reply_text("Email sahi nahi hai, dobara bhejo.")
        c.user_data["email"] = msg
        return await u.message.reply_text(
            f"Domain: {c.user_data['domain']}\nEmail: {msg}\nPrice: {usd(PRICE)}",
            reply_markup=KB([[Btn("Order karo", callback_data="buy")]]))

    name = msg.removesuffix(".cv")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        return await u.message.reply_text("Sirf .cv naam bhejo, jaise rahulkumar.cv")
    domain = name + ".cv"
    free = await is_available(domain)
    if free is None:
        return await u.message.reply_text("Abhi check nahi ho paya, thodi der mein try karo.")
    if not free:
        return await u.message.reply_text(f"{domain} available nahi hai (taken ya premium).")
    c.user_data.clear()
    c.user_data["domain"] = domain
    await u.message.reply_text(
        f"{domain} available hai!\n$10 → {usd(PRICE)} (65% OFF, 1 saal)\n\n"
        "Order ke liye apna email bhejo.")


async def button(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    uid = q.from_user.id
    await q.answer()
    action, _, num = q.data.partition(":")

    if action in ("zap", "oxa"):
        cents = int(num) * 100
        inr = int(num) * UPI_RATE if action == "zap" else 0
        pid = f"cv{uid}{secrets.token_hex(4)}"
        try:
            url, track = await create_payment(action, pid, cents, inr)
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return await q.edit_message_text("Payment link nahi bana, thodi der mein try karo.")
        balance(uid)
        with db:
            db.execute("INSERT INTO payments(id,uid,gateway,cents,inr,track) VALUES(?,?,?,?,?,?)",
                       (pid, uid, action, cents, inr, track))
        return await q.edit_message_text(
            (f"₹{inr} pay karo. " if inr else "") + "Pay karne ke baad 'Check' dabao.",
            reply_markup=KB([[Btn("Pay", url=url)], [Btn("Check", callback_data=f"chk:{pid}")]]))

    if action == "chk":
        row = db.execute("SELECT gateway,track,cents,inr FROM payments "
                         "WHERE id=? AND uid=? AND status='pending'", (num, uid)).fetchone()
        if not row:
            return
        try:
            paid = await is_paid(*row)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            paid = False
        if not paid:
            return await c.bot.send_message(uid, "Payment abhi confirm nahi hua, thodi der baad Check dabao.")
        with db:
            ok = db.execute("UPDATE payments SET status='paid' WHERE id=? AND status='pending'",
                            (num,)).rowcount
            if ok:
                db.execute("UPDATE users SET bal=bal+? WHERE id=?", (row[2], uid))
        return await q.edit_message_text(f"Add ho gaya. Wallet: {usd(balance(uid))}")

    if action == "buy":
        d, e = c.user_data.get("domain"), c.user_data.get("email")
        if not d or not e:
            return await q.edit_message_text("Dobara search karo.")
        if db.execute("SELECT 1 FROM orders WHERE domain=? AND status!='rejected'", (d,)).fetchone():
            return await q.edit_message_text("Is domain ka order pehle se hai.")
        balance(uid)
        with db:
            paid = db.execute("UPDATE users SET bal=bal-? WHERE id=? AND bal>=?",
                              (PRICE, uid, PRICE)).rowcount
            if paid:
                oid = db.execute("INSERT INTO orders(uid,domain,email,price) VALUES(?,?,?,?)",
                                 (uid, d, e, PRICE)).lastrowid
        if not paid:
            return await c.bot.send_message(uid, "Balance kam hai. /add se paise add karo, phir button dabao.")
        c.user_data.clear()
        await c.bot.send_message(
            OWNER, f"Order #{oid}\nDomain: {d}\nEmail: {e}\nPaid: {usd(PRICE)}\n"
            "Buy + transfer karne ke baad Success dabao.",
            reply_markup=KB([[Btn("Success", callback_data=f"ook:{oid}"),
                              Btn("Reject + Refund", callback_data=f"ono:{oid}")]]))
        return await q.edit_message_text(f"Order #{oid} lag gaya.")

    if action == "accept":
        with db:
            ok = db.execute("UPDATE orders SET status='completed' WHERE id=? AND uid=? AND status='delivered'",
                            (num, uid)).rowcount
        if ok:
            await q.edit_message_text("Order complete. Dhanyavaad!")
            await c.bot.send_message(OWNER, f"Order #{num}: buyer ne accept kar liya.")
        return

    if uid != OWNER:
        return
    if action in ("ook", "ono"):
        with db:
            ok = db.execute("UPDATE orders SET status=? WHERE id=? AND status='pending'",
                            ("delivered" if action == "ook" else "rejected", num)).rowcount
            if not ok:
                return
            user, d, e, price = db.execute(
                "SELECT uid,domain,email,price FROM orders WHERE id=?", (num,)).fetchone()
            if action == "ono":
                db.execute("UPDATE users SET bal=bal+? WHERE id=?", (price, user))
        if action == "ook":
            await c.bot.send_message(
                user, f"{d} {e} par transfer kar diya hai. Email check karke accept karo.",
                reply_markup=KB([[Btn("Mil gaya, Accept", callback_data=f"accept:{num}")]]))
        else:
            await c.bot.send_message(user, f"{d} ka order reject hua, {usd(price)} wallet mein wapas.")
    await q.edit_message_text(q.message.text + "\n\n✔ Done")


app = Application.builder().token(TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(CommandHandler("add", add))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text))
app.add_handler(CallbackQueryHandler(button))
app.run_polling()
