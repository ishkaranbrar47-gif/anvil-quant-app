"""Exchange access for the Anvil Quant app.

One small interface over ccxt (USDT-margined perpetual futures), plus a paper exchange for
practice. The app only ever touches positions it opened itself.
"""
import asyncio
import json
import math
import time

import ccxt.async_support as ccxt

# exchanges customers can pick: ccxt id -> label, whether a passphrase is needed
SUPPORTED = {
    "bybit": ("Bybit", False),
    "okx": ("OKX", True),
    "binanceusdm": ("Binance USDⓈ-M Futures", False),
    "bitget": ("Bitget", True),
    "mexc": ("MEXC (identity-verified accounts)", False),
    "gate": ("Gate", False),
    "kucoinfutures": ("KuCoin Futures", True),
    "krakenfutures": ("Kraken Futures", False),
}

# gold trades are published as PAXG/USDT; exchanges list one or both gold tokens
GOLD_ALTERNATIVES = {"PAXG": ["PAXG", "XAUT"], "XAUT": ["XAUT", "PAXG"]}


class ExchangeError(Exception):
    pass


class LiveExchange:
    paper = False

    def __init__(self, exchange_id, secrets, testnet=False):
        if exchange_id not in SUPPORTED:
            raise ExchangeError(f"Unsupported exchange: {exchange_id}")
        cls = getattr(ccxt, exchange_id)
        opts = {"defaultType": "swap"}
        self.x = cls({
            "apiKey": secrets.get("apiKey"), "secret": secrets.get("secret"), "password": secrets.get("password") or None,
            "enableRateLimit": True, "options": opts,
        })
        if testnet:
            try:
                self.x.set_sandbox_mode(True)
            except Exception:
                raise ExchangeError("This exchange has no test network in the app.")
        self.id = exchange_id
        self.markets = {}

    async def load(self):
        self.markets = await self.x.load_markets()

    async def close(self):
        try:
            await self.x.close()
        except Exception:
            pass

    def resolve(self, symbol):
        """'AAVE/USDT' -> the exchange's linear perpetual, e.g. 'AAVE/USDT:USDT'."""
        base = symbol.split("/")[0]
        for b in GOLD_ALTERNATIVES.get(base, [base]):
            for cand in (f"{b}/USDT:USDT",):
                m = self.markets.get(cand)
                if m and m.get("swap") and m.get("linear") and m.get("active", True) is not False:
                    return cand
        return None

    async def equity(self):
        bal = await self.x.fetch_balance()
        usdt = bal.get("USDT") or {}
        total = usdt.get("total")
        if total is None:
            total = (bal.get("total") or {}).get("USDT", 0)
        return float(total or 0)

    async def price(self, msym):
        t = await self.x.fetch_ticker(msym)
        p = t.get("last") or t.get("close") or t.get("bid")
        if not p:
            raise ExchangeError(f"No price for {msym}")
        return float(p)

    async def position(self, msym):
        """(side, contracts, entry_price) or (None, 0, None)."""
        try:
            ps = await self.x.fetch_positions([msym])
        except Exception:
            ps = [p for p in await self.x.fetch_positions() if p.get("symbol") == msym]
        for p in ps:
            c = float(p.get("contracts") or 0)
            if p.get("symbol") == msym and c > 0:
                return p.get("side"), c, float(p.get("entryPrice") or 0) or None
        return None, 0.0, None

    def max_leverage(self, msym):
        """The most leverage the exchange allows on this coin (None if it doesn't say)."""
        try:
            v = ((self.markets[msym].get("limits") or {}).get("leverage") or {}).get("max")
            return int(float(v)) if v else None
        except (KeyError, TypeError, ValueError):
            return None

    async def current_leverage(self, msym, side=None):
        """The leverage the account is really set to on this coin, or None if it can't be read."""
        try:
            lv = await self.x.fetch_leverage(msym)
            vals = [lv.get("longLeverage"), lv.get("shortLeverage")] if side is None else \
                [lv.get("longLeverage" if side == "long" else "shortLeverage")]
            vals = [float(v) for v in vals if v]
            if vals:
                return int(round(max(vals)))
        except Exception:
            pass
        try:
            for p in await self.x.fetch_positions([msym]):
                if p.get("symbol") == msym and p.get("leverage"):
                    return int(round(float(p["leverage"])))
        except Exception:
            pass
        return None

    async def prepare(self, msym, leverage, side=None):
        """Isolated margin at the trade's leverage. Tries three times, then reads back what the exchange really
        uses. Returns that leverage, or None if it can't be read (the caller then places no order)."""
        for attempt in range(3):
            for call in (lambda: self.x.set_margin_mode("isolated", msym, {"leverage": leverage}),
                         lambda: self.x.set_leverage(leverage, msym)):
                try:
                    await call()
                except Exception:
                    pass
            now = await self.current_leverage(msym, side)
            if now == leverage:
                return now
            await asyncio.sleep(1 + attempt)
        return await self.current_leverage(msym, side)

    async def change_leverage(self, msym, leverage, side=None):
        """Change the leverage of an open position (the bot sent a new one). Returns the leverage now in use."""
        try:
            await self.x.set_leverage(leverage, msym)
        except Exception:
            pass
        return await self.current_leverage(msym, side)

    def contracts_for(self, msym, notional_usd, price):
        m = self.markets[msym]
        cs = float(m.get("contractSize") or 1)
        amount = notional_usd / price / cs
        amount = float(self.x.amount_to_precision(msym, amount))
        lim = (m.get("limits") or {}).get("amount") or {}
        if lim.get("min") and amount < float(lim["min"]):
            return 0.0
        cost_min = ((m.get("limits") or {}).get("cost") or {}).get("min")
        if cost_min and amount * cs * price < float(cost_min):
            return 0.0
        return amount

    def round_amount(self, msym, amount):
        return float(self.x.amount_to_precision(msym, amount))

    async def market(self, msym, side, amount, reduce_only=False):
        params = {"reduceOnly": True} if reduce_only else {}
        o = await self.x.create_order(msym, "market", side, amount, None, params)
        return o

    async def place_stop(self, msym, close_side, amount, stop_price):
        params = {"reduceOnly": True, "stopPrice": stop_price, "triggerPrice": stop_price}
        o = await self.x.create_order(msym, "market", close_side, amount, None, params)
        return o.get("id")

    async def cancel_order(self, msym, order_id):
        try:
            await self.x.cancel_order(order_id, msym, {"stop": True, "trigger": True})
        except Exception:
            try:
                await self.x.cancel_order(order_id, msym)
            except Exception:
                pass


class PaperExchange:
    """Practice mode: real prices from a public market feed (or fixed test prices), fake money."""
    paper = True
    id = "paper"

    def __init__(self, store, price_source=None, start_balance=10000.0):
        self.store = store
        self.price_source = price_source  # async fn(symbol)->price, or None for public feed
        self.book = store.state.setdefault("paper", {"balance": start_balance, "positions": {}})
        self.markets = {}
        self.feed = None

    async def load(self):
        if self.price_source is None:
            self.feed = ccxt.bybit({"enableRateLimit": True, "options": {"defaultType": "swap"}})
            self.markets = await self.feed.load_markets()

    async def close(self):
        if self.feed:
            await self.feed.close()

    def resolve(self, symbol):
        base = symbol.split("/")[0]
        if self.price_source is not None:
            return f"{base}/USDT:USDT"
        for b in GOLD_ALTERNATIVES.get(base, [base]):
            if f"{b}/USDT:USDT" in self.markets:
                return f"{b}/USDT:USDT"
        return None

    async def price(self, msym):
        if self.price_source is not None:
            return float(await self.price_source(msym))
        t = await self.feed.fetch_ticker(msym)
        return float(t["last"])

    async def equity(self):
        eq = self.book["balance"]
        for msym, p in self.book["positions"].items():
            px = await self.price(msym)
            eq += (px - p["entry"]) * p["qty"] * (1 if p["side"] == "long" else -1)
        return eq

    async def position(self, msym):
        p = self.book["positions"].get(msym)
        return (p["side"], p["qty"], p["entry"]) if p else (None, 0.0, None)

    def max_leverage(self, msym):
        return None

    async def current_leverage(self, msym, side=None):
        return self.book.setdefault("leverage", {}).get(msym)

    async def prepare(self, msym, leverage, side=None):
        self.book.setdefault("leverage", {})[msym] = int(leverage)
        return int(leverage)

    async def change_leverage(self, msym, leverage, side=None):
        return await self.prepare(msym, leverage, side)

    def contracts_for(self, msym, notional_usd, price):
        q = notional_usd / price
        return math.floor(q * 1e6) / 1e6

    def round_amount(self, msym, amount):
        return math.floor(amount * 1e6) / 1e6

    async def market(self, msym, side, amount, reduce_only=False):
        px = await self.price(msym)
        fee = amount * px * 0.0004
        pos = self.book["positions"].get(msym)
        trade_side = "long" if side == "buy" else "short"
        if pos and pos["side"] != trade_side:  # closing or reducing
            q = min(amount, pos["qty"])
            pnl = (px - pos["entry"]) * q * (1 if pos["side"] == "long" else -1)
            self.book["balance"] += pnl - fee
            pos["qty"] = round(pos["qty"] - q, 10)
            if pos["qty"] <= 1e-9:
                del self.book["positions"][msym]
        elif not reduce_only:
            if pos:
                tot = pos["qty"] + amount
                pos["entry"] = (pos["entry"] * pos["qty"] + px * amount) / tot
                pos["qty"] = tot
            else:
                self.book["positions"][msym] = {"side": trade_side, "qty": amount, "entry": px}
            self.book["balance"] -= fee
        self.store.save_state()
        return {"id": f"paper-{int(time.time()*1000)}", "average": px, "filled": amount}

    async def place_stop(self, msym, close_side, amount, stop_price):
        return None  # practice mode does not simulate stops

    async def cancel_order(self, msym, order_id):
        return None


async def test_connection(exchange_id, secrets, testnet=False):
    """Used by the setup page: can we log in, and how much USDT is there?"""
    ex = LiveExchange(exchange_id, secrets, testnet)
    try:
        await ex.load()
        eq = await ex.equity()
        return {"ok": True, "equity": eq}
    except Exception as e:  # report the exchange's own message
        return {"ok": False, "error": str(e)[:300]}
    finally:
        await ex.close()
