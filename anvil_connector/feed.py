"""The live link to Anvil Quant: licence checks over HTTPS and the trade feed over a WebSocket."""
import asyncio
import json
import time

import aiohttp

from . import __version__
from .store import device_id, device_name


def _vt(v):
    try:
        return tuple(int(x) for x in v.split("."))
    except Exception:
        return (0,)


class Feed:
    RENEW_EVERY = 300   # re-check the licence every 5 minutes
    PING_EVERY = 25

    def __init__(self, app):
        self.app = app
        self.ws = None
        self.connected = False
        self.status = "Starting"
        self.plan = None
        self.stop_flag = False
        self.outbox = app.store.state.setdefault("outbox", [])

    def base(self):
        return self.app.store.cfg["server"].rstrip("/")

    async def hello(self, session):
        key = self.app.store.cfg.get("licence_key")
        if not key:
            raise PermissionError("Add your licence key to start.")
        platform = self.app.confirmed_platform()
        if not platform:
            raise PermissionError("Confirm the platform you trade on (step 2) to start.")
        async with session.post(self.base() + "/api/connector/hello", json={
            "key": key, "device_id": device_id(), "device_name": device_name(), "version": __version__,
            "platform": platform, "platform_confirmed_at": self.app.store.cfg["exchange"].get("platform_confirmed_at", 0),
        }, timeout=aiohttp.ClientTimeout(total=20)) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise PermissionError(data.get("error") or f"Licence check failed ({r.status})")
            if _vt(data.get("min_app_version", "0")) > _vt(__version__):
                self.app.log("warn", f"A newer version of the app is required ({data['min_app_version']}). Download it from your dashboard.")
            self.plan = data
            self.app.trader.fund_cap = data.get("fund_cap") or 0
            self.app.trader.share_min = data.get("share_min_balance") or 0
            self.app.trader.strategies = data.get("strategies") or []
            self.set_no_new(data.get("no_new_trades"), data.get("no_new_reason"))
            return data

    def set_no_new(self, flag, reason=None):
        flag = bool(flag)
        if flag != self.app.trader.no_new:
            self.app.log("warn" if flag else "info", (reason or "New trades paused: your fee balance is too low. Top it up in your dashboard.") if flag else "Fee balance topped up: new trades are back on.")
        self.app.trader.no_new = flag

    async def send(self, obj):
        if self.ws is not None and not self.ws.closed:
            await self.ws.send_str(json.dumps(obj))
            return True
        return False

    async def report(self, r):
        r = {k: v for k, v in r.items() if v is not None}
        if r.get("signal_id") is None:
            return
        r["exchange"] = self.app.exchange_label()
        if not await self.send({"type": "report", "report": r}):
            self.outbox.append(r)
            self.outbox[:] = self.outbox[-200:]
            self.app.store.save_state()

    async def run(self):
        backoff = 2
        async with aiohttp.ClientSession() as session:
            while not self.stop_flag:
                try:
                    if not self.app.exchange_ready():
                        self.status = "Connect your exchange (or turn on practice mode) to start."
                        await asyncio.sleep(3)
                        continue
                    data = await self.hello(session)
                    url = self.base().replace("https://", "wss://").replace("http://", "ws://") + "/api/connector/ws?token=" + data["token"]
                    async with session.ws_connect(url, heartbeat=None, timeout=20) as ws:
                        self.ws = ws
                        self.connected = True
                        backoff = 2
                        self.status = f"Connected · {data.get('tier_name')} plan"
                        self.app.log("info", f"Connected to Anvil Quant ({data.get('tier_name')} plan).")
                        while self.outbox:  # reports saved while offline
                            await ws.send_str(json.dumps({"type": "report", "report": self.outbox.pop(0)}))
                        self.app.store.save_state()
                        await self.listen(session, ws)
                except PermissionError as e:
                    self.connected, self.ws = False, None
                    self.status = str(e)
                    self.app.log("warn", str(e))
                    await asyncio.sleep(60)
                except Exception as e:
                    self.connected, self.ws = False, None
                    self.status = f"Reconnecting… ({type(e).__name__})"
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                finally:
                    self.connected = False
                    self.ws = None

    async def listen(self, session, ws):
        last_ping = last_renew = time.time()
        while True:
            try:
                msg = await ws.receive(timeout=5)
            except asyncio.TimeoutError:
                msg = None
            now = time.time()
            if now - last_ping > self.PING_EVERY:
                await ws.send_str('{"type":"ping"}')
                last_ping = now
            if now - last_renew > self.RENEW_EVERY:
                data = await self.hello(session)  # raises if the plan ended or the key changed
                await ws.send_str(json.dumps({"type": "renew", "token": data["token"]}))
                last_renew = now
            if msg is None:
                continue
            if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                code = ws.close_code if ws.close_code is not None else (msg.data if msg.type == aiohttp.WSMsgType.CLOSE else None)
                if code == 4002:
                    raise PermissionError("Disconnected: the licence was opened on another computer.")
                if code == 4001:
                    raise PermissionError("Disconnected by Anvil Quant (new key, plan ended or device released).")
                return
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
            except ValueError:
                continue
            t = m.get("type")
            if t == "signal":
                asyncio.create_task(self.app.trader.handle(m["signal"]))
            elif t == "state":
                if "no_new_trades" in m:
                    self.set_no_new(m["no_new_trades"])
                asyncio.create_task(self.app.trader.reconcile(m.get("positions") or []))
            elif t == "flags":
                self.set_no_new(m.get("no_new_trades"), m.get("reason"))
            elif t in ("renewed", "welcome"):
                if "no_new_trades" in m:
                    self.set_no_new(m["no_new_trades"])
                if m.get("strategies") is not None:
                    self.app.trader.strategies = m["strategies"]
                if m.get("fund_cap") is not None:
                    self.app.trader.fund_cap = m["fund_cap"]
