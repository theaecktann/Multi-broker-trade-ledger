import codecs
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
from pathlib import Path
import re


CURRENCIES = frozenset({"USD", "EUR", "PLN", "CHF", "GBP"})
SIDES = {"B": "BUY", "BUY": "BUY", "S": "SELL", "SELL": "SELL"}
WHITESPACE = re.compile(r"[ \r\n\t]*")
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
ISO_LONG_FRACTION = re.compile(r"[.,]([0-9]{7,})(?=Z$|[+-][0-9]{2}(?::?[0-9]{2}){0,2}$)")
US_NUMBER = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,3}(?: [0-9]{3})+)?(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
EU_NUMBER = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:\.[0-9]{3})+|[0-9]{1,3}(?: [0-9]{3})+)?(?:,[0-9]+)?(?:[eE][+-]?[0-9]+)?")


@dataclass(frozen=True)
class Source:
    broker: str
    file: str
    row: int
    raw: str


@dataclass(frozen=True)
class Trade:
    source: Source
    executed_at: datetime
    subsecond: Fraction
    ticker: str
    side: str
    quantity: Decimal
    price: Decimal
    currency: str
    fee: Decimal

    @property
    def trade_id(self):
        return f"{self.source.broker}-{self.source.row}"


@dataclass(frozen=True)
class Anomaly:
    source: Source
    reason: str


class InputError(Exception):
    """An export could not be read as a whole."""


class InvalidTrade(Exception):
    """A row could not be normalized."""


def read_export(path: Path):
    data = path.read_bytes()
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue


def clean(value):
    return value.strip() if isinstance(value, str) else ""


def parse_date(value, broker):
    try:
        value = clean(value)
        if broker == "A":
            return datetime.strptime(value, "%m/%d/%Y").replace(tzinfo=timezone.utc)
        if broker == "B":
            return datetime.strptime(value, "%d.%m.%Y").replace(tzinfo=timezone.utc)
        if ISO_DATE.fullmatch(value):
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            raise ValueError("missing UTC offset")
        return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise InvalidTrade("bad_date") from exc


def parse_number(value, european):
    try:
        if isinstance(value, Decimal):
            number = value
        elif type(value) is int:
            number = Decimal(value)
        elif isinstance(value, str):
            value = value.strip().replace("\xa0", " ").replace("\u202f", " ")
            pattern = EU_NUMBER if european else US_NUMBER
            if not pattern.fullmatch(value):
                raise InvalidOperation
            value = value.replace(" ", "")
            if european:
                value = value.replace(".", "").replace(",", ".")
            else:
                value = value.replace(",", "")
            number = Decimal(value)
        else:
            raise InvalidOperation
        if not number.is_finite():
            raise InvalidOperation
        return number
    except InvalidOperation as exc:
        raise InvalidTrade("unparseable_number") from exc


def normalize(source, date, symbol, direction, qty, price, currency, fee):
    executed_at = parse_date(date, source.broker)
    subsecond = Fraction(executed_at.microsecond, 1_000_000)
    if source.broker == "C" and (precise := ISO_LONG_FRACTION.search(clean(date))):
        subsecond = Fraction(Decimal("0." + precise[1]))
    ticker = clean(symbol).partition(".")[0].strip().upper()
    if not ticker:
        raise InvalidTrade("missing_ticker")
    european = source.broker == "B"
    quantity = parse_number(qty, european)
    if quantity <= 0:
        raise InvalidTrade("non_positive_quantity")
    price = parse_number(price, european)
    if price <= 0:
        raise InvalidTrade("non_positive_price")
    currency = clean(currency).upper()
    if currency not in CURRENCIES:
        raise InvalidTrade("unknown_currency")
    side = SIDES.get(clean(direction).upper())
    if side is None:
        raise InvalidTrade("bad_side")
    fee = Decimal(0) if fee is None or (isinstance(fee, str) and not fee.strip()) else parse_number(fee, european)
    return Trade(source, executed_at, subsecond, ticker, side, quantity, price, currency, fee)


def csv_fields(line, delimiter):
    # Allow padding outside quoted fields while retaining strict quoting checks.
    separator = re.escape(delimiter)
    padded_field = rf'(^|{separator})[ \t]*("(?:[^"]|"")*")[ \t]*(?={separator}|$)'
    line = re.sub(padded_field, r"\1\2", line)
    return next(csv.reader([line], delimiter=delimiter, skipinitialspace=True, strict=True))


def csv_rows(path, broker):
    if broker == "A":
        delimiter = ","
        columns = ("date", "symbol", "side", "quantity", "price")
        fee_column = "commission"
    else:
        delimiter = ";"
        columns = ("trade date", "instrument", "direction", "quantity", "price", "currency")
        fee_column = "fee"

    # Split on physical line endings only, so one bad CSV row cannot swallow the next.
    lines = enumerate(re.split(r"\r\n|\n|\r", read_export(path)), start=1)
    header = next((line for _, line in lines if line.strip()), "")
    try:
        header_names = [" ".join(name.lower().split()) for name in csv_fields(header, delimiter)]
    except csv.Error as exc:
        raise InputError(f"{path}: invalid CSV header: {exc}") from exc
    for column in columns:
        if header_names.count(column) != 1:
            raise InputError(f"{path}: expected one {column!r} column")

    for row, raw in lines:
        if not raw.strip():
            continue
        source = Source(broker, path.name, row, raw)
        try:
            fields = csv_fields(raw, delimiter)
            if len(fields) > len(header_names):
                raise InvalidTrade("unparseable_number")
            values = dict(zip(header_names, fields))
            required = [values.get(name) for name in columns]
            if broker == "A":
                required.append("USD")
            yield normalize(source, *required, values.get(fee_column))
        except csv.Error:
            yield Anomaly(source, "unparseable_number")
        except InvalidTrade as exc:
            yield Anomaly(source, str(exc))


def json_children(document, start, decoder):
    """Yield immediate members and their source spans in a validated JSON container."""
    is_object = document[start] == "{"
    closing = "}" if is_object else "]"
    cursor = WHITESPACE.match(document, start + 1).end()
    while document[cursor] != closing:
        key = None
        if is_object:
            key, end = decoder.raw_decode(document, cursor)
            colon = WHITESPACE.match(document, end).end()
            cursor = WHITESPACE.match(document, colon + 1).end()
        value, end = decoder.raw_decode(document, cursor)
        yield key, value, cursor, end
        cursor = WHITESPACE.match(document, end).end()
        if document[cursor] == ",":
            cursor = WHITESPACE.match(document, cursor + 1).end()


def json_fills(path):
    document = read_export(path)
    decoder = json.JSONDecoder(parse_float=Decimal)
    try:
        root = decoder.decode(document)
    except (ValueError, RecursionError) as exc:
        raise InputError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(root, dict) or not isinstance(root.get("orders"), list):
        raise InputError(f"{path}: expected an orders array")

    start = WHITESPACE.match(document).end()
    root_members = {key: position for key, _, position, _ in json_children(document, start, decoder)}
    for order_number, (_, order, order_start, _) in enumerate(
        json_children(document, root_members["orders"], decoder), start=1
    ):
        if not isinstance(order, dict) or not isinstance(order.get("fills"), list):
            raise InputError(f"{path}: expected a fills array in order {order_number}")
        members = {key: position for key, _, position, _ in json_children(document, order_start, decoder)}
        for _, fill, fill_start, fill_end in json_children(document, members["fills"], decoder):
            yield order, fill, document[fill_start:fill_end]


def json_rows(path):
    for row, (order, fill, raw) in enumerate(json_fills(path), start=1):
        source = Source("C", path.name, row, raw)
        if not isinstance(fill, dict):
            yield Anomaly(source, "bad_date")
            continue
        try:
            yield normalize(source, fill.get("executed_at"), order.get("symbol"), order.get("side"),
                            fill.get("quantity"), fill.get("price"), order.get("currency"), fill.get("fee"))
        except InvalidTrade as exc:
            yield Anomaly(source, str(exc))


def input_rows(directory):
    yield from csv_rows(directory / "broker_a.csv", "A")
    yield from csv_rows(directory / "broker_b.csv", "B")
    yield from json_rows(directory / "broker_c.json")
