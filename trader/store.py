"""SQLite record of every order the bot placed. Profit and positions come only
from these orders, so deposits and your own trades are never counted."""
import sqlite3
import threading
from pathlib import Path


class Store:
    def __init__(self, path=":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=1)
        self.db.row_factory = sqlite3.Row
        # Held for the life of the process, so two bots can't trade one account record.
        self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
        try:
            self.db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as e:
            raise RuntimeError("The bot is already running in this mode") from e
        self.db.execute("""CREATE TABLE IF NOT EXISTS orders(
            n INTEGER PRIMARY KEY, id TEXT UNIQUE, symbol TEXT, side TEXT, qty REAL, reason TEXT,
            created REAL, status TEXT, filled REAL DEFAULT 0, price REAL DEFAULT 0, note TEXT DEFAULT '')""")
        self.db.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
        self.db.execute("COMMIT")

    def run(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def get(self, key, default=""):
        rows = self.run("SELECT v FROM kv WHERE k=?", key)
        return rows[0]["v"] if rows else default

    def set(self, key, value):
        self.run("INSERT OR REPLACE INTO kv VALUES(?,?)", key, str(value))

    def book(self):
        """Return (positions {symbol: (qty, avg_cost)}, realized profit)."""
        positions, realized = {}, 0.0
        for o in self.run("SELECT * FROM orders WHERE filled>0 ORDER BY n"):
            qty, cost = positions.get(o["symbol"], (0.0, 0.0))
            if o["side"] == "buy":
                total = qty + o["filled"]
                positions[o["symbol"]] = (total, (qty * cost + o["filled"] * o["price"]) / total)
            else:
                realized += o["filled"] * (o["price"] - cost)
                positions[o["symbol"]] = (qty - o["filled"], cost)
        return {s: p for s, p in positions.items() if p[0] > 1e-6}, realized
