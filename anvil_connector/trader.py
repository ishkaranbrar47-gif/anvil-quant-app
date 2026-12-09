"""Turns trade decisions from Anvil Quant into orders on the customer's own exchange account.

Rules:
- only positions this app opened are ever touched (tracked in positions.json);
- closes are retried until the exchange confirms the position is flat;
- sizing is fixed for everyone: up to 25% of the balance, up to 16x; the strategy decides each trade inside that;
- leverage is set on the exchange and read back before any order: never above the trade's own leverage;
- the plan's fund cap limits how much of the account trades are sized from;
- a loss guard (guard.py) keeps every trade inside a 15% daily and a 25% overall loss limit.
"""
import asyncio
import time

from .guard import Guard, CUT, stop_of
from .store import allocation_pct, leverage_cap, USE_STOPS, JOIN_LATE_MINUTES, JOIN_LATE_MAX_MOVE_PCT


def fee_usd(order):
    """Trading fee of an order in USDT/USDC, if the exchange reported it."""
    fees = order.get("fees") or ([order["fee"]] if order.get("fee") else [])
    total = 0.0
    for f in fees:
        try:
            if f and str(f.get("currency", "")).upper() in ("USDT", "USDC", "USD") and f.get("cost") is not None:
                total += abs(float(f["cost"]))
        except (TypeError, ValueError):
            pass
    return total


class Trader:
    def __init__(self, store, exchange, log, report):
        self.store = store
        self.ex = exchange
        self.log = log            # fn(level, text)
        self.report = report      # async fn(dict) -> sends a report to Anvil Quant
        self.fund_cap = 0
        self.strategies = []
        self.no_new = False       # profit share: the fee balance is too low for new trades
        self.share_min = 0        # profit share: the balance needed before the app starts trading
        self.lock = asyncio.Lock()
        self.guard = Guard(store)
        self.last_opnl = None

    @property
    def positions(self):
        return self.store.state.setdefault("positions", {})

    def key(self, strategy, symbol):
        return f"{strategy}:{symbol}"

    # ---------------- sizing ----------------
    async def trading_fund(self):
        eq = await self.ex.equity()
        # the plan caps the exchange balance the app counts; it trades with up to 25% of that,
        # and the strategy decides how much of it each trade uses
        counted = min(eq, float(self.fund_cap)) if self.fund_cap else eq
        fund = counted * allocation_pct(self.store.cfg) / 100.0
        return fund, eq

    def counted(self, eq):
        return min(eq, float(self.fund_cap)) if self.fund_cap else eq

    async def prices(self):
        out = {}
        for k, p in self.positions.items():
            try:
                out[k] = float(await self.ex.price(p["msym"]))
            except Exception:
                pass
        return out

    async def guarded(self, eq, notional, price, stop, lev, side):
        """The loss guard's share (0..1) of this trade's normal size, and the reason when it is 0."""
        if stop:
            risk = notional * abs(price - float(stop)) / price
        else:
            risk = notional / max(1, lev) * CUT
        return self.guard.scale(self.counted(eq), self.positions, await self.prices(), risk)

    async def guard_tick(self):
        """Every few seconds: new UTC day, and the two loss limits (open trades included)."""
        eq = await self.ex.equity()
        prices = await self.prices()
        act = self.guard.check(self.counted(eq), self.positions, prices)
        self.last_opnl = self.guard.open_pnl(self.positions, prices)
        if act and self.positions:
            if act == "stop":
                self.log("error", "Loss guard: the overall loss limit was reached. Closing every trade the app opened; no new trades until you switch them back on.")
            else:
                self.log("error", "Loss guard: today's loss limit was reached. Closing every trade the app opened; no new trades until 00:00 UTC.")
            for pos in list(self.positions.values()):
                await self.close(pos["strategy"], pos["symbol"], pos.get("signal_id"), reason="guard")
        elif act:
            self.log("warn", "Loss guard: " + ("the overall loss limit was reached: no new trades until you switch them back on." if act == "stop" else "today's loss limit was reached: no new trades until 00:00 UTC."))
        return act

    def margin_in_use(self):
        return sum(p["qty"] * p["entry"] / max(1, p["lev"]) for p in self.positions.values())

    def size(self, fund, notional, lev, base_margin):
        """Trade size (notional) for this leverage. When the leverage in use is lower than the strategy's
        (16x cap, the coin's own limit), the trade keeps its size with more margin. Either way all open trades
        together stay inside the trading fund: if it is nearly used up, the trade is made smaller."""
        need = notional / lev
        # all open trades together never use more than the trading fund (up to 25% of the balance)
        free = fund - self.margin_in_use()
        free = free if free > 0.01 else 0.0   # a fraction of a cent left over from rounding counts as full
        if need <= free:
            return notional, False
        return free * lev, True

    def allowed(self, strategy):
        return strategy in self.strategies

    # ---------------- signals ----------------
    async def handle(self, s):
        sid = s.get("id")
        seen = self.store.state.setdefault("seen", [])
        if sid in seen:
            return
        async with self.lock:
            try:
                a = s["action"]
                if a == "open":
                    await self.open(s)
                elif a == "add":
                    await self.add(s)
                elif a == "reduce":
                    await self.reduce(s)
                elif a == "close":
                    await self.close(s["strategy"], s["symbol"], sid, reason="signal")
                elif a == "update":
                    await self.update(s)
            except Exception as e:
                self.log("error", f"{s.get('symbol')}: {a} failed: {e}")
                await self.report({"signal_id": sid, "status": "failed", "symbol": s.get("symbol"), "detail": str(e)[:250]})
            seen.append(sid)
            self.store.save_state()

    async def open(self, s, late=False):
        k = self.key(s["strategy"], s["symbol"])
        sid = s["id"]
        if not self.allowed(s["strategy"]):
            return await self.skip(sid, s["symbol"], "this strategy isn't in your plan")
        if self.store.cfg.get("paused"):
            return await self.skip(sid, s["symbol"], "paused: new trades are off")
        if self.no_new:
            return await self.skip(sid, s["symbol"], "fee balance too low for new trades: top it up in your dashboard")
        if k in self.positions:
            return await self.skip(sid, s["symbol"], "already in this trade")
        msym = self.ex.resolve(s["symbol"])
        if not msym:
            return await self.skip(sid, s["symbol"], f"{s['symbol']} is not listed on this exchange")
        side, qty_now, _ = await self.ex.position(msym)
        if qty_now > 0:
            return await self.skip(sid, s["symbol"], "you already hold a position in this coin that the app did not open")
        fund, eq = await self.trading_fund()
        if self.share_min and not self.store.state.get("share_started"):
            if eq < self.share_min:
                return await self.skip(sid, s["symbol"], f"profit share is for exchange balances over ${self.share_min:,.0f}: "
                                                         f"this one has ${eq:,.0f}. Add funds, or choose a monthly plan in your dashboard")
            self.store.state["share_started"] = True  # once started, a dip below the minimum doesn't stop it
        sig_lev = max(1, int(round(float(s["leverage"]))))
        want = min(sig_lev, leverage_cap())
        coin_max = self.ex.max_leverage(msym)
        if coin_max:
            want = min(want, coin_max)
        margin = fund * float(s["weight"])
        price = await self.ex.price(msym)
        if self.ex.contracts_for(msym, margin * sig_lev, price) <= 0:
            return await self.skip(sid, s["symbol"], f"trade too small for the exchange minimum (trading fund ${fund:,.0f})")
        # set the leverage and read back what the exchange really uses before any order goes in
        lev = await self.ex.prepare(msym, want, s["side"])
        if lev is None:
            return await self.skip(sid, s["symbol"], f"the exchange didn't confirm the leverage ({want}x), so no order was placed")
        if lev > want:
            return await self.skip(sid, s["symbol"], f"the exchange kept {lev}x on this coin, above the trade's {want}x, so no order was placed")
        # the strategy's trade size; a lower leverage changes the margin, not the size
        notional, shrunk = self.size(fund, margin * sig_lev, lev, margin)
        if notional <= 0:
            return await self.skip(sid, s["symbol"], "open trades already use the app's full 25% of the balance")
        k_guard, why = await self.guarded(eq, notional, price, s.get("stop"), sig_lev, s["side"])
        if k_guard <= 0:
            return await self.skip(sid, s["symbol"], why)
        if k_guard < 1:
            notional *= k_guard
            self.log("info", f"loss guard: {s['symbol']} opened at {k_guard:.0%} of its size to stay inside today's loss limits")
        amount = self.ex.contracts_for(msym, notional, price)
        if amount <= 0:
            return await self.skip(sid, s["symbol"], f"trade too small for the exchange minimum (trading fund ${fund:,.0f})")
        o = await self.ex.market(msym, "buy" if s["side"] == "long" else "sell", amount)
        fill = float(o.get("average") or price)
        pos = {"strategy": s["strategy"], "symbol": s["symbol"], "msym": msym, "side": s["side"], "qty": amount,
               "entry": fill, "lev": lev, "sig_lev": sig_lev, "opened": int(time.time()), "signal_id": sid, "stop_id": None,
               "fees": fee_usd(o)}
        self.positions[k] = pos
        self.store.save_state()
        if s.get("stop") and USE_STOPS:
            await self.set_stop(pos, float(s["stop"]))
        how = f"{lev}x" + (f" (the strategy used {sig_lev}x: same trade size, more margin)" if lev < sig_lev and not shrunk else "")
        if shrunk:
            how += f" (the strategy used {sig_lev}x, and the trading fund had room only for a smaller trade)"
        self.log("trade", f"{'Joined late: ' if late else ''}opened {s['side']} {s['symbol']} · {amount:g} at {fill:g} · {how}")
        await self.report({"signal_id": sid, "status": "filled", "symbol": s["symbol"], "qty": amount, "avg_price": fill, "equity": eq})

    async def add(self, s):
        k = self.key(s["strategy"], s["symbol"])
        pos = self.positions.get(k)
        if not pos:
            return await self.skip(s["id"], s["symbol"], "not in this trade")
        if self.store.cfg.get("paused"):
            return await self.skip(s["id"], s["symbol"], "paused: not adding")
        fund, eq = await self.trading_fund()
        price = await self.ex.price(pos["msym"])
        margin = fund * float(s["weight"])
        sig_lev = pos.get("sig_lev", pos["lev"])
        notional, _ = self.size(fund, margin * sig_lev, pos["lev"], margin)
        if notional <= 0:
            return await self.skip(s["id"], s["symbol"], "open trades already use the app's full 25% of the balance: not adding")
        k_guard, why = await self.guarded(eq, notional, price, pos.get("stop_price") or stop_of(pos), sig_lev, pos["side"])
        if k_guard <= 0:
            return await self.skip(s["id"], s["symbol"], why + ": not adding")
        notional *= k_guard
        amount = self.ex.contracts_for(pos["msym"], notional, price)
        if amount <= 0:
            return await self.skip(s["id"], s["symbol"], "add too small for the exchange minimum")
        o = await self.ex.market(pos["msym"], "buy" if pos["side"] == "long" else "sell", amount)
        px = float(o.get("average") or price)
        # keep the average entry price right, so profit is worked out correctly
        pos["entry"] = (pos["entry"] * pos["qty"] + px * amount) / (pos["qty"] + amount)
        pos["fees"] = pos.get("fees", 0.0) + fee_usd(o)
        pos["qty"] += amount
        self.store.save_state()
        if pos.get("stop_price"):
            await self.set_stop(pos, pos["stop_price"])
        self.log("trade", f"added to {pos['side']} {s['symbol']} · {amount:g}")
        await self.report({"signal_id": s["id"], "status": "filled", "symbol": s["symbol"], "qty": amount, "avg_price": o.get("average"), "equity": eq})

    async def reduce(self, s):
        k = self.key(s["strategy"], s["symbol"])
        pos = self.positions.get(k)
        if not pos:
            return await self.skip(s["id"], s["symbol"], "not in this trade")
        _, held, _ = await self.ex.position(pos["msym"])
        held = min(held, pos["qty"]) if held else pos["qty"]
        try:
            amount = self.ex.round_amount(pos["msym"], held * float(s["weight"]))
        except Exception:
            amount = 0.0
        if amount <= 0:
            return await self.skip(s["id"], s["symbol"], "nothing to reduce")
        before = pos["qty"]
        o = await self.ex.market(pos["msym"], "sell" if pos["side"] == "long" else "buy", amount, reduce_only=True)
        avg = float(o.get("average") or 0) or None
        realized = None
        if avg and pos.get("entry"):
            # profit on the part closed, after its share of the entry fee and the exit fee
            share = min(1.0, amount / before) if before else 1.0
            entry_fee = pos.get("fees", 0.0) * share
            pos["fees"] = pos.get("fees", 0.0) - entry_fee
            realized = (avg - pos["entry"]) * amount * (1 if pos["side"] == "long" else -1) - entry_fee - fee_usd(o)
        pos["qty"] = max(0.0, pos["qty"] - amount)
        self.guard.add_realized(realized)
        self.store.save_state()
        if pos.get("stop_price"):
            await self.set_stop(pos, pos["stop_price"])
        self.log("trade", f"took part profit on {s['symbol']} · {amount:g}" + (f" · P&L {realized:+.2f} USDT" if realized is not None else ""))
        await self.report({"signal_id": s["id"], "status": "filled", "symbol": s["symbol"], "qty": amount, "avg_price": avg, "realized_pnl": realized})

    async def update(self, s):
        pos = self.positions.get(self.key(s["strategy"], s["symbol"]))
        if not pos:
            return
        if s.get("leverage"):
            want = min(max(1, int(round(float(s["leverage"])))), leverage_cap())
            coin_max = self.ex.max_leverage(pos["msym"])
            if coin_max:
                want = min(want, coin_max)
            if want != pos["lev"]:
                now = await self.ex.change_leverage(pos["msym"], want, pos["side"])
                if now == want:
                    pos["lev"], pos["sig_lev"] = now, max(1, int(round(float(s["leverage"]))))
                    self.store.save_state()
                    self.log("info", f"changed the leverage on {s['symbol']} to {now}x, as the bot did")
                else:
                    self.log("warn", f"the exchange didn't change the leverage on {s['symbol']} to {want}x"
                                     f" (it shows {now}x)" if now else f"the exchange didn't change the leverage on {s['symbol']} to {want}x")
        if s.get("stop") and USE_STOPS:
            await self.set_stop(pos, float(s["stop"]))
            self.log("info", f"moved the stop on {s['symbol']} to {float(s['stop']):g}")

    async def set_stop(self, pos, price):
        if pos.get("stop_id"):
            await self.ex.cancel_order(pos["msym"], pos["stop_id"])
        try:
            pos["stop_id"] = await self.ex.place_stop(pos["msym"], "sell" if pos["side"] == "long" else "buy", pos["qty"], price)
            pos["stop_price"] = price
        except Exception as e:
            pos["stop_id"] = None
            self.log("warn", f"could not place the stop on {pos['symbol']}: {e}")
        self.store.save_state()

    async def close(self, strategy, symbol, sid=None, reason="signal"):
        """Close a position the app opened, retrying until the exchange shows it flat."""
        k = self.key(strategy, symbol)
        pos = self.positions.get(k)
        if not pos:
            if sid:
                await self.skip(sid, symbol, "not in this trade")
            return
        if pos.get("stop_id"):
            await self.ex.cancel_order(pos["msym"], pos["stop_id"])
        delay, realized, avg = 1.0, None, None
        for attempt in range(1, 13):
            try:
                side, held, entry = await self.ex.position(pos["msym"])
                if held <= 0:
                    break  # already flat (stop hit, or closed by hand)
                q = min(held, pos["qty"]) if side == pos["side"] else 0
                if q <= 0:
                    break
                o = await self.ex.market(pos["msym"], "sell" if pos["side"] == "long" else "buy", q, reduce_only=True)
                avg = float(o.get("average") or 0) or None
                if avg and pos.get("entry"):
                    # add up every exit order (a close can take more than one), after fees
                    part = (avg - pos["entry"]) * q * (1 if pos["side"] == "long" else -1) - fee_usd(o)
                    realized = (realized or 0.0) + part
            except Exception as e:
                self.log("warn", f"closing {symbol} failed (try {attempt}): {e}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
            _, held, _ = await self.ex.position(pos["msym"])
            if held <= 0:
                break
        else:
            self.log("error", f"could not close {symbol} after many tries. Close it on the exchange now.")
            if sid:
                await self.report({"signal_id": sid, "status": "failed", "symbol": symbol, "detail": "close not confirmed"})
            return
        note = ""
        if realized is None and pos.get("entry"):
            # already flat when the app looked (stop hit, or closed by hand): estimate the result
            # from the stop price, or the current price, so losses count as well as gains
            try:
                px = float(pos.get("stop_price") or await self.ex.price(pos["msym"]))
                realized = (px - pos["entry"]) * pos["qty"] * (1 if pos["side"] == "long" else -1)
                avg = avg or px
                note = "already closed on the exchange; result estimated from " + ("the stop price" if pos.get("stop_price") else "the market price")
            except Exception:
                realized = None
        if realized is not None:
            realized -= pos.get("fees", 0.0)  # what's left of the entry fees
        del self.positions[k]
        self.guard.add_realized(realized)
        self.store.save_state()
        why = {"signal": "", "catch-up": " (caught up after being offline)", "manual": " (you closed it from the app)",
               "guard": " (loss guard)"}.get(reason, "")
        self.log("trade", f"closed {pos['side']} {symbol}{why}" + (f" · P&L {realized:+.2f} USDT" if realized is not None else ""))
        try:
            eq = await self.ex.equity()
        except Exception:
            eq = None
        if sid:
            await self.report({"signal_id": sid, "status": "filled", "symbol": symbol, "qty": pos["qty"], "avg_price": avg, "realized_pnl": realized, "equity": eq, "detail": note or None})

    async def skip(self, sid, symbol, why):
        self.log("info", f"skipped {symbol}: {why}")
        await self.report({"signal_id": sid, "status": "skipped", "symbol": symbol, "detail": why})

    # ---------------- catching up after being offline ----------------
    async def reconcile(self, engine_positions):
        """The server says what the bot holds now. Close what it no longer holds; join recent trades."""
        async with self.lock:
            held = {self.key(p["strategy"], p["symbol"]): p for p in engine_positions}
            for k, pos in list(self.positions.items()):
                h = held.get(k)
                ids_differ = h is not None and h.get("signal_id") not in (None, "", "snapshot") and pos.get("signal_id") and h["signal_id"] != pos["signal_id"]
                if h is None or h.get("side") != pos["side"] or ids_differ:
                    self.log("info", f"{pos['symbol']} was closed by the bot while the app was away: closing it now")
                    await self.close(pos["strategy"], pos["symbol"], pos.get("signal_id"), reason="catch-up")
            window = JOIN_LATE_MINUTES * 60
            for k, p in held.items():
                if k in self.positions or window <= 0 or self.no_new:
                    continue
                if time.time() - float(p["opened_at"]) > window:
                    continue
                if p["signal_id"] in self.store.state.get("seen", []):
                    continue
                msym = self.ex.resolve(p["symbol"])
                if not msym or not p.get("entry_price"):
                    continue
                px = await self.ex.price(msym)
                move = abs(px - p["entry_price"]) / p["entry_price"] * 100
                if move > JOIN_LATE_MAX_MOVE_PCT:
                    continue
                s = {"id": p["signal_id"], "strategy": p["strategy"], "symbol": p["symbol"], "action": "open",
                     "side": p["side"], "weight": p["weight"], "leverage": p["leverage"], "stop": p.get("stop")}
                try:
                    await self.open(s, late=True)
                except Exception as e:
                    self.log("warn", f"could not join {p['symbol']} late: {e}")
                self.store.state.setdefault("seen", []).append(p["signal_id"])
            self.store.save_state()

    async def close_all(self):
        for pos in list(self.positions.values()):
            await self.close(pos["strategy"], pos["symbol"], None, reason="manual")
