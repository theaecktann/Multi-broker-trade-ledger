from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import json
from urllib.parse import urlencode
from urllib.request import urlopen


API = "https://api.frankfurter.dev/v1"
FIRST_ECB_DATE = date(1999, 1, 4)


class FxError(Exception):
    """The required ECB reference rate could not be obtained."""


def read_snapshot(path, start, end, symbols):
    if path is None:
        return None
    try:
        with path.open("rb") as file:
            data = json.load(file, parse_float=Decimal)
        if data["base"] != "EUR" or data["amount"] != 1:
            return None
        if not (date.fromisoformat(data["start_date"]) <= start <= end <= date.fromisoformat(data["end_date"])):
            return None
        available = {symbol for quotes in data["rates"].values() for symbol in quotes}
        if symbols <= available:
            return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # A missing or unreadable local snapshot leaves Frankfurter as the source.
        return None


def rate_series(start, end, currencies, snapshot=None):
    symbols = (currencies - {"EUR"}) | {"USD"}
    data = read_snapshot(snapshot, start, end, symbols)
    if data is None:
        query = urlencode({"base": "EUR", "symbols": ",".join(sorted(symbols))})
        url = f"{API}/{start}..{end}?{query}"
        try:
            with urlopen(url, timeout=15) as response:
                data = json.load(response, parse_float=Decimal)
        except (OSError, ValueError) as exc:
            raise FxError(f"Frankfurter request for {start} through {end} failed: {exc}") from exc

    series = {currency: ([], []) for currency in currencies}
    try:
        if data["base"] != "EUR" or data["amount"] != 1:
            raise ValueError("expected one EUR as the base amount")
        for day, quotes in sorted(data["rates"].items()):
            if "USD" not in quotes:
                continue
            rate_date = date.fromisoformat(day)
            usd_per_eur = Fraction(quotes["USD"])
            if usd_per_eur <= 0:
                raise ValueError("non-positive USD quote")
            for currency, (dates, rates) in series.items():
                units_per_eur = 1 if currency == "EUR" else quotes.get(currency)
                if units_per_eur is not None:
                    units_per_eur = Fraction(units_per_eur)
                    if units_per_eur <= 0:
                        raise ValueError(f"non-positive {currency} quote")
                    dates.append(rate_date)
                    rates.append(usd_per_eur / units_per_eur)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise FxError(f"invalid Frankfurter response: {exc}") from exc
    return series


def prior_rates(series, requirements):
    result = {}
    for day, currency in requirements:
        dates, rates = series[currency]
        index = bisect_right(dates, day) - 1
        if index >= 0:
            result[day, currency] = dates[index], rates[index]
    return result


def get_rates(trades, snapshot=None):
    requirements = {(trade.executed_at.date(), trade.currency) for trade in trades if trade.currency != "USD"}
    if not requirements:
        return {}
    earliest, currency = min(requirements)
    if earliest < FIRST_ECB_DATE:
        raise FxError(f"no ECB rate for {currency} on or before {earliest}")
    today = datetime.now(timezone.utc).date()
    end = min(max(day for day, _ in requirements), today)
    start = max(min(earliest, today) - timedelta(days=7), FIRST_ECB_DATE)
    currencies = {currency for _, currency in requirements}
    historical_snapshot = snapshot if end < today else None
    series = rate_series(start, end, currencies, historical_snapshot)
    rates = prior_rates(series, requirements)

    if len(rates) < len(requirements) and start > FIRST_ECB_DATE:
        # A long gap in a currency's history can predate the normal lookback.
        series = rate_series(FIRST_ECB_DATE, min(end, start), currencies, snapshot)
        rates.update(prior_rates(series, requirements - rates.keys()))
    if len(rates) < len(requirements):
        day, currency = min(requirements - rates.keys())
        raise FxError(f"no ECB rate for {currency} on or before {day}")
    return rates
