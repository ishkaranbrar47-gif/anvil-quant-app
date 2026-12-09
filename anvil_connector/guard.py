"""Loss guard: the same rules as the strategy's own HyroTrader guard, with Anvil Quant's limits.

Limits (fixed for everyone, like the rest of the sizing):
- daily loss: 15% of the balance the app counts, measured from the start of the UTC day, open trades included,
  so giving back an open profit counts as a loss of the day;
- overall loss: 25% of the balance the app counted when it started trading (or when it was last resumed
  after hitting this limit), a fixed floor like a prop firm's maximum loss.

What it does, exactly like the HyroTrader guard:
- sizes every new trade (and every add) so that today's loss so far + every open trade ending at its stop +
  the new trade ending at its stop stays inside ENTRY_BUDGET of the daily limit, and still leaves MAX_BUFFER
  of the overall allowance untouched. A trade that would shrink below MIN_SIZE of its normal size is skipped;
- closes everything the app opened, and opens nothing more until 00:00 UTC, when today's loss (open trades
  included, checked every few seconds) reaches FLATTEN_AT of the daily limit;
- closes everything and stops new trades when the overall loss reaches MAX_FLATTEN_AT of the allowance.
  Trading starts again only when the customer switches new trades back on, which starts a new allowance.
It never adds size, never reopens a closed trade, and does nothing while the account is inside these lines.

Losses are counted from the app's own trades (closed results + open results), not from balance changes,
so deposits, withdrawals and the customer's own trades never trigger it.
"""
import time

from .store import DAILY_LOSS_PCT, MAX_LOSS_PCT

ENTRY_BUDGET = 0.80     # new trades must fit, at their stops, inside 80% of the daily limit
FLATTEN_AT = 0.85       # today's loss at 85% of the daily limit: close everything until 00:00 UTC
MAX_BUFFER = 0.10       # open trades at their stops must leave 10% of the overall allowance untouched
MAX_FLATTEN_AT = 0.90   # overall loss at 90% of the allowance: close everything and stop
MIN_SIZE = 0.30         # a trade the guard would cut below 30% of its normal size is skipped instead
CUT = 0.30              # the strategy's own loss cut, used when a trade has no stop price


def utc_day(t=None):
    return time.strftime("%Y-%m-%d", time.gmtime(t if t is not None else time.time()))


def sign(side):
    return 1 if side == "long" else -1


def stop_of(pos):
    if pos.get("stop_price"):
        return float(pos["stop_price"])
    return pos["entry"] * (1 - sign(pos["side"]) * CUT / max(1, pos["lev"]))


class Guard:
    def __init__(self, store):
        self.store = store

    @property
    def st(self):
        return self.store.state.setdefault("guard", {})

    # ---------- numbers ----------
    @staticmethod
    def open_pnl(positions, prices):
        tot = 0.0
        for k, p in positions.items():
            px = prices.get(k)
            if px:
                tot += (px - p["entry"]) * p["qty"] * sign(p["side"]) - p.get("fees", 0.0)
        return tot

    @staticmethod
    def open_risk(positions, prices):
        """What every open trade still loses if it ends at its stop, from the current price."""
        tot = 0.0
        for k, p in positions.items():
            px = prices.get(k) or p["entry"]
            tot += max(0.0, (px - stop_of(p)) * p["qty"] * sign(p["side"]))
        return tot

    def observe(self, counted, positions, prices, now=None):
        """Start a new UTC day or a first allowance when needed. counted = the balance the app counts."""
        st, day, opnl = self.st, utc_day(now), self.open_pnl(positions, prices)
        if not st.get("ref_balance"):
            st.update(ref_balance=counted, ref_realized=0.0, ref_open=opnl, stopped=False)
        if st.get("day") != day:
            st.update(day=day, day_balance=counted, day_realized=0.0, day_open=opnl, halted=False)
        return opnl

    def add_realized(self, x):
        if x is None:
            return
        st = self.st
        st["day_realized"] = st.get("day_realized", 0.0) + x
        st["ref_realized"] = st.get("ref_realized", 0.0) + x
        self.store.save_state()

    def losses(self, opnl):
        st = self.st
        day_loss = -(st.get("day_realized", 0.0) + opnl - st.get("day_open", 0.0))
        total_loss = -(st.get("ref_realized", 0.0) + opnl - st.get("ref_open", 0.0))
        return day_loss, total_loss

    def limits(self):
        st = self.st
        return st.get("day_balance", 0.0) * DAILY_LOSS_PCT / 100.0, st.get("ref_balance", 0.0) * MAX_LOSS_PCT / 100.0

    # ---------- decisions ----------
    def blocked(self):
        st = self.st
        if st.get("stopped"):
            return f"the overall loss limit ({MAX_LOSS_PCT:g}%) was reached: switch new trades back on to start again"
        if st.get("halted") and st.get("day") == utc_day():
            return f"the daily loss limit ({DAILY_LOSS_PCT:g}%) was reached: no new trades until 00:00 UTC"
        return None

    def scale(self, counted, positions, prices, new_risk):
        """Share (0..1) of its normal size a new trade or add may have; 0 = skip. Returns (scale, reason)."""
        why = self.blocked()
        if why:
            return 0.0, why
        opnl = self.observe(counted, positions, prices)
        day_loss, total_loss = self.losses(opnl)
        daily, allowance = self.limits()
        risk = self.open_risk(positions, prices)
        room = min(ENTRY_BUDGET * daily - day_loss - risk, (1 - MAX_BUFFER) * allowance - total_loss - risk)
        if new_risk <= 0 or room >= new_risk:
            return 1.0, None
        k = max(0.0, room / new_risk)
        if k < MIN_SIZE:
            return 0.0, "the loss guard has no room for this trade today (it would be under 30% of its size)"
        return k, None

    def check(self, counted, positions, prices):
        """Returns 'stop', 'halt' or None. Called every few seconds and after fills."""
        opnl = self.observe(counted, positions, prices)
        st = self.st
        day_loss, total_loss = self.losses(opnl)
        daily, allowance = self.limits()
        if not st.get("stopped") and allowance > 0 and total_loss >= MAX_FLATTEN_AT * allowance:
            st.update(stopped=True, stopped_at=int(time.time()))
            self.store.save_state()
            return "stop"
        if not st.get("halted") and daily > 0 and day_loss >= FLATTEN_AT * daily:
            st.update(halted=True, halted_at=int(time.time()))
            self.store.save_state()
            return "halt"
        return None

    def resume(self):
        """After the overall limit: a new allowance from the balance at the next check."""
        st = self.st
        if st.get("stopped"):
            for k in ("ref_balance", "ref_realized", "ref_open", "stopped", "stopped_at"):
                st.pop(k, None)
            self.store.save_state()
            return True
        return False

    def summary(self, opnl=None):
        st = self.st
        daily, allowance = self.limits()
        out = {"daily_limit_pct": DAILY_LOSS_PCT, "max_loss_pct": MAX_LOSS_PCT, "stopped": bool(st.get("stopped")),
               "halted_today": bool(st.get("halted") and st.get("day") == utc_day())}
        if opnl is not None and st.get("ref_balance"):
            d, t = self.losses(opnl)
            out.update(today_loss=round(max(0.0, d), 2), daily_limit=round(daily, 2), total_loss=round(max(0.0, t), 2), max_loss=round(allowance, 2))
        return out
