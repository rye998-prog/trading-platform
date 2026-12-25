"""Paper trading through moomoo's OpenD program, which runs on this computer.
Every trading call here is fixed to the simulated account, so it can't use real money."""
import socket
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .broker import OrderUnsure

PAPER = "SIMULATE"
STATUS = {"FILLED_ALL": "filled", "CANCELLED_PART": "canceled", "CANCELLED_ALL": "canceled",
          "SUBMIT_FAILED": "rejected", "FAILED": "rejected", "DISABLED": "rejected",
          "DELETED": "rejected", "FILL_CANCELLED": "rejected"}


def ok(result):
    """moomoo returns (0, data) or (error code, message), sometimes with extras after."""
    if result[0] != 0:
        raise RuntimeError(f"moomoo: {result[1]}")
    return result[1]


def rows(result):
    return ok(result).to_dict("records")


def connect(port):
    try:
        import moomoo
    except ImportError as e:
        raise RuntimeError("moomoo needs one more install: pip install -r requirements-moomoo.txt") from e
    # moomoo's own connect call waits forever when OpenD is missing, so check first.
    try:
        socket.create_connection(("127.0.0.1", port), timeout=3).close()
    except OSError as e:
        raise RuntimeError(f"Can't reach OpenD on port {port}. Open it and log in, then try again") from e
    moomoo.SysConfig.set_all_thread_daemon(True)  # or Ctrl+C would not end the program
    quote = moomoo.OpenQuoteContext(host="127.0.0.1", port=port)
    trade = moomoo.OpenSecTradeContext(filter_trdmarket="US", host="127.0.0.1", port=port)
    for context in (quote, trade):
        context.set_sync_query_connect_timeout(10)
    return MoomooBroker(quote, trade)


class MoomooBroker:
    lots = 1  # whole shares only

    def __init__(self, quote, trade):
        self.quote, self.trade = quote, trade
        accounts = {a["sim_acc_type"]: int(a["acc_id"]) for a in reversed(rows(trade.get_acc_list()))
                    if a["trd_env"] == PAPER and "US" in a["trdmarket_auth"] and a["acc_status"] != "DISABLED"}
        acc_id = accounts.get("STOCK") or accounts.get("STOCK_AND_OPTION")
        if not acc_id:
            raise RuntimeError("No moomoo paper account for US stocks. Open paper trading once in the moomoo app")
        self.account = {"trd_env": PAPER, "acc_id": acc_id}
        self._last, self._history, self._ids = {}, {}, {}
        self._orders, self._orders_at = {}, 0.0

    def market_open(self):
        state = ok(self.quote.get_global_state())
        for key in ("qot_logined", "trd_logined"):
            if str(state[key]) in ("0", "False"):
                raise RuntimeError("OpenD is not logged in to moomoo")
        return state["market_us"] in ("MORNING", "AFTERNOON")

    def cash(self):
        info = rows(self.trade.accinfo_query(**self.account, refresh_cache=True, currency="USD"))[0]
        if info["currency"] not in ("USD", "N/A"):
            raise RuntimeError(f"The moomoo paper account is in {info['currency']}, not USD")
        return float(info["cash"])

    def holdings(self):
        found = rows(self.trade.position_list_query(**self.account, refresh_cache=True))
        return {p["code"][3:]: float(p["qty"]) for p in found
                if p["code"].startswith("US.") and p["position_side"] == "LONG"}

    def prices(self, symbols):
        codes = [f"US.{s}" for s in symbols]
        try:
            found = rows(self.quote.get_market_snapshot(codes))
        except RuntimeError as error:
            # One bad symbol fails the whole request, so ask one at a time.
            ok(self.quote.get_global_state())  # stops here if the connection is the problem
            found = []
            for code in codes:
                try:
                    found += rows(self.quote.get_market_snapshot([code]))
                except RuntimeError as e:
                    error = e
            if not found:
                raise error
        out = {q["code"][3:]: float(q["last_price"]) for q in found
               if not q["suspension"] and float(q["last_price"]) > 0}
        self._last.update(out)
        return out

    def history(self, symbols, days):
        """{symbol: {date: close}} for completed days only. Empty where moomoo refuses."""
        today = datetime.now(ZoneInfo("America/New_York")).date()
        out, error = {}, None
        for s in symbols:
            try:
                bars = rows(self.quote.request_history_kline(
                    f"US.{s}", start=str(today - timedelta(days=days)), end=str(today), max_count=None))
            except RuntimeError as e:
                print(f"No price history for {s}: {e}", flush=True)
                out[s], error = {}, e
                continue
            out[s] = {b["time_key"][:10]: float(b["close"]) for b in bars if b["time_key"][:10] < str(today)}
        if error and not any(out.values()):
            raise error
        return out

    def closes(self, symbols):
        # Completed days don't change, so ask once a day. moomoo limits these requests.
        today = datetime.now(ZoneInfo("America/New_York")).date()
        self._history = {k: v for k, v in self._history.items() if k[0] == today}
        needed = [s for s in symbols if (today, s) not in self._history]
        if needed:
            try:
                fresh = self.history(needed, 120)
            except RuntimeError:
                if len(needed) == len(symbols):
                    raise
                fresh = {}
            for s, bars in fresh.items():
                if bars:
                    self._history[today, s] = [c for _, c in sorted(bars.items())]
        return {s: self._history.get((today, s), []) for s in symbols}

    def submit(self, order_id, symbol, side, qty):
        self._orders_at = 0.0
        # The price is ignored for market orders but has to be sent.
        result = self.trade.place_order(
            price=round(self._last.get(symbol, 0), 2), qty=qty, code=f"US.{symbol}", trd_side=side.upper(),
            order_type="MARKET", time_in_force="DAY", remark=order_id, **self.account)
        if result[0] != 0:
            # The same error code covers a refusal and a timeout, so it may have gone through.
            raise OrderUnsure(str(result[1])[:200])
        self._ids[order_id] = str(rows(result)[0]["order_id"])

    def order(self, order_id):
        if time.monotonic() - self._orders_at > 3 or not self._orders_at:  # one request serves them all
            self._orders = rows(self.trade.order_list_query(**self.account, refresh_cache=True))
            self._orders_at = time.monotonic()
        found = self._match(order_id, self._orders)
        if not found:  # that list covers recent orders only
            found = self._match(order_id, rows(self.trade.history_order_list_query(**self.account)))
        if not found:
            # moomoo accepted it, so it exists even if the lists are behind.
            return ("submitted", 0, 0) if order_id in self._ids else None
        status = found["order_status"]
        if status == "FILL_CANCELLED":
            return "rejected", 0, 0
        return STATUS.get(status, status.lower()), float(found["dealt_qty"]), float(found["dealt_avg_price"])

    def _match(self, order_id, orders):
        for o in orders:
            if o["remark"] == order_id or str(o["order_id"]) == self._ids.get(order_id):
                return o
