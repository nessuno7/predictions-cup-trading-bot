"""Fair value of a Super Market exchange: the one place strategies ask for it.

For now it is the Kalshi price of the equivalent market (see kalshi_quotes.py).
Later it gets replaced by the model of TICKET-006 (Polymarket, EDA, blends)
without touching the callers.

    from fair_value import fair_value
    fv = fair_value("959")        # YES fair value in [0, 1], or None if unknown
    no_fv = 1 - fv                # NO fair value

    # or with an explicit source, e.g. to share one KalshiQuotes cache:
    from fair_value import FairValue
    fv = FairValue(kalshi_quotes)
    fv("959"); fv.many(["959", "1077"])
"""
from kalshi_quotes import KalshiQuotes


def kalshi_price(quote):
    """Kalshi YES price for a quote: mid of bid/ask, else last trade, else None."""
    if quote is None:
        return None
    if quote.yes_mid is not None:
        return quote.yes_mid
    return quote.last


class FairValue:
    def __init__(self, kalshi=None):
        self.kalshi = kalshi or KalshiQuotes()

    def __call__(self, exchange_id):
        """YES fair value of a Super Market exchange, or None if unknown."""
        return kalshi_price(self.kalshi.for_exchange(exchange_id))

    def many(self, exchange_ids):
        """{exchange_id: YES fair value or None}, one Kalshi call per 100 exchanges."""
        quotes = self.kalshi.many(exchange_ids)
        return {str(e): kalshi_price(quotes.get(str(e))) for e in exchange_ids}


_default = None


def fair_value(exchange_id):
    """YES fair value of a Super Market exchange in [0, 1], or None if unknown."""
    global _default
    if _default is None:
        _default = FairValue()
    return _default(exchange_id)
