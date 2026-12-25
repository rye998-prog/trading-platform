import math
import threading
import time
import uuid

from .broker import FINISHED, OrderRejected, OrderUnsure
from .strategy import SLOW, signal

LOST_ORDER_SECONDS = 120
# How long to wait after the broker refuses an order. Exits retry sooner.
RETRY_SECONDS = {"buy": 3600, "sell": 300}


class Engine:
    """States: running; paused (no new buys, exits still work); liquidating
    (sell everything, then pause)."""

    def __init__(self, cfg, broker, store):
        self.cfg, self.broker, self.store = cfg, broker, store
        self.snapshot = {"ready": False}
        self.error = ""

    @property
    def state(self):
        return self.store.get("state", "running")

    def pause(self):
        self.store.set("state", "paused")

    def liquidate(self, why="You pressed Sell everything"):
        self.store.set("why", why)
        self.store.set("state", "liquidating")

    def resume(self):
        positions, realized = self.store.book()
        profit = self.snapshot.get("profit", realized) if positions else realized
        # After the loss limit, count from here, or it would trip again at once.
        # An ordinary pause must not reset the count.
        if self.store.get("limit_hit") or (not positions and self._over_limit(profit)):
            self.store.set("loss_base", profit)
            self.store.set("limit_hit", "")
        self.store.set("why", "")
        self.store.set("state", "running")

    def _over_limit(self, profit):
        loss = float(self.store.get("loss_base", "0")) - profit
        return loss >= self.cfg.budget * self.cfg.max_loss_pct / 100

    def _reconcile(self):
        """Ask the broker what became of every unfinished order."""
        for o in self.store.run("SELECT * FROM orders WHERE status='open'"):
            found = self.broker.order(o["id"])
            if found:
                status, filled, price = found
                # Finished without filling completely counts as failed, so it isn't resent at once.
                state = "done" if status == "filled" else "failed" if status in FINISHED else "open"
                self.store.run("UPDATE orders SET status=?, filled=?, price=?, note=? WHERE id=?",
                               state, filled, price, status, o["id"])
            elif time.time() - o["created"] > LOST_ORDER_SECONDS:
                # A note means the broker reported an error, so this counts as a refusal.
                self.store.run("UPDATE orders SET status=?, note=? WHERE id=?", "failed" if o["note"] else "lost",
                               o["note"] or "never reached broker", o["id"])

    def _order(self, symbol, side, qty, reason):
        order_id = f"bot-{uuid.uuid4()}"
        # Saved before sending: after a crash or timeout we look it up, never resend.
        self.store.run("INSERT INTO orders(id,symbol,side,qty,reason,created,status) VALUES(?,?,?,?,?,?,'open')",
                       order_id, symbol, side, qty, reason, time.time())
        try:
            self.broker.submit(order_id, symbol, side, qty)
        except OrderUnsure as e:  # stays open until _reconcile finds out
            self.store.run("UPDATE orders SET note=? WHERE id=?", str(e) or "unknown error", order_id)
        except OrderRejected as e:
            self.store.run("UPDATE orders SET status='failed', note=? WHERE id=?", str(e), order_id)

    def _busy(self, symbol, side):
        """An order is still open, or the broker refused the same one recently.
        Orders that never reached the broker (lost) can be sent again straight away."""
        return bool(self.store.run(
            "SELECT 1 FROM orders WHERE symbol=? AND (status='open' OR "
            "(status='failed' AND side=? AND created>?))", symbol, side, time.time() - RETRY_SECONDS[side]))

    def _just_traded(self, symbol):
        return bool(self.store.run("SELECT 1 FROM orders WHERE symbol=? AND created>?",
                                   symbol, time.time() - LOST_ORDER_SECONDS))

    def _profit(self, prices):
        positions, realized = self.store.book()
        unrealized = sum(q * (prices[s] - c) for s, (q, c) in positions.items())
        return positions, realized, unrealized

    def tick(self):
        self._reconcile()
        positions, _ = self.store.book()
        prices = self.broker.prices(sorted({*self.cfg.symbols, *positions}))
        for s, p in prices.items():
            self.store.set(f"price:{s}", p)
        # Values a stock with no current price at its last known one, else at cost.
        marks = {s: float(self.store.get(f"price:{s}") or cost) for s, (_, cost) in positions.items()}
        marks.update(prices)
        warnings = [f"{s}: no current price, so its stop loss can't work and profit is an estimate."
                    for s in positions if s not in prices]
        is_open = self.broker.market_open()
        if is_open:
            warnings += self._trade(prices, marks)
        self._reconcile()
        self._publish(marks, is_open, warnings)

    def _trade(self, prices, marks):
        """prices are current. marks also has estimates, for adding up totals only."""
        cfg, warnings = self.cfg, []
        positions, realized, unrealized = self._profit(marks)
        if self.state != "liquidating" and positions and self._over_limit(realized + unrealized):
            self.store.set("limit_hit", "1")
            self.liquidate(f"Loss limit reached ({cfg.max_loss_pct:g}% of budget)")

        closes = self.broker.closes(sorted({*cfg.symbols, *positions}))
        signals = {s: signal(c) for s, c in closes.items()}
        warnings += [f"{s}: not enough price history to follow its trend." for s, c in closes.items() if len(c) < SLOW]
        held = self.broker.holdings() if positions else {}
        unsellable = set()
        for s, (qty, cost) in positions.items():
            if held.get(s, 0) < qty - 1e-6:
                warnings.append(f"{s}: your account holds fewer shares than the bot bought. Not trading it.")
                # The broker's list can lag a fresh trade, so only give up on settled ones.
                if not self._just_traded(s):
                    unsellable.add(s)
                continue
            if self.state == "liquidating":
                reason = "sell everything"
            elif s in prices and prices[s] <= cost * (1 - cfg.stop_loss_pct / 100):
                reason = "stop loss"
            elif signals.get(s) == "sell":
                reason = "trend ended"
            else:
                continue
            if not self._busy(s, "sell"):
                if reason == "stop loss":  # saved first, in case sending fails
                    self.store.set(f"wait:{s}", "1")
                self._order(s, "sell", qty, reason)

        # After a stop loss, wait for the old trend to end before buying again.
        for s, sig in signals.items():
            if sig == "sell":
                self.store.set(f"wait:{s}", "")

        if self.state == "liquidating":
            open_orders = self.store.run("SELECT 1 FROM orders WHERE status='open'")
            if set(positions) <= unsellable and not open_orders:
                self.store.set("state", "paused")
            return warnings

        spent = sum(q * c for q, c in positions.values())
        spent += sum(o["qty"] * float(self.store.get(f"price:{o['symbol']}", "0")) for o in
                     self.store.run("SELECT * FROM orders WHERE status='open' AND side='buy'"))
        room = min(cfg.budget + min(realized, 0) - spent, self.broker.cash())
        for s in cfg.symbols:
            if self.state != "running":
                break
            if (s in positions or s not in prices or signals.get(s) != "buy"
                    or self.store.get(f"wait:{s}") or self._busy(s, "buy")):
                continue
            dollars = min(cfg.budget * cfg.position_pct / 100, room * 0.99)
            lots = self.broker.lots
            qty = math.floor(dollars / prices[s] * lots) / lots
            if lots == 1 and prices[s] > cfg.budget * cfg.position_pct / 100:
                warnings.append(f"{s}: one share costs more than the bot may spend per stock. Raise BUDGET to trade it.")
            if dollars < 5 or qty <= 0:
                continue
            self._order(s, "buy", qty, "uptrend")
            room -= dollars
        return warnings

    def _publish(self, prices, is_open, warnings):
        positions, realized, unrealized = self._profit(prices)
        self.snapshot = {
            "ready": True, "profit": realized + unrealized, "realized": realized,
            "unrealized": unrealized, "market_open": is_open, "warnings": warnings,
            "positions": [{"symbol": s, "qty": q, "cost": c, "price": prices[s],
                           "profit": q * (prices[s] - c)} for s, (q, c) in sorted(positions.items())],
            "updated": time.time()}

    def status(self):
        trades = self.store.run("SELECT symbol,side,qty,filled,price,reason,status,note,created "
                                "FROM orders ORDER BY n DESC LIMIT 15")
        return {**self.snapshot, "mode": self.cfg.mode, "budget": self.cfg.budget, "state": self.state,
                "why": self.store.get("why"), "error": self.error, "trades": [dict(t) for t in trades]}

    def loop(self, stop: threading.Event, seconds, before_tick=lambda: None):
        while not stop.is_set():
            try:
                before_tick()
                self.tick()
                self.error = ""
            except Exception as e:  # keep running: the next tick retries
                self.error = f"{type(e).__name__}: {e}"[:300]
                print("tick failed:", self.error, flush=True)
            stop.wait(seconds)
