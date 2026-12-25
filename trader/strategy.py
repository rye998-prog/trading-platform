"""Trend following on daily closes: buy when the 20-day average is above the
50-day average, sell when it drops below. RSI avoids buying after a spike."""

FAST, SLOW, RSI_DAYS, RSI_MAX = 20, 50, 14, 75


def rsi(closes, days=RSI_DAYS):
    changes = [b - a for a, b in zip(closes[-days - 1:], closes[-days:])]
    gains = sum(c for c in changes if c > 0)
    losses = -sum(c for c in changes if c < 0)
    if gains + losses == 0:
        return 50.0
    return 100 * gains / (gains + losses)


def signal(closes):
    """Return 'buy', 'sell' or 'hold' from completed daily closes, oldest first."""
    if len(closes) < SLOW:
        return "hold"
    fast = sum(closes[-FAST:]) / FAST
    slow = sum(closes[-SLOW:]) / SLOW
    if fast < slow:
        return "sell"
    if fast > slow and closes[-1] > slow and rsi(closes) < RSI_MAX:
        return "buy"
    return "hold"
