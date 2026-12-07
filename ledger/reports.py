from collections import defaultdict, deque
from contextlib import contextmanager
import csv
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import os
from tempfile import TemporaryDirectory
from pathlib import Path

from .inputs import Anomaly


LEDGER_COLUMNS = (
    "trade_id", "broker", "executed_at_utc", "ticker", "side", "quantity", "price", "currency",
    "fee", "price_usd", "fee_usd", "fx_rate", "fx_date", "source_file", "source_row",
)
PNL_COLUMNS = (
    "ticker", "buys", "sells", "quantity_bought", "quantity_sold", "realized_pnl_usd", "fees_usd", "open_quantity",
)
ANOMALY_COLUMNS = ("source_file", "source_row", "reason", "raw")
ONE_SECOND = timedelta(seconds=1)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def deduplicate(rows):
    trades = []
    anomalies = []
    kept_times = defaultdict(dict)
    for row in rows:
        if isinstance(row, Anomaly):
            anomalies.append(row)
            continue

        key = (row.source.broker, row.ticker, row.side, row.quantity, row.price)
        second = (row.executed_at - EPOCH) // ONE_SECOND
        instant = second + row.subsecond
        times = kept_times[key]
        # Two kept timestamps for the same key cannot share a UTC second.
        if any(bucket in times and abs(instant - times[bucket]) <= 1
               for bucket in (second - 1, second, second + 1)):
            anomalies.append(Anomaly(row.source, "duplicate"))
        else:
            times[second] = instant
            trades.append(row)
    return trades, anomalies


def fixed(value, places):
    """Render exact rational values with round-half-even at the output precision."""
    scale = 10 ** places
    scaled = round(value * scale)
    if not places:
        return str(scaled)
    whole, remainder = divmod(abs(scaled), scale)
    sign = "-" if scaled < 0 else ""
    return f"{sign}{whole}.{remainder:0{places}d}"


def quantity_text(value, places):
    text = fixed(value, places)
    return text.rstrip("0").rstrip(".") if places else text


@dataclass
class Position:
    buys: int = 0
    sells: int = 0
    bought: Fraction = Fraction(0)
    sold: Fraction = Fraction(0)
    open_quantity: Fraction = Fraction(0)
    profit: Fraction = Fraction(0)
    fees: Fraction = Fraction(0)
    quantity_places: int = 0
    lots: deque = field(default_factory=deque)

    def apply(self, trade, price_usd, fee_usd):
        self.quantity_places = max(self.quantity_places, -trade.quantity.as_tuple().exponent)
        quantity = Fraction(trade.quantity)
        self.fees += fee_usd
        if trade.side == "BUY":
            self.buys += 1
            self.bought += quantity
            self.open_quantity += quantity
            self.lots.append((quantity, price_usd))
            return None

        self.sells += 1
        self.sold += quantity
        while quantity and self.lots:
            lot_quantity, lot_price = self.lots.popleft()
            matched = min(quantity, lot_quantity)
            self.profit += matched * (price_usd - lot_price)
            self.open_quantity -= matched
            quantity -= matched
            if lot_quantity > matched:
                self.lots.appendleft((lot_quantity - matched, lot_price))
        if quantity:
            return Anomaly(trade.source, "sell_exceeds_holdings")

    def row(self, ticker):
        places = self.quantity_places
        return (ticker, self.buys, self.sells, quantity_text(self.bought, places), quantity_text(self.sold, places),
                fixed(self.profit - self.fees, 2), fixed(self.fees, 2), quantity_text(self.open_quantity, places))


def ledger_timestamp(trade):
    return trade.executed_at.isoformat(timespec="seconds").removesuffix("+00:00") + "Z"


def ledger_rows(trades, rates, positions, anomalies):
    for trade in sorted(trades, key=lambda trade: (ledger_timestamp(trade), trade.trade_id)):
        source = trade.source
        day = trade.executed_at.date()
        if trade.currency == "USD":
            fx_date, rate = day, Fraction(1)
        else:
            fx_date, rate = rates[day, trade.currency]
        price_usd = Fraction(trade.price) * rate
        fee_usd = Fraction(trade.fee) * rate
        anomaly = positions[trade.ticker].apply(trade, price_usd, fee_usd)
        if anomaly is not None:
            anomalies.append(anomaly)
        yield (trade.trade_id, source.broker, ledger_timestamp(trade), trade.ticker, trade.side,
               format(trade.quantity, "f"), format(trade.price, "f"), trade.currency, format(trade.fee, "f"),
               fixed(price_usd, 4), fixed(fee_usd, 4), fixed(rate, 6), fx_date, source.file, source.row)


def write_csv(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(columns)
        writer.writerows(rows)


@contextmanager
def publication_lock(destination):
    if os.name == "nt":
        from hashlib import sha256
        import msvcrt
        from tempfile import gettempdir

        # Windows cannot lock the directory itself. Use a stable lock outside it.
        identity = sha256(os.fsencode(os.path.normcase(destination.resolve()))).hexdigest()
        lock_path = Path(gettempdir()) / f"ledger-{identity}.lock"
        with lock_path.open("a+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        descriptor = os.open(destination, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)


def write_reports(destination, trades, rates, anomalies):
    positions = defaultdict(Position)
    files = ("ledger.csv", "pnl.csv", "anomalies.csv")
    destination.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix=".ledger-", dir=destination) as directory:
        staging = Path(directory)
        write_csv(staging / files[0], LEDGER_COLUMNS, ledger_rows(trades, rates, positions, anomalies))
        write_csv(staging / files[1], PNL_COLUMNS, (positions[ticker].row(ticker) for ticker in sorted(positions)))
        anomalies.sort(key=lambda anomaly: (anomaly.source.file, anomaly.source.row))
        write_csv(staging / files[2], ANOMALY_COLUMNS,
                  ((a.source.file, a.source.row, a.reason, a.source.raw) for a in anomalies))
        with publication_lock(destination):
            for name in files:
                if (destination / name).is_dir():
                    raise IsADirectoryError(f"output file is a directory: {destination / name}")
            for name in files:
                (staging / name).replace(destination / name)
