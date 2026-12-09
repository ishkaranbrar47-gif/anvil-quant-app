"""Anvil Quant app: runs the trade feed and a setup page.

On your own computer the setup page is at http://127.0.0.1:8765 and answers this computer only.
In cloud mode (ANVIL_HOSTED=1, on a cloud host in the customer's own account) the page is on the
host's public address, so it sits behind a password (ANVIL_UI_PASSWORD) and a login session.
"""
import argparse
import asyncio
import collections
import hashlib
import hmac
import json
import os
import secrets
import time
import webbrowser
from pathlib import Path

import aiohttp
from aiohttp import web

from . import __version__
from .exchanges import SUPPORTED, LiveExchange, PaperExchange, test_connection
from .feed import Feed
from .store import Store, APP_DIR, allocation_pct, leverage_cap
from .trader import Trader

HERE = Path(__file__).parent


class App:
    def __init__(self, server=None, price_source=None):
        self.store = Store()
        if server:
            self.store.cfg["server"] = server
            self.store.save()
        self.price_source = price_source
        self.logs = collections.deque(maxlen=300)
        self.exchange = None
        self.trader = Trader(self.store, None, self.log, self.report)
        self.feed = Feed(self)
        self.ui_token = secrets.token_urlsafe(24)
        # cloud mode
        self.hosted = os.environ.get("ANVIL_HOSTED") == "1"
        self.ui_password = os.environ.get("ANVIL_UI_PASSWORD", "")
        self.sessions = {}                       # sha256(cookie) -> expiry
        self.login_fails = collections.defaultdict(list)  # client -> times of wrong passwords
        env_key = os.environ.get("ANVIL_LICENCE_KEY", "").strip().upper()
        if env_key.startswith("AQ-") and not self.store.cfg.get("licence_key"):
            self.store.cfg["licence_key"] = env_key
            self.store.save()

    # ---- logging (shown on the setup page; written to a file too) ----
    def log(self, level, text):
        entry = {"t": int(time.time()), "level": level, "text": text}
        self.logs.append(entry)
        try:
            with open(APP_DIR / "activity.log", "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + level.upper() + " " + text + "\n")
        except OSError:
            pass

    async def report(self, r):
        await self.feed.report(r)

    def exchange_ready(self):
        return self.exchange is not None

    def confirmed_platform(self):
        """The platform the customer confirmed, if it still matches what is connected."""
        e = self.store.cfg["exchange"]
        current = "practice" if e.get("paper", True) else e.get("id", "")
        if e.get("platform_confirmed_at") and e.get("confirmed_platform") == current and current:
            return current
        return ""

    def exchange_label(self):
        return "paper" if (self.exchange and self.exchange.paper) else self.store.cfg["exchange"].get("id", "")

    async def open_exchange(self):
        if self.exchange:
            await self.exchange.close()
            self.exchange = None
        ex_cfg = self.store.cfg["exchange"]
        try:
            if ex_cfg.get("paper", True):
                ex = PaperExchange(self.store, self.price_source)
            else:
                sec = self.store.get_secrets()
                if not ex_cfg.get("id") or not sec:
                    self.trader.ex = None
                    return
                ex = LiveExchange(ex_cfg["id"], sec, ex_cfg.get("testnet", False))
            await ex.load()
            self.exchange = ex
            self.trader.ex = ex
            self.log("info", "Practice mode is on: trades use pretend money." if ex.paper else f"Connected to {SUPPORTED[ex_cfg['id']][0]}.")
        except Exception as e:
            self.trader.ex = None
            try:
                await ex.close()
            except Exception:
                pass
            self.log("error", f"Could not connect to the exchange: {e}")

    # ---- setup page API ----
    def guard(self, request):
        if self.hosted:
            if not self.session_ok(request):
                if request.path == "/":
                    raise web.HTTPFound("/login")
                raise web.HTTPUnauthorized(text=json.dumps({"error": "Log in again."}), content_type="application/json")
            if request.method != "GET":
                # only this page may change things: same-origin requests carrying the page's token
                origin = request.headers.get("Origin")
                if origin and origin.split("://", 1)[-1] != request.headers.get("Host", ""):
                    raise web.HTTPForbidden(text="bad origin")
        else:
            host = request.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                raise web.HTTPForbidden(text="local only")
        if request.method != "GET" or request.path.startswith("/api/"):
            if request.headers.get("X-Anvil-UI") != self.ui_token:
                raise web.HTTPForbidden(text="bad token")

    # ---- cloud mode: password login ----
    COOKIE = "anvil_session"
    SESSION_SECONDS = 7 * 86400

    def session_ok(self, request):
        tok = request.cookies.get(self.COOKIE, "")
        if not tok:
            return False
        exp = self.sessions.get(hashlib.sha256(tok.encode()).hexdigest())
        return bool(exp and exp > time.time())

    @staticmethod
    def _client(request):
        return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "?")[:60]

    @staticmethod
    def _https(request):
        return request.secure or request.headers.get("X-Forwarded-Proto", "") == "https"

    async def login_page(self, request):
        if not self.hosted:
            raise web.HTTPFound("/")
        if self.session_ok(request):
            raise web.HTTPFound("/")
        html = (HERE / "login.html").read_text(encoding="utf-8").replace("__VERSION__", __version__)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})

    async def login(self, request):
        if not self.hosted:
            raise web.HTTPNotFound()
        who, now = self._client(request), time.time()
        fails = [t for t in self.login_fails[who] if t > now - 900]
        every = sum(1 for v in self.login_fails.values() for t in v if t > now - 900)
        if len(fails) >= 10 or every >= 200:
            return web.json_response({"error": "Too many wrong passwords. Wait 15 minutes and try again."}, status=429)
        try:
            pw = str((await request.json()).get("password", ""))
        except Exception:
            pw = ""
        if not hmac.compare_digest(pw.encode(), self.ui_password.encode()):
            fails.append(now)
            self.login_fails[who] = fails
            if len(self.login_fails) > 2000:
                self.login_fails.clear()
            await asyncio.sleep(0.8)
            self.log("warn", "A wrong password was entered on the setup page.")
            return web.json_response({"error": "Wrong password."}, status=401)
        self.login_fails.pop(who, None)
        tok = secrets.token_urlsafe(32)
        self.sessions = {k: v for k, v in self.sessions.items() if v > now}
        self.sessions[hashlib.sha256(tok.encode()).hexdigest()] = now + self.SESSION_SECONDS
        res = web.json_response({"ok": True})
        res.set_cookie(self.COOKIE, tok, max_age=self.SESSION_SECONDS, httponly=True, samesite="Strict", secure=self._https(request), path="/")
        return res

    async def logout(self, request):
        tok = request.cookies.get(self.COOKIE, "")
        self.sessions.pop(hashlib.sha256(tok.encode()).hexdigest(), None)
        res = web.json_response({"ok": True})
        res.del_cookie(self.COOKIE, path="/")
        return res

    async def health(self, request):
        # for the cloud host's health check: says nothing about the account
        return web.json_response({"ok": True})

    async def page(self, request):
        self.guard(request)
        html = (HERE / "ui.html").read_text(encoding="utf-8").replace("__UI_TOKEN__", self.ui_token).replace("__VERSION__", __version__)
        headers = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}
        if self.hosted and self._https(request):
            headers["Strict-Transport-Security"] = "max-age=31536000"
        return web.Response(text=html, content_type="text/html", headers=headers)

    async def status(self, request):
        self.guard(request)
        equity = None
        if self.exchange:
            try:
                equity = await asyncio.wait_for(self.exchange.equity(), 8)
            except Exception:
                equity = None
        plan = self.feed.plan or {}
        cfg = self.store.cfg
        return web.json_response({
            "version": __version__,
            "hosted": self.hosted,
            "connected": self.feed.connected,
            "status": self.feed.status,
            "plan": {k: plan.get(k) for k in ("tier", "tier_name", "strategies", "fund_cap", "subscription_ends", "practice_only", "share_rate")} if plan else None,
            "no_new_trades": self.trader.no_new,
            "licence_set": bool(cfg.get("licence_key")),
            "licence_hint": (cfg.get("licence_key") or "")[-4:],
            "server": cfg["server"],
            "exchange": {"id": cfg["exchange"].get("id"), "paper": cfg["exchange"].get("paper", True),
                         "confirmed_platform": self.confirmed_platform(), "platform_confirmed_at": cfg["exchange"].get("platform_confirmed_at", 0),
                         "testnet": cfg["exchange"].get("testnet", False), "ready": self.exchange_ready(),
                         "has_keys": self.store.get_secrets() is not None},
            "exchanges": {k: {"name": v[0], "passphrase": v[1]} for k, v in SUPPORTED.items()},
            "equity": equity,
            "positions": list(self.store.state.get("positions", {}).values()),
            "sizing": {"fund_pct": allocation_pct(), "max_leverage": leverage_cap()},
            "paused": cfg.get("paused", False),
            "public_ip": getattr(self, "public_ip", None),
            "guard": self.trader.guard.summary(self.trader.last_opnl),
            "log": list(self.logs)[-120:][::-1],
        })

    async def set_licence(self, request):
        self.guard(request)
        b = await request.json()
        key = str(b.get("key", "")).strip().upper()
        if key and not key.startswith("AQ-"):
            return web.json_response({"error": "Licence keys start with AQ-"}, status=400)
        self.store.cfg["licence_key"] = key
        if b.get("server"):
            self.store.cfg["server"] = str(b["server"]).strip()
        self.store.save()
        self.log("info", "Licence key saved.")
        await self.restart_feed()
        return web.json_response({"ok": True})

    async def set_exchange(self, request):
        self.guard(request)
        b = await request.json()
        paper = bool(b.get("paper"))
        ex_id = str(b.get("id") or "")
        plan = self.feed.plan or {}
        if plan.get("practice_only") and not paper:
            return web.json_response({"error": "Your free trial runs in practice mode only. Choose a plan in your dashboard to trade with real money."}, status=400)
        if plan.get("tier") == "share" and paper:
            return web.json_response({"error": "Profit share needs your real exchange account, because the fee is worked out from real profit. Use the free trial to practise."}, status=400)
        if ex_id == "hyrotrader" and not paper:
            return web.json_response({"error": "Anvil Quant does not work with HyroTrader. Use your own exchange account."}, status=400)
        if not b.get("confirm"):
            return web.json_response({"error": "Tick the box to confirm the platform you will trade on."}, status=400)
        if not paper:
            if ex_id not in SUPPORTED:
                return web.json_response({"error": "Choose an exchange."}, status=400)
            sec = {"apiKey": b.get("apiKey", ""), "secret": b.get("secret", ""), "password": b.get("password", "")}
            if not sec["apiKey"] or not sec["secret"]:
                old = self.store.get_secrets()
                if not old:
                    return web.json_response({"error": "Paste your API key and secret."}, status=400)
                sec = old
            t = await test_connection(ex_id, sec, bool(b.get("testnet")))
            if not t["ok"]:
                return web.json_response({"error": "The exchange refused the key: " + t["error"]}, status=400)
            self.store.set_secrets(sec["apiKey"], sec["secret"], sec.get("password", ""))
        self.store.cfg["exchange"] = {"id": ex_id, "paper": paper, "testnet": bool(b.get("testnet")),
                                      "confirmed_platform": "practice" if paper else ex_id, "platform_confirmed_at": int(time.time())}
        self.log("info", "Platform confirmed: " + ("practice mode" if paper else SUPPORTED[ex_id][0]) + ".")
        self.store.save()
        await self.open_exchange()
        await self.restart_feed()
        return web.json_response({"ok": True})

    async def forget_exchange(self, request):
        self.guard(request)
        if self.store.state.get("positions"):
            return web.json_response({"error": "Close the app's open trades first."}, status=400)
        self.store.clear_secrets()
        self.store.cfg["exchange"] = {"id": "", "paper": True, "testnet": False, "confirmed_platform": "", "platform_confirmed_at": 0}
        self.store.save()
        await self.open_exchange()
        self.log("info", "Exchange keys deleted from this computer.")
        return web.json_response({"ok": True})

    async def set_pause(self, request):
        self.guard(request)
        b = await request.json()
        self.store.cfg["paused"] = bool(b.get("paused"))
        self.store.save()
        if not self.store.cfg["paused"] and self.trader.guard.resume():
            self.log("info", "Loss guard: a new overall allowance (25% of the balance) starts now.")
        self.log("info", "New trades paused. Open trades are still closed when the bot exits." if self.store.cfg["paused"] else "New trades switched back on.")
        return web.json_response({"ok": True})

    async def close_all(self, request):
        self.guard(request)
        await self.trader.close_all()
        return web.json_response({"ok": True})

    async def ip_loop(self):
        """This app's public internet address, shown so it can be added to the exchange key's IP list."""
        while True:
            for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                        async with s.get(url, headers={"User-Agent": "curl/8"}) as r:
                            ip = (await r.text()).strip()
                    if r.status == 200 and 6 <= len(ip) <= 45 and all(c in "0123456789abcdefABCDEF.:" for c in ip):
                        self.public_ip = ip
                        break
                except Exception:
                    continue
            await asyncio.sleep(1800)

    async def guard_loop(self, every=10):
        """The loss guard watches the app's trades every few seconds, also between trade decisions."""
        while True:
            try:
                if self.exchange and self.exchange_ready():
                    async with self.trader.lock:
                        await self.trader.guard_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.log("warn", f"loss guard check failed: {e}")
            await asyncio.sleep(every)

    async def restart_feed(self):
        if getattr(self, "feed_task", None):
            self.feed.stop_flag = True
            if self.feed.ws is not None:
                await self.feed.ws.close()
            self.feed_task.cancel()
        self.feed = Feed(self)
        self.feed_task = asyncio.create_task(self.feed.run())

    async def start(self, host="127.0.0.1", port=8765, open_browser=True):
        await self.open_exchange()
        self.feed_task = asyncio.create_task(self.feed.run())
        self.guard_task = asyncio.create_task(self.guard_loop())
        self.ip_task = asyncio.create_task(self.ip_loop())
        web_app = web.Application(client_max_size=64 * 1024)
        r = web_app.router
        r.add_get("/", self.page)
        r.add_get("/healthz", self.health)
        r.add_get("/login", self.login_page)
        r.add_post("/login", self.login)
        r.add_post("/logout", self.logout)
        r.add_get("/api/status", self.status)
        r.add_post("/api/licence", self.set_licence)
        r.add_post("/api/exchange", self.set_exchange)
        r.add_post("/api/exchange/forget", self.forget_exchange)
        r.add_post("/api/pause", self.set_pause)
        r.add_post("/api/close-all", self.close_all)
        runner = web.AppRunner(web_app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        url = f"http://127.0.0.1:{port}/"
        if self.hosted:
            print(f"Anvil Quant app {__version__} is running in cloud mode on port {port}. Open your service's web address and log in with ANVIL_UI_PASSWORD.", flush=True)
        else:
            print(f"Anvil Quant app {__version__} is running. Open {url} to set it up. Leave this window open.")
        if open_browser and not self.hosted:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return runner


def main():
    ap = argparse.ArgumentParser(description="Anvil Quant app")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ANVIL_PORT", 8765)))
    ap.add_argument("--server", default=os.environ.get("ANVIL_SERVER"))
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--host", default=os.environ.get("ANVIL_BIND", "127.0.0.1"),
                    help="where the setup page listens (127.0.0.1 = this computer only)")
    a = ap.parse_args()
    if os.environ.get("ANVIL_HOSTED") == "1":
        # cloud host: listen where the host expects, and never without a strong password
        a.host, a.port, a.no_browser = "0.0.0.0", int(os.environ.get("PORT") or a.port), True
        if len(os.environ.get("ANVIL_UI_PASSWORD", "")) < 16:
            raise SystemExit("Cloud mode needs ANVIL_UI_PASSWORD set to a random password of at least 16 characters. "
                             "Set it in your host's environment settings and deploy again.")

    async def run():
        app = App(server=a.server)
        await app.start(a.host, a.port, not a.no_browser)
        while True:
            await asyncio.sleep(3600)

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("Stopped. Open trades stay on the exchange; start the app again to keep managing them.")


if __name__ == "__main__":
    main()
