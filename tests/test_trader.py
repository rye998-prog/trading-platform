import json
import socket
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from trader.broker import AlpacaBroker, ReplayBroker, SimBroker
from trader.config import Config, load
from trader.engine import LOST_ORDER_SECONDS, Engine
from trader.store import Store
from trader.strategy import signal
from trader.web import create_app, reserve_port

# Rises overall with small dips, so RSI stays below its ceiling.
UP = [100 + i * 0.3 + (1.5 if i % 2 else 0) for i in range(100)]
CFG = Config(symbols=("A",))


def make(series, cfg=CFG, cash=1000):
    broker = ReplayBroker(series, cash)
    return Engine(cfg, broker, Store()), broker


def orders(engine):
    return [(o["side"], o["reason"], o["status"]) for o in engine.store.run("SELECT * FROM orders ORDER BY n")]


def test_signal():
    assert signal(UP) == "buy"
    assert signal(UP[::-1]) == "sell"
    assert signal(UP[:49]) == "hold"
    assert signal([float(i) for i in range(1, 100)]) == "hold"  # straight up: overbought


def test_buys_once_within_position_limit():
    e, b = make({"A": UP})
    e.tick(); e.tick()
    assert orders(e) == [("buy", "uptrend", "done")]
    qty, cost = e.store.book()[0]["A"]
    assert 195 < qty * cost < 201


def test_stop_loss_sells_and_does_not_rebuy():
    e, b = make({"A": UP[:61] + [UP[60] * 0.9] * 5})
    e.tick(); b.advance(); e.tick(); e.tick(); e.tick()
    assert [o[1] for o in orders(e)] == ["uptrend", "stop loss"]
    assert e.snapshot["profit"] == pytest.approx(-20, abs=1)
    assert e.snapshot["profit"] == pytest.approx(b.cash() - 1000)


def test_loss_limit_sells_all_pauses_and_can_resume():
    cfg = Config(symbols=("A",), position_pct=100, stop_loss_pct=50)
    e, b = make({"A": UP[:61] + [UP[60] * 0.85] * 5}, cfg)
    e.tick(); b.advance(); e.tick(); e.tick()
    assert orders(e)[-1][1] == "sell everything"
    assert e.state == "paused" and "Loss limit" in e.status()["why"]
    e.resume(); e.tick()
    assert e.state == "running"


def test_paused_never_buys():
    e, _ = make({"A": UP})
    e.pause(); e.tick()
    assert orders(e) == []


def test_only_touches_shares_it_bought():
    e, b = make({"A": UP})
    b._holdings["A"] = 50
    e.tick(); e.liquidate(); e.tick(); e.tick()
    assert b.holdings()["A"] == pytest.approx(50)
    assert e.state == "paused"


def test_timeout_after_submit_does_not_duplicate():
    e, b = make({"A": UP})
    real = b.submit
    def flaky(*a):
        real(*a)
        raise httpx.ReadTimeout("lost reply")
    b.submit = flaky
    with pytest.raises(httpx.ReadTimeout):
        e.tick()
    b.submit = real
    e.tick(); e.tick()
    assert orders(e) == [("buy", "uptrend", "done")]


DROP = UP[:61] + [UP[60] * 0.9] * 5


def age_orders(engine, seconds):
    engine.store.run("UPDATE orders SET created=created-?", seconds)


def test_sell_that_never_arrived_is_retried_promptly():
    e, b = make({"A": DROP})
    e.tick(); b.advance()
    real = b.submit
    def down(*a):
        raise httpx.ConnectError("offline")
    b.submit = down
    with pytest.raises(httpx.ConnectError):
        e.tick()
    b.submit = real
    e.tick()
    assert len(orders(e)) == 2  # might still arrive, so not resent yet
    age_orders(e, LOST_ORDER_SECONDS + 1)
    e.tick()
    assert [o[2] for o in orders(e)] == ["done", "lost", "done"]
    assert e.store.book()[0] == {}


def test_no_rebuy_when_stop_loss_reply_is_lost():
    e, b = make({"A": DROP})
    e.tick(); b.advance()
    real = b.submit
    def flaky(*a):
        real(*a)
        raise httpx.ReadTimeout("lost reply")
    b.submit = flaky
    with pytest.raises(httpx.ReadTimeout):
        e.tick()
    b.submit = real
    e.tick(); e.tick()
    assert [o[1] for o in orders(e)] == ["uptrend", "stop loss"]


def test_order_rejected_later_is_not_resent_at_once():
    e, b = make({"A": DROP})
    real = b.submit
    def reject(order_id, *a):
        b._orders[order_id] = ("rejected", 0, 0)
    b.submit = reject
    e.tick(); e.tick(); e.tick()
    assert orders(e) == [("buy", "uptrend", "failed")]
    age_orders(e, 3601)
    b.submit = real
    e.tick(); b.advance()
    b.submit = reject
    e.tick(); e.tick()
    assert len(orders(e)) == 3
    age_orders(e, 301)  # exits retry sooner than buys
    b.submit = real
    e.tick()
    assert orders(e)[-1] == ("sell", "stop loss", "done")


def test_partly_filled_then_canceled_order_still_counts():
    e, b = make({"A": UP})
    def partial(order_id, symbol, side, qty):
        b._orders[order_id] = ("canceled", 1, 100)
    b.submit = partial
    e.tick()
    assert e.store.book()[0]["A"] == (1, 100)


def test_pause_and_resume_keeps_the_loss_limit():
    cfg = Config(symbols=("A",), position_pct=100, stop_loss_pct=50)
    p = UP[60]
    e, b = make({"A": UP[:61] + [p * 0.92, p * 0.88, p * 0.88]}, cfg)
    e.tick(); b.advance(); e.tick()
    e.pause(); e.resume()
    assert e.state == "running"
    b.advance(); e.tick()
    assert orders(e)[-1][1] == "sell everything"


def test_sell_everything_finishes_when_shares_are_missing():
    e, b = make({"A": UP, "B": UP}, Config(symbols=("A", "B")))
    e.tick()
    b._holdings["A"] = 0.5
    e.liquidate(); e.tick(); e.tick()
    assert e.state == "liquidating"  # the broker's list may just be behind
    age_orders(e, LOST_ORDER_SECONDS + 1)
    e.tick()
    assert e.state == "paused"
    assert b.holdings() == {"A": 0.5, "B": pytest.approx(0)}
    assert "A:" in e.snapshot["warnings"][0]


def hide_price(broker, symbol):
    real = broker.prices
    broker.prices = lambda symbols: {s: p for s, p in real(symbols).items() if s != symbol}


def test_missing_price_does_not_stop_other_stop_losses():
    e, b = make({"A": UP, "B": DROP}, Config(symbols=("A", "B")))
    e.tick(); before = e.snapshot["positions"][0]
    b.advance(); hide_price(b, "A"); e.tick()
    assert orders(e)[-1] == ("sell", "stop loss", "done")
    assert set(e.store.book()[0]) == {"A"}
    assert e.snapshot["positions"] == [before]  # valued at the last known price
    assert e.snapshot["warnings"][0].startswith("A: no current price")


def test_sell_everything_works_without_a_price():
    e, b = make({"A": UP})
    e.tick(); hide_price(b, "A")
    e.liquidate(); e.tick(); e.tick()
    assert e.store.book()[0] == {} and e.state == "paused"


def test_alpaca_skips_symbols_it_refuses():
    def handler(r):
        asked = r.url.params["symbols"].split(",")
        if "BAD" in asked:
            return httpx.Response(400, json={"message": "invalid symbol: BAD"})
        if r.url.path.endswith("/bars"):
            return httpx.Response(200, json={"bars": {s: [{"t": "2020-01-02T05:00:00Z", "c": 5}] for s in asked}})
        return httpx.Response(200, json={"trades": {s: {"p": 5} for s in asked}})
    b = AlpacaBroker("k", "s", transport=httpx.MockTransport(handler))
    assert b.prices(["A", "BAD", "C", "D"]) == {"A": 5, "C": 5, "D": 5}
    assert b.closes(["A", "BAD", "C"]) == {"A": [5], "BAD": [], "C": [5]}
    with pytest.raises(httpx.HTTPStatusError):
        b.prices(["BAD"])


def test_alpaca_outage_is_still_an_error():
    calls = []
    def handler(r):
        calls.append(r)
        return httpx.Response(500)
    b = AlpacaBroker("k", "s", transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError):
        b.prices(["A", "B", "C"])
    assert len(calls) == 1


def test_busy_port_is_refused():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); s.listen()
        with pytest.raises(RuntimeError, match="Can't use port"):
            reserve_port(s.getsockname()[1])


def test_budget_and_accounting_hold_over_many_random_runs():
    for seed in range(15):
        cfg = Config()
        b = SimBroker(cfg.symbols, 1000, seed)
        e = Engine(cfg, b, Store())
        for _ in range(250):
            b.advance(); e.tick()
            pos, _ = e.store.book()
            assert sum(q * c for q, c in pos.values()) <= cfg.budget
            worth = b.cash() + sum(q * b.prices([s])[s] for s, q in b.holdings().items())
            assert e.snapshot["profit"] == pytest.approx(worth - 1000, abs=1e-6)


def test_config_guards():
    keys = {"ALPACA_KEY": "k", "ALPACA_SECRET": "s"}
    assert load({}).mode == "sim"
    with pytest.raises(ValueError):
        load({"MODE": "paper"})
    with pytest.raises(ValueError, match="REAL"):
        load({"MODE": "live", **keys})
    assert load({"MODE": "live", "LIVE_CONFIRM": "I_CAN_LOSE_THIS_MONEY", **keys}).mode == "live"


def test_second_bot_is_refused(tmp_path):
    first = Store(str(tmp_path / "x.db"))
    with pytest.raises(RuntimeError, match="already running"):
        Store(str(tmp_path / "x.db"))
    first.db.close()
    Store(str(tmp_path / "x.db"))


def test_alpaca_full_cycle_against_fake_server():
    sent, hosts = {}, set()

    def handler(r):
        hosts.add(r.url.host)
        p = r.url.path
        if p == "/v2/clock": return httpx.Response(200, json={"is_open": True})
        if p == "/v2/account": return httpx.Response(200, json={"cash": "5000"})
        if p == "/v2/positions": return httpx.Response(200, json=[])
        if p.endswith("trades/latest"): return httpx.Response(200, json={"trades": {"A": {"p": 120}}})
        if p.endswith("/bars"):
            start = time.time() - 100 * 86400
            bars = [{"t": time.strftime("%Y-%m-%dT05:00:00Z", time.gmtime(start + i * 86400)), "c": c}
                    for i, c in enumerate(UP[:98])]
            return httpx.Response(200, json={"bars": {"A": bars}, "next_page_token": None})
        if r.method == "POST":
            o = json.loads(r.content); sent[o["client_order_id"]] = o
            return httpx.Response(200, json={})
        o = sent.get(r.url.params["client_order_id"])
        if not o: return httpx.Response(404)
        return httpx.Response(200, json={"status": "filled", "filled_qty": o["qty"], "filled_avg_price": "120"})

    e = Engine(CFG, AlpacaBroker("k", "s", transport=httpx.MockTransport(handler)), Store())
    e.tick()
    assert orders(e) == [("buy", "uptrend", "done")]
    assert e.store.book()[0]["A"][0] == pytest.approx(1.6666)
    assert hosts == {"paper-api.alpaca.markets", "data.alpaca.markets"}


def test_web_controls_are_protected():
    e, _ = make({"A": UP})
    with TestClient(create_app(e, 60), base_url="http://localhost") as c:
        assert c.post("/api/pause").status_code == 403
        assert c.post("/api/pause", headers={"X-Dashboard": "1"}).json()["state"] == "paused"
        assert c.get("/api/status", headers={"Host": "evil.example"}).status_code == 400
