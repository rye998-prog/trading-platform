import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from trader.broker import AlpacaBroker, ReplayBroker, SimBroker
from trader.config import Config, load
from trader.engine import Engine
from trader.store import Store
from trader.strategy import signal
from trader.web import create_app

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
