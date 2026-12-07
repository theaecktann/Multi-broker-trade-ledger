# Multi-broker-trade-ledger

Merges three broker exports into a USD ledger, calculates realized FIFO P&L by ticker, and records data anomalies.
Place the exports in `data/` and run from the project root. The CLI uses only the Python standard library.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m ledger --input data/ --out output/
```
