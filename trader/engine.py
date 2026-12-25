import math
import threading
import time
import uuid

from .broker import FINISHED, OrderRejected
from .strategy import signal

LOST_ORDER_SECONDS = 120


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
        # The loss limit counts from here, or it would trip again at once.
        self.store.set("loss_base", self.snapshot.get("profit", 0.0))
        self.store.set("why", "")
        self.store.set("state", "running")

    def _reconcile(self):
        """Ask the broker what became of every unfinished order."""
        for o in self.store.run("SELECT * FROM orders WHERE status='open'"):
            found = self.broker.order(o["id"])
            if found:
                status, filled, price = found
                self.store.run("UPDATE orders SET status=?, filled=?, price=?, note=? WHERE id=?",
                               "done" if status in FINISHED else "open", filled, price, status, o["id"])
            elif time.time() - o["created"] > LOST_ORDER_SECONDS:
                self.store.run("UPDATE orders SET status='failed', note='never reached broker' WHERE id=?", o["id"])

    def _order(self, symbol, side, qty, reason):
        order_id = f"bot-{uuid.uuid4()}"
        # Saved before sending: after a crash or timeout we look it up, never resend.
        self.store.run("INSERT INTO orders(id,symbol,side,qty,reason,created,status) VALUES(?,?,?,?,?,?,'open')",
                       order_id, symbol, side, qty, reason, time.time())
        try:
            self.broker.submit(order_id, symbol, side, qty)
        except OrderRejected as e:
            self.store.run("UPDATE orders SET status='failed', note=? WHERE id=?", str(e), order_id)

    def _busy(self, symbol, side):
        """An order is still open, or the same one failed within the hour."""
        return bool(self.store.run(
            "SELECT 1 FROM orders WHERE symbol=? AND (status='open' OR "
            "(status='failed' AND side=? AND created>?))", symbol, side, time.time() - 3600))

    def _profit(self, prices):
        positions, realized = self.store.book()
        unrealized = sum(q * (prices[s] - c) for s, (q, c) in positions.items())
        return positions, realized, unrealized

    def tick(self):
        self._reconcile()
        positions, _ = self.store.book()
        prices = self.broker.prices(sorted({*self.cfg.symbols, *positions}))
        missing = [s for s in positions if s not in prices]
        if missing:
            raise RuntimeError(f"No price for {', '.join(missing)}")
        is_open = self.broker.market_open()
        warnings = self._trade(prices) if is_open else []
        self._reconcile()
        self._publish(prices, is_open, warnings)

    def _trade(self, prices):
        cfg, warnings = self.cfg, []
        positions, realized, unrealized = self._profit(prices)
        loss = float(self.store.get("loss_base", "0")) - realized - unrealized
        if self.state != "liquidating" and loss >= cfg.budget * cfg.max_loss_pct / 100 and positions:
            self.liquidate(f"Loss limit reached ({cfg.max_loss_pct:g}% of budget)")

        signals = {s: signal(c) for s, c in self.broker.closes(sorted({*cfg.symbols, *positions})).items()}
        held = self.broker.holdings() if positions else {}
        for s, (qty, cost) in positions.items():
            if held.get(s, 0) < qty - 1e-6:
                warnings.append(f"{s}: your account holds fewer shares than the bot bought. Not trading it.")
                continue
            if self.state == "liquidating":
                reason = "sell everything"
            elif prices[s] <= cost * (1 - cfg.stop_loss_pct / 100):
                reason = "stop loss"
            elif signals.get(s) == "sell":
                reason = "trend ended"
            else:
                continue
            if not self._busy(s, "sell"):
                self._order(s, "sell", qty, reason)
                if reason == "stop loss":
                    self.store.set(f"wait:{s}", "1")

        # After a stop loss, wait for the old trend to end before buying again.
        for s, sig in signals.items():
            if sig == "sell":
                self.store.set(f"wait:{s}", "")

        if self.state == "liquidating":
            open_orders = self.store.run("SELECT 1 FROM orders WHERE status='open'")
            if not positions and not open_orders:
                self.store.set("state", "paused")
            return warnings

        spent = sum(q * c for q, c in positions.values())
        spent += sum(o["qty"] * prices.get(o["symbol"], 0) for o in
                     self.store.run("SELECT * FROM orders WHERE status='open' AND side='buy'"))
        room = min(cfg.budget + min(realized, 0) - spent, self.broker.cash())
        for s in cfg.symbols:
            if self.state != "running":
                break
            if (s in positions or s not in prices or signals.get(s) != "buy"
                    or self.store.get(f"wait:{s}") or self._busy(s, "buy")):
                continue
            dollars = min(cfg.budget * cfg.position_pct / 100, room * 0.99)
            qty = math.floor(dollars / prices[s] * 10000) / 10000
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
