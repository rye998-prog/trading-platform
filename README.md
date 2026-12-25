# Trading bot

Watches a list of stocks, buys the ones trending up, sells when the trend ends,
and shows total profit in one big number. It starts in simulation, with fake money.

**No strategy guarantees a profit. You can lose money with this bot.**

## Run it

You need Python 3.10 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m trader
```

On Windows, use `.venv\Scripts\` in place of `.venv/bin/`. Then open http://127.0.0.1:8000.

## Try it in a browser

Open `simulator/index.html` for a version with nothing to install. It uses fake money
and random prices, and can't connect to an account. Its trading rules are a copy of the
ones in `trader/`, so change both together.

## Move toward a real account

1. **Simulation** (`MODE=sim`): made-up prices, one day per second. Shows that the
   software works. It says nothing about future profit.
2. **Backtest**: create a free [Alpaca](https://alpaca.markets) account, copy
   `.env.example` to `.env`, add your *paper* keys, then run
   `.venv/bin/python -m trader backtest`. It compares the bot with simply holding the same stocks.
3. **Paper** (`MODE=paper`): real prices, fake money. Leave it running for a few months.
4. **Live** (`MODE=live`): real money. Needs live keys and `LIVE_CONFIRM` in `.env`.

## Use moomoo for paper trading

moomoo has no keys to paste. A free moomoo program called OpenD logs in, and the bot talks to it.

1. Install [OpenD](https://open.moomoo.com/) on this computer, open it and log in with your moomoo account.
   Keep the port at 11111. Don't unlock trading: paper orders don't need it.
2. Run `.venv/bin/pip install -r requirements-moomoo.txt`.
3. Copy `.env.example` to `.env`, then set `MODE=paper`, `BROKER=moomoo` and `BUDGET=20000`.
4. Run `.venv/bin/python -m trader`. Keep OpenD open while the bot runs.

- It is paper only. The bot refuses `MODE=live` with moomoo.
- It buys whole shares only, so the budget share per stock must cover at least one share.
- US prices may need a quote subscription from moomoo, and price history is limited per account.
- `python -m trader backtest` also works with moomoo.

## How it decides

- **Buy** when the 20-day average price is above the 50-day average, unless the stock just spiked.
- **Sell** when the 20-day average falls below the 50-day, or the price drops 5% below cost.
- **Stop** when losses reach 10% of the budget: it sells everything and pauses.
  Resuming after that starts a new count. An ordinary pause and resume does not.

It only sells shares it bought itself. Limits are set in `.env`.

## Know the limits

- It trades only while the program is running, so it needs a computer that stays on and online.
- Stop losses are checked once a minute by the bot, not held at the broker. If the bot is off,
  or a price jumps overnight, a loss can exceed the limit.
- Profit leaves out taxes, dividends and any regulatory fees.
- If a stock it holds has no price, its stop loss can't work. The dashboard warns you, and
  the bot carries on with the others.
- If a stock it holds splits, pause the bot and check that position by hand.
- The dashboard has no password and opens only on the same computer. Don't expose it to the internet.

## Test

```bash
.venv/bin/python -m pytest
```
