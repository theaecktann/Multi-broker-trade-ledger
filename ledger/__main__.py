import argparse
from pathlib import Path
import sys

from .fx import FxError, get_rates
from .inputs import InputError, input_rows
from .reports import deduplicate, write_reports


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m ledger",
        description="Merge broker exports, convert to USD, and write FIFO P&L and data anomalies.",
        epilog="Example: python -m ledger --input data/ --out output/",
        allow_abbrev=False,
    )
    parser.add_argument("--input", type=Path, default=Path("data"), metavar="DIR",
                        help="directory containing the three broker exports (default: data/)")
    parser.add_argument("--out", type=Path, default=Path("output"), metavar="DIR",
                        help="directory for ledger.csv, pnl.csv, and anomalies.csv (default: output/)")
    args = parser.parse_args(argv)

    try:
        trades, anomalies = deduplicate(input_rows(args.input))
        rates = get_rates(trades, args.input / "frankfurter-rates.json")
        write_reports(args.out, trades, rates, anomalies)
    except (InputError, FxError, OSError, UnicodeError) as exc:
        print(f"ledger: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("ledger: interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
