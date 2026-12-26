# .cv domain selling bot (Railway)
# Variables: BOT_TOKEN, OWNER_ID, NAMESILO_KEY, OXAPAY_KEY
# Volume mount /data, start command: python cv_domain_bot.py
# Owner panel: separate bot (ADMIN_BOT_TOKEN), see admin.py
import os, re, sqlite3, secrets, asyncio, sys, hashlib, hmac
import httpx
import web
import admin
from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as KB, ReplyKeyboardRemove, WebAppInfo, MenuButtonWebApp
from telegram.error import TelegramError
from telegram.ext import (Application, CommandHandler, MessageHandler, TypeHandler, ApplicationHandlerStop,
                          CallbackQueryHandler, ContextTypes, filters)

TOKEN = os.environ["BOT_TOKEN"]
OWNER = int(os.environ["OWNER_ID"])
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
NAMESILO = os.environ["NAMESILO_KEY"]
OXAPAY = os.environ["OXAPAY_KEY"]

DEFAULTS = {
    "price_min": "300", "price_max": "400",  # selling price range in cents
    "list_price": "1000",  # regular price the discount is shown against
    "rate": "101",         # INR per 1 USD for UPI
    "max_cost": "1000",    # max NameSilo cost in cents
    "upi_ids": "", "channel": "", "support": "", "upi": "1", "crypto": "1", "maintenance": "0",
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
    if one("SELECT 1 FROM banned WHERE id=?", uid):
        return "You are banned from using this bot."
    if get("maintenance") == "1":
        return "The bot is under maintenance. Please try again later."
    return None


panel = None  # admin bot application, set on startup


async def notify_owner(text, markup=None):
    return await notify(panel.bot, OWNER, text, markup)


async def notify(bot, chat_id, text, markup=None):
    try:
        await bot.send_message(chat_id, text, reply_markup=markup)
        return True
    except TelegramError:
        return False


# ---------- force join ----------
async def joined(bot, uid):
    channel = get("channel")
    if not channel:
        return True
    try:
        m = await bot.get_chat_member(channel, uid)
    except TelegramError:
        return True  # bot is not admin or wrong username: do not lock everyone out
    return m.status in ("member", "administrator", "creator") or bool(getattr(m, "is_member", False))


async def gate(u: Update, c):
    """Runs before every other handler."""
    chat, user, q = u.effective_chat, u.effective_user, u.callback_query
    if not user or not chat or chat.type != "private":
        return
    if await joined(c.bot, user.id):
        if q and q.data == "joined":
            await q.answer()
            await q.edit_message_text("✅ Thanks for joining! Choose an option below 👇", reply_markup=MENU)
            raise ApplicationHandlerStop
        return
    if q:
        await q.answer("Please join the channel first.", show_alert=True)
    if not q or q.data != "joined":
        await c.bot.send_message(
            user.id, "📢 Please join our channel to use this bot.",
            reply_markup=KB([[Btn("📢 Join Channel", url=f"https://t.me/{get('channel')[1:]}")],
                             [Btn("✅ I have joined", callback_data="joined")]]))
    raise ApplicationHandlerStop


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
def domain_price(domain):
    """Random looking price in the range, but always the same for one domain."""
    low, high = sorted((int(get("price_min")), int(get("price_max"))))
    n = int.from_bytes(hmac.new(TOKEN.encode(), domain.encode(), hashlib.sha256).digest()[:8], "big")
    cut = low + (high - low) * 6 // 10  # 3.60 for a 3.00-4.00 range
    a, z = (cut, high) if n % 100 < 80 else (low, max(cut - 1, low))  # 80% in the upper band
    return a + (n // 100) % (z - a + 1)


def offer(cents):
    regular = int(get("list_price"))
    if cents >= regular:
        return usd(cents)
    return f"{usd(cents)} ({(regular - cents) * 100 / regular:.1f}% OFF, regular {usd(regular)})"


def price_for(uid, code, domain):
    """Price in cents, or None if the coupon cannot be used."""
    price = domain_price(domain)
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
    price = price_for(uid, code, d)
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
    await notify_owner(f"Order #{oid}\nUser: {uid}\nDomain: {d}\nEmail: {e}\nPaid: {usd(price)}\n"
                 f"Coupon: {code or '-'}\nBuy and transfer the domain, then tap Success.",
                 KB([[Btn("Success", callback_data=f"ook:{oid}"),
                      Btn("Reject + Refund", callback_data=f"ono:{oid}")]]))
    return oid, f"Order #{oid} placed.\nAfter delivery, you must accept the domain on ola.cv using {e}."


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
    await notify_owner(f"UPI deposit #{dep}\nUser: {uid}\nAmount: ₹{inr} ({usd(cents)})\n"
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
    if choice == "support" and get("support"):
        return await reply("Contact support 👇", reply_markup=KB([[
            Btn("💬 Contact Support", url=get("support"))]]))
    if choice == "support":
        c.user_data["step"] = "support"
        await reply("Type your message for support.")


async def start(u: Update, c):
    uid = u.effective_user.id
    bal = balance(uid)
    c.user_data.clear()
    if msg := blocked(uid):
        return await u.message.reply_text(msg)
    # first message also removes the old bottom keyboard
    await u.message.reply_text(
        f"👋 Hi {u.effective_user.first_name}, welcome to Take Your .CV!",
        reply_markup=ReplyKeyboardRemove())
    await u.message.reply_text(
        "🌐 Own your name online with a domain like yourname.cv\n\n"
        f"💲 Price: {usd(int(get('price_min')))} to {usd(int(get('price_max')))} for 1 year\n"
        f"💰 Your wallet: {usd(bal)}\n\n"
        "How it works:\n"
        "1️⃣ Add funds\n"
        "2️⃣ Search your name\n"
        "3️⃣ Place your order with your email\n\n"
        "Choose an option below 👇",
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
        sent = await notify_owner(f"Support message from {uid}:\n\n{raw[:3500]}\n\n"
                                          f"Reply from the admin panel.")
        return await u.message.reply_text("Sent to support." if sent else "Could not send, try again.",
                                          reply_markup=MENU)
    msg = raw.lower()

    if step == "email":
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", msg):
            return await u.message.reply_text("Invalid email, please send it again.")
        c.user_data["email"] = msg
        c.user_data.pop("step")
        return await u.message.reply_text(
            f"Domain: {c.user_data['domain']}\nEmail: {msg}\nPrice: {offer(domain_price(c.user_data['domain']))}",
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
        f"{domain} is available!\nPrice: {offer(domain_price(domain))} for 1 year\n\n"
        "Send your email address to order.")


# ---------- buttons ----------
async def button(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    uid = q.from_user.id
    await q.answer()
    action, _, num = q.data.partition(":")

    if q.message.chat.type != "private":
        return
    if action == "m":
        return await menu_tap(q.message, uid, c, num)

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
            await notify_owner(f"Order #{num}: buyer accepted.")
        return

async def on_start(app):
    global panel
    panel = admin.build(sys.modules[__name__], app)
    await panel.initialize()
    await panel.start()
    await panel.updater.start_polling()
    await web.start(app, sys.modules[__name__],
                    lambda server: admin.routes(server, sys.modules[__name__], app, panel))
    if WEBAPP_URL:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp("App", WebAppInfo(WEBAPP_URL)))


app = Application.builder().token(TOKEN).post_init(on_start).build()
for cmd, fn in (("start", start), ("add", add), ("terms", terms)):
    app.add_handler(CommandHandler(cmd, fn, filters=filters.ChatType.PRIVATE))
app.add_handler(TypeHandler(Update, gate), group=-1)
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, text))
app.add_handler(CallbackQueryHandler(button))
app.run_polling()
