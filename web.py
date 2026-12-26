# Mini App server. Runs inside the bot process.
import hashlib, hmac, json, os, time
from pathlib import Path
from urllib.parse import parse_qsl
from aiohttp import web


def user_id(init_data, token):
    """Verify Telegram initData. Returns the user id or None."""
    try:
        data = dict(parse_qsl(init_data, strict_parsing=True))
        got = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(want, got) or time.time() - int(data["auth_date"]) > 86400:
            return None
        return int(json.loads(data["user"])["id"])
    except (ValueError, KeyError, TypeError):
        return None


async def start(app, b, extra):
    async def page(_):
        return web.FileResponse(Path(__file__).with_name("index.html"))

    async def api(req):
        uid = user_id(req.headers.get("X-Init-Data", ""), b.TOKEN)
        if not uid:
            return web.json_response({"error": "Open this from Telegram."}, status=401)
        if msg := b.blocked(uid):
            return web.json_response({"error": msg})
        if not await b.joined(app.bot, uid):
            return web.json_response({"error": "Please join our channel first. Send /start to the bot."})
        try:
            j = await req.json()
            out = await handle(req.match_info["name"], uid, j)
        except (ValueError, KeyError, TypeError, AttributeError):
            out = {"error": "Invalid request."}
        except b.httpx.HTTPError:
            out = {"error": "Service unavailable, try again."}
        return web.json_response(out)

    def rows(sql, uid):
        return [list(r) for r in b.db.execute(sql, (uid,)).fetchall()]

    async def handle(name, uid, j):
        if name == "me":
            return {
                "wallet": b.usd(b.balance(uid)), "price": f"{b.usd(int(b.get('price_min')))} - {b.usd(int(b.get('price_max')))}",
                "terms": b.get("terms"), "support": b.get("support"), "crypto": b.get("crypto") == "1",
                "orders": rows("SELECT id,domain,status FROM orders WHERE uid=? ORDER BY id DESC LIMIT 20", uid),
                "deposits": rows("SELECT id,inr,status,upi FROM deposits WHERE uid=? ORDER BY id DESC LIMIT 10", uid)}
        if name in ("search", "quote", "buy"):
            d = str(j["domain"]).strip().lower().removesuffix(".cv")
            if not b.re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", d):
                return {"error": "Invalid domain name."}
            d += ".cv"
            if name == "search":
                free = await b.is_available(d)
                if free is None:
                    return {"error": "Could not check, try again."}
                return {"domain": d, "free": free, "offer": b.offer(b.domain_price(d))}
            code = str(j.get("coupon", "")).strip().upper()
            if name == "quote":
                price = b.price_for(uid, code, d)
                return {"error": "Invalid or used coupon."} if price is None else {"price": b.usd(price)}
            email = str(j["email"]).strip().lower()
            if not b.re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", email):
                return {"error": "Invalid email."}
            oid, msg = await b.place_order(app.bot, uid, d, email, code)
            if oid:
                await b.notify(app.bot, uid, "✅ " + msg)
            return {"ok": msg} if oid else {"error": msg}
        if name in ("upi", "crypto"):
            amt = int(j["amount"])
            if not 1 <= amt <= 999:
                return {"error": "Amount must be 1 to 999."}
            if name == "upi":
                dep = b.new_deposit(uid, amt)
                return dict(zip(("dep", "upi", "inr"), dep)) if dep else {"error": "UPI is not available."}
            if b.get("crypto") != "1":
                return {"error": "Crypto is disabled."}
            url, pid = await b.new_crypto(uid, amt)
            return {"url": url, "pid": pid}
        if name == "utr":
            err = await b.submit_utr(app, uid, int(j["dep"]), str(j["utr"]).strip())
            return {"error": err} if err else {"ok": "Processing... we are verifying your payment."}
        if name == "check":
            paid = await b.check_crypto(uid, str(j["pid"]))
            return {"ok": "Funds added."} if paid else {"error": "Not confirmed yet."}
        if name == "accept":
            with b.db:
                ok = b.db.execute("UPDATE orders SET status='completed' WHERE id=? AND uid=? "
                                  "AND status='delivered'", (int(j["id"]), uid)).rowcount
            if ok:
                await b.notify_owner(f"Order #{int(j['id'])}: buyer accepted.")
            return {"ok": "Order completed."} if ok else {"error": "Cannot accept this order."}
        if name == "support":
            text = str(j["text"]).strip()[:1000]
            sent = text and await b.notify_owner(f"Support message from {uid}:\n\n{text}")
            return {"ok": "Sent to support."} if sent else {"error": "Could not send."}
        return {"error": "Unknown action."}

    server = web.Application()
    server.add_routes([web.get("/", page), web.post("/api/{name}", api)])
    extra(server)
    runner = web.AppRunner(server)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()
