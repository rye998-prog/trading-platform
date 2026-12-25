"""python -m trader            run the bot and dashboard
python -m trader backtest   replay about 5 years of real prices (needs Alpaca keys)"""
import sys

from dotenv import load_dotenv

from .broker import AlpacaBroker, ReplayBroker, SimBroker
from .config import load
from .engine import Engine
from .store import Store


def backtest(cfg, series):
    broker = ReplayBroker(series, cfg.budget)
    engine = Engine(cfg, broker, Store())
    first = broker.prices(cfg.symbols)
    worst = peak = 0.0
    while True:
        engine.tick()
        profit = engine.snapshot["profit"]
        peak = max(peak, profit)
        worst = max(worst, peak - profit)
        if not broker.advance():
            break
    last = broker.prices(cfg.symbols)
    hold = cfg.budget * (sum(last[s] / first[s] for s in cfg.symbols) / len(cfg.symbols) - 1)
    trades = engine.store.run("SELECT COUNT(*) AS n FROM orders WHERE filled>0")[0]["n"]
    return {"days": broker.day - 60, "profit": profit, "buy_and_hold": hold,
            "worst_drop": worst, "trades": trades, "state": engine.state}


def main():
    load_dotenv()
    try:
        cfg = load()
        if sys.argv[1:] == ["backtest"]:
            if not (cfg.key and cfg.secret):
                raise ValueError("Backtesting needs ALPACA_KEY and ALPACA_SECRET in .env")
            bars = AlpacaBroker(cfg.key, cfg.secret).history(cfg.symbols, 5 * 365)
            days = sorted(set.intersection(*(set(b) for b in bars.values())))
            if len(days) < 100:
                raise ValueError("Not enough shared price history for these SYMBOLS")
            r = backtest(cfg, {s: [b[d] for d in days] for s, b in bars.items()})
            print(f"{r['days']} trading days on a ${cfg.budget:,.0f} budget, {r['trades']} trades")
            print(f"Bot profit:             ${r['profit']:,.2f}")
            print(f"Just buying and holding: ${r['buy_and_hold']:,.2f}")
            print(f"Worst drop on the way:  ${r['worst_drop']:,.2f}")
            if r["state"] != "running":
                print("The loss limit stopped the bot before the end.")
            return
        if sys.argv[1:]:
            raise ValueError(__doc__)
        from .web import create_app, reserve_port
        sock = reserve_port(cfg.port)
        if cfg.mode == "sim":
            broker, store, seconds = SimBroker(cfg.symbols, cfg.budget), Store(), 1
            before_tick = broker.advance
        else:
            broker = AlpacaBroker(cfg.key, cfg.secret, live=cfg.mode == "live")
            store, seconds, before_tick = Store(f"data/{cfg.mode}.db"), 60, lambda: None
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))

    import uvicorn
    print(f"Mode: {cfg.mode.upper()}. Dashboard: http://127.0.0.1:{cfg.port}", flush=True)
    app = create_app(Engine(cfg, broker, store), seconds, before_tick)
    try:
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])
    except KeyboardInterrupt:  # Ctrl+C, after a clean shutdown
        pass


main()
