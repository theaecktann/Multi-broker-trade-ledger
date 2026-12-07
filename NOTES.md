# Implementation notes

## Assumptions the data forced

- Broker A includes a UTF-8 BOM and blank lines. Each CSV trade occupies one physical line. Blank lines contain no trades and still count toward source row numbers.
- Broker B uses spaces to group thousands, as in `1 179,46`. A suffix such as `.US` identifies the exchange, so `AAPL.US` and `AAPL` share a FIFO position even when their trades use different currencies.
- Broker C repeats fill IDs, including on an exact copy and on fills one second apart. Fill IDs are therefore unsuitable as unique keys. Among matching fills, the first valid fill in export order is kept. The fill stamped `2026-05-05T00:40:00+02:00` uses the May 4 UTC rate date.
- The exports supply trades only, so FIFO starts with zero holdings. A sale above the available quantity remains in the ledger and is flagged. Only the quantity matched to a buy contributes a price difference to realized P&L.

## What I would do next

- Confirm opening balances with the brokers and reconcile the flagged sale against the opening lots.
- Validate ticker mappings against instrument IDs before applying ticker-level FIFO to more exchanges or share classes.
- Add a way to refresh the historical FX snapshot and an end-to-end regression test that compares all three reports against expected CSVs offline.

## Time spent

About 12 minutes elapsed across the initial implementation, testing, and the offline FX follow-up, estimated from the session timestamps.
