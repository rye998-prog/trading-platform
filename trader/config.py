import os
from dataclasses import dataclass

CONFIRM = "I_CAN_LOSE_THIS_MONEY"


@dataclass(frozen=True)
class Config:
    mode: str = "sim"
    broker: str = "alpaca"
    key: str = ""
    secret: str = ""
    symbols: tuple = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN")
    budget: float = 1000.0
    position_pct: float = 20.0
    stop_loss_pct: float = 5.0
    max_loss_pct: float = 10.0
    port: int = 8000
    opend_port: int = 11111

    def __post_init__(self):
        if self.mode not in ("sim", "paper", "live"):
            raise ValueError("MODE must be sim, paper or live")
        if self.broker not in ("alpaca", "moomoo"):
            raise ValueError("BROKER must be alpaca or moomoo")
        if self.broker == "moomoo" and self.mode == "live":
            raise ValueError("moomoo works for paper trading only. Set MODE=paper")
        if not self.symbols:
            raise ValueError("SYMBOLS is empty")
        if not 0 < self.budget < float("inf"):
            raise ValueError("BUDGET must be a positive number")
        for name in ("position_pct", "stop_loss_pct", "max_loss_pct"):
            if not 0 < getattr(self, name) <= 100:
                raise ValueError(f"{name.upper()} must be above 0 and at most 100")


def load(env=os.environ) -> Config:
    def get(name, default):
        return (env.get(name) or default).strip()

    symbols = [s.strip().upper() for s in get("SYMBOLS", ",".join(Config.symbols)).split(",")]
    cfg = Config(
        mode=get("MODE", "sim").lower(),
        broker=get("BROKER", "alpaca").lower(),
        key=get("ALPACA_KEY", ""),
        secret=get("ALPACA_SECRET", ""),
        symbols=tuple(dict.fromkeys(s for s in symbols if s)),
        budget=float(get("BUDGET", "1000")),
        position_pct=float(get("POSITION_PCT", "20")),
        stop_loss_pct=float(get("STOP_LOSS_PCT", "5")),
        max_loss_pct=float(get("MAX_LOSS_PCT", "10")),
        port=int(get("PORT", "8000")),
        opend_port=int(get("OPEND_PORT", "11111")),
    )
    if cfg.mode != "sim" and cfg.broker == "alpaca" and not (cfg.key and cfg.secret):
        raise ValueError(f"MODE={cfg.mode} needs ALPACA_KEY and ALPACA_SECRET in .env")
    if cfg.mode == "live" and get("LIVE_CONFIRM", "") != CONFIRM:
        raise ValueError(f"Live mode trades REAL money. To allow it, set LIVE_CONFIRM={CONFIRM}")
    return cfg
