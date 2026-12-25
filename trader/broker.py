"""Brokers share one interface: market_open, cash, holdings, prices, closes,
submit and order. order() returns (status, filled_qty, avg_price), or None if
the broker has never heard of that order id. lots is how finely one share can be
split: 10000 allows 0.0001 of a share, 1 means whole shares only."""
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

FINISHED = {"filled", "canceled", "expired", "rejected", "done_for_day", "replaced"}


class OrderRejected(Exception):
    pass


class OrderUnsure(Exception):
    """The broker reported an error, but the order may still have gone through."""


class ReplayBroker:
    """Fake money over a list of daily closes. Signals only see earlier days."""

    lots = 10000
    SLIPPAGE = 0.0005  # each trade is filled 0.05% worse than the quoted price

    def __init__(self, series, cash, start=60):
        self.series, self._cash, self.day = series, cash, start
        self._holdings, self._orders = {}, {}

    def advance(self):
        """Move one day on. False when there is no more data."""
        if self.day + 1 >= min(len(s) for s in self.series.values()):
            return False
        self.day += 1
        return True

    def market_open(self):
        return True

    def cash(self):
        return self._cash

    def holdings(self):
        return dict(self._holdings)

    def prices(self, symbols):
        return {s: self.series[s][self.day] for s in symbols}

    def closes(self, symbols):
        return {s: self.series[s][max(0, self.day - 100):self.day] for s in symbols}

    def submit(self, order_id, symbol, side, qty):
        sign = 1 if side == "buy" else -1
        price = self.series[symbol][self.day] * (1 + sign * self.SLIPPAGE)
        held = self._holdings.get(symbol, 0)
        if side == "buy" and qty * price > self._cash:
            raise OrderRejected("not enough cash")
        if side == "sell" and qty > held + 1e-9:
            raise OrderRejected("not enough shares")
        self._cash -= sign * qty * price
        self._holdings[symbol] = held + sign * qty
        self._orders[order_id] = ("filled", qty, price)

    def order(self, order_id):
        return self._orders.get(order_id)


class SimBroker(ReplayBroker):
    """Endless random prices with up and down spells. One step is one day."""

    def __init__(self, symbols, cash, seed=None):
        self.rng = random.Random(seed)
        self.drift = {s: 0.0 for s in symbols}
        super().__init__({s: [self.rng.uniform(80, 400)] for s in symbols}, cash)
        for _ in range(self.day):
            self._grow()

    def _grow(self):
        for s, closes in self.series.items():
            if self.rng.random() < 0.03:
                self.drift[s] = self.rng.gauss(0, 0.003)
            closes.append(max(1.0, closes[-1] * (1 + self.rng.gauss(self.drift[s], 0.013))))

    def advance(self):
        self._grow()
        return super().advance()


class AlpacaBroker:
    lots = 10000

    def __init__(self, key, secret, live=False, transport=None):
        headers = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}
        host = "api" if live else "paper-api"
        self.trading = httpx.Client(base_url=f"https://{host}.alpaca.markets",
                                    headers=headers, timeout=15, transport=transport)
        self.data = httpx.Client(base_url="https://data.alpaca.markets",
                                 headers=headers, timeout=15, transport=transport)

    @staticmethod
    def _json(response):
        response.raise_for_status()
        return response.json()

    def market_open(self):
        return self._json(self.trading.get("/v2/clock"))["is_open"]

    def cash(self):
        account = self._json(self.trading.get("/v2/account"))
        if account.get("trading_blocked") or account.get("account_blocked"):
            raise RuntimeError("Alpaca has blocked trading on this account")
        return float(account["cash"])

    def holdings(self):
        return {p["symbol"]: float(p["qty"]) for p in self._json(self.trading.get("/v2/positions"))}

    def _skip_bad(self, fetch, symbols):
        """Alpaca refuses a whole request over one unknown symbol, such as a delisted
        stock. Narrow it down by halves and return the rest."""
        try:
            return fetch(symbols)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 400 or len(symbols) == 1:
                raise
        half, out, error = len(symbols) // 2, {}, None
        for part in (symbols[:half], symbols[half:]):
            try:
                out.update(self._skip_bad(fetch, part))
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 400:
                    raise
                error = e
        if not out:
            raise error or RuntimeError("Alpaca returned no data")
        return out

    def prices(self, symbols):
        return self._skip_bad(self._prices, list(symbols))

    def _prices(self, symbols):
        body = self._json(self.data.get("/v2/stocks/trades/latest",
                                        params={"symbols": ",".join(symbols), "feed": "iex"}))
        return {s: float(t["p"]) for s, t in (body.get("trades") or {}).items() if t}

    def history(self, symbols, days):
        """{symbol: {date: close}} for completed days only."""
        found = self._skip_bad(lambda part: self._history(part, days), list(symbols))
        return {s: found.get(s, {}) for s in symbols}

    def _history(self, symbols, days):
        today = datetime.now(ZoneInfo("America/New_York")).date()
        out = {s: {} for s in symbols}
        params = {"symbols": ",".join(symbols), "timeframe": "1Day", "adjustment": "split",
                  "feed": "iex", "limit": 10000, "start": str(today - timedelta(days=days))}
        while True:
            body = self._json(self.data.get("/v2/stocks/bars", params=params))
            for s, bars in (body.get("bars") or {}).items():
                for bar in bars:
                    if bar["t"][:10] < str(today):
                        out[s][bar["t"][:10]] = float(bar["c"])
            if not body.get("next_page_token"):
                return out
            params["page_token"] = body["next_page_token"]

    def closes(self, symbols):
        return {s: [c for _, c in sorted(bars.items())]
                for s, bars in self.history(symbols, 120).items()}

    def submit(self, order_id, symbol, side, qty):
        response = self.trading.post("/v2/orders", json={
            "symbol": symbol, "qty": f"{qty:.6f}", "side": side, "type": "market",
            "time_in_force": "day", "client_order_id": order_id})
        if response.status_code in (400, 403, 404, 422):
            raise OrderRejected(response.text[:200])
        response.raise_for_status()

    def order(self, order_id):
        response = self.trading.get("/v2/orders:by_client_order_id",
                                    params={"client_order_id": order_id})
        if response.status_code == 404:
            return None
        o = self._json(response)
        return o["status"], float(o["filled_qty"] or 0), float(o["filled_avg_price"] or 0)
