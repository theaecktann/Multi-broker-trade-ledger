# Multi-broker-trade-ledger

Merges three broker exports into a USD ledger, calculates realized FIFO P&L by ticker, and records data anomalies.

Place the three broker exports in `data/` and run the command from the project root.
```bash
python -m ledger --input data/ --out output/
```

The command writes `ledger.csv`, `pnl.csv`, and `anomalies.csv` to `output/`.