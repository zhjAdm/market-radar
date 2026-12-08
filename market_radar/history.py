"""Daily bar cache: incremental refresh from providers and live-bar merging."""

import time

from .providers import Bar, Quote, fetch_bars

FULL_DAYS = 1300  # ~5 years of trading days
INCREMENTAL_DAYS = 30
REFRESH_SECONDS = 4 * 3600


class HistoryService:
    def __init__(self, store, client, bars_fetcher=fetch_bars, refresh_seconds: int = REFRESH_SECONDS):
        self.store = store
        self.client = client
        self.bars_fetcher = bars_fetcher
        self.refresh_seconds = refresh_seconds

    async def get_bars(self, symbol: str, market: str, *, force: bool = False) -> list[Bar]:
        """Return cached daily bars, refreshing from the provider when stale.

        A full ~5-year download happens only when the cache is empty or has a gap;
        otherwise only the last month is re-fetched and upserted.
        """
        cached = self.store.load_bars(symbol, market, limit=FULL_DAYS + 200)
        fetched_at = self.store.bars_fetched_at(symbol, market)
        stale = force or (time.time() - fetched_at) > self.refresh_seconds
        if cached and not stale:
            return cached

        days = INCREMENTAL_DAYS
        if len(cached) < 60 or (time.time() - fetched_at) > 20 * 86400:
            days = FULL_DAYS
        try:
            fresh = await self.bars_fetcher(self.client, symbol, market, days)
        except Exception:
            return cached  # keep serving cache when the provider hiccups
        if fresh:
            self.store.upsert_bars(symbol, market, fresh)
            return self.store.load_bars(symbol, market, limit=FULL_DAYS + 200)
        return cached


def merge_live_bar(bars: list[Bar], quote: Quote | None) -> list[Bar]:
    """Overlay the real-time quote onto the latest daily bar (or append today's bar)."""
    if quote is None or not quote.price or quote.price <= 0:
        return bars
    if not bars:
        return bars
    last = bars[-1]
    price = float(quote.price)
    date = quote.date
    if date is None:
        # Unknown trade date: only overlay if the price actually moved.
        if abs(price - last.close) < 1e-12:
            return bars
        date = last.date
    if date < last.date:
        return bars
    if date == last.date:
        hi = max(last.high, price, float(quote.day_high or 0.0))
        lo_candidates = [x for x in (last.low, price, quote.day_low) if x and x > 0]
        lo = min(lo_candidates) if lo_candidates else min(last.low, price)
        op = float(quote.day_open) if (quote.day_open and quote.day_open > 0) else last.open
        merged = Bar(last.date, op, hi, lo, price, last.volume)
        return bars[:-1] + [merged]
    op = float(quote.day_open) if (quote.day_open and quote.day_open > 0) else price
    hi = max(price, op, float(quote.day_high or 0.0))
    lo_candidates = [x for x in (price, op, quote.day_low) if x and x > 0]
    lo = min(lo_candidates) if lo_candidates else price
    return bars + [Bar(date, op, hi, lo, price, 0.0)]
