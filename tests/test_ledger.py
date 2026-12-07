import csv
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread, current_thread
import unittest
from unittest.mock import patch


A_HEADER = "Date,Symbol,Side,Quantity,Price,Commission\n"
B_HEADER = "Trade Date;Instrument;Direction;Quantity;Price;Currency;Fee\n"


class LedgerTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.input = self.root / "input"
        self.output = self.root / "output"
        self.input.mkdir()
        self.exports()

    def exports(self, a="", b="", c='{"orders": []}'):
        (self.input / "broker_a.csv").write_text(A_HEADER + a, encoding="utf-8-sig")
        (self.input / "broker_b.csv").write_bytes((B_HEADER + b).encode("cp1252"))
        (self.input / "broker_c.json").write_text(c, encoding="utf-8")

    def report(self, name):
        with (self.output / f"{name}.csv").open(encoding="utf-8", newline="") as file:
            return list(csv.DictReader(file))

    def run_with_rates(self, rates):
        from ledger.__main__ import main

        response = {"amount": 1, "base": "EUR", "rates": rates}
        with patch("ledger.fx.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as request:
            self.assertEqual(main(["--input", str(self.input), "--out", str(self.output)]), 0)
        request.assert_called_once()
        self.assertIn("api.frankfurter.dev/v1/", request.call_args.args[0])

    def test_cross_broker_fifo_uses_utc_and_previous_rate_and_logs_excess(self):
        fill = '{ "executed_at":"2024-01-08T01:00:00+02:00", "quantity":"6", "price":20, "fee":1 }'
        self.exports(
            a="01/05/2024,ABC,BUY,2,10,1\n\n01/08/2024,ABC,SELL,1,20\n",
            b="06.01.2024; abc.us ;Buy;3;10,12; EUR ;0,25\n",
            c='{"orders":[{"symbol":"ABC","side":"s","currency":"GBP","fills":[' + fill + ']}]}',
        )
        self.run_with_rates({"2024-01-05": {"USD": 1.25, "GBP": 0.8}, "2024-01-08": {"USD": 2, "GBP": 1}})

        ledger = self.report("ledger")
        self.assertEqual([row["trade_id"] for row in ledger], ["A-2", "B-2", "C-1", "A-4"])
        self.assertEqual(ledger[1]["price_usd"], "12.6500")
        self.assertEqual(ledger[2]["executed_at_utc"], "2024-01-07T23:00:00Z")
        self.assertEqual(ledger[2]["fx_date"], "2024-01-05")
        self.assertEqual(ledger[2]["fx_rate"], "1.562500")
        self.assertEqual(ledger[3]["fx_date"], "2024-01-08")
        self.assertEqual(self.report("pnl"), [{
            "ticker": "ABC", "buys": "2", "sells": "2", "quantity_bought": "5",
            "quantity_sold": "7", "realized_pnl_usd": "95.42", "fees_usd": "2.88",
            "open_quantity": "0",
        }])
        self.assertEqual({(row["reason"], row["raw"]) for row in self.report("anomalies")}, {
            ("sell_exceeds_holdings", fill),
            ("sell_exceeds_holdings", "01/08/2024,ABC,SELL,1,20"),
        })

    def test_duplicates_use_only_previously_kept_fills_and_full_timestamp(self):
        timestamps = ["02.900", "01.900", "00.900", "02.900", "01.901", "03.9000001"]
        fills = [{"executed_at": f"2024-01-08T00:00:{second}Z", "quantity": "1.25", "price": 10}
                 for second in timestamps]
        self.exports(c=json.dumps({"orders": [
            {"symbol": "ABC", "side": "B", "currency": "USD", "fills": fills[:2]},
            {"symbol": "ABC", "side": "buy", "currency": "USD", "fills": fills[2:]},
        ]}))
        result = subprocess.run([sys.executable, "-m", "ledger", "--input", str(self.input),
                                 "--out", str(self.output)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row["trade_id"] for row in self.report("ledger")], ["C-3", "C-1", "C-6"])
        self.assertEqual(self.report("pnl")[0]["open_quantity"], "3.75")
        self.assertEqual({(row["source_row"], row["reason"]) for row in self.report("anomalies")},
                         {("2", "duplicate"), ("4", "duplicate"), ("5", "duplicate")})

    def test_bad_rows_report_original_text_and_keep_physical_line_numbers(self):
        self.exports(
            a='not-a-date,ABC,BUY,1,10,0\n   \n01/08/2024, ,BUY,1,10,0\n'
              '01/08/2024,ABC,BUY,-1,10,0\n01/08/2024,ABC,BUY,1,0,0\n'
              '01/08/2024,ABC,HOLD,1,10,0\n01/08/2024,ABC,BUY,NaN,10,0\n'
              '"no closing quote\n01/08/2024,ABC,BUY,1, \t"1,000.50"\t ,\n',
            b="08.01.2024;ABC.US;Buy;1;10,00;XXX;3\n"
              "08.01.2024;XYZ.US;Buy;1;1\xa0234,50;USD;\n",
        )
        from ledger.__main__ import main

        self.assertEqual(main(["--input", str(self.input), "--out", str(self.output)]), 0)
        ledger = self.report("ledger")
        self.assertEqual([(row["trade_id"], row["price"]) for row in ledger],
                         [("A-10", "1000.50"), ("B-3", "1234.50")])
        anomalies = self.report("anomalies")
        self.assertEqual([(row["source_row"], row["reason"]) for row in anomalies], [
            ("2", "bad_date"), ("4", "missing_ticker"), ("5", "non_positive_quantity"),
            ("6", "non_positive_price"), ("7", "bad_side"), ("8", "unparseable_number"),
            ("9", "unparseable_number"), ("2", "unknown_currency"),
        ])
        self.assertEqual(anomalies[2]["raw"], "01/08/2024,ABC,BUY,-1,10,0")

    def test_pnl_uses_unrounded_prices(self):
        self.exports(b="08.01.2024;ABC.PL;Buy;3000;1,00001;PLN;\n"
                       "09.01.2024;ABC.PL;Sell;3000;1,00002;PLN;\n")
        self.run_with_rates({"2024-01-08": {"USD": 1, "PLN": 3}})
        self.assertEqual([row["price_usd"] for row in self.report("ledger")], ["0.3333", "0.3333"])
        self.assertEqual(self.report("pnl")[0]["realized_pnl_usd"], "0.01")

    def test_complete_historical_rate_snapshot_works_without_a_connection(self):
        from ledger.__main__ import main

        self.exports(b="06.01.2024;ABC.US;Buy;3;10,12;EUR;0,25\n")
        snapshot = {
            "amount": 1, "base": "EUR", "start_date": "2023-12-29", "end_date": "2024-01-08",
            "rates": {"2023-12-29": {"USD": 1.1}, "2024-01-05": {"USD": 1.25}, "2024-01-08": {"USD": 2}},
        }
        (self.input / "frankfurter-rates.json").write_text(json.dumps(snapshot), encoding="utf-8")
        with patch("ledger.fx.urlopen", side_effect=OSError("DNS lookup failed")) as request:
            self.assertEqual(main(["--input", str(self.input), "--out", str(self.output)]), 0)
        request.assert_not_called()
        ledger = self.report("ledger")
        self.assertEqual(ledger[0]["price_usd"], "12.6500")
        self.assertEqual(ledger[0]["fx_date"], "2024-01-05")

        self.exports(b="09.01.2024;ABC.US;Buy;3;10,12;EUR;0,25\n")
        self.run_with_rates({"2024-01-09": {"USD": 1.5}})
        self.assertEqual(self.report("ledger")[0]["fx_date"], "2024-01-09")

    def test_concurrent_runs_publish_one_consistent_report_set(self):
        from ledger.__main__ import main

        self.exports(a="01/08/2024,FIRST,BUY,1,1,0\n")
        other = self.root / "other"
        other.mkdir()
        (other / "broker_a.csv").write_text(A_HEADER + "01/08/2024,SECOND,BUY,1,1,0\n", encoding="utf-8")
        for name in ("broker_b.csv", "broker_c.json"):
            (other / name).write_bytes((self.input / name).read_bytes())

        original_replace = Path.replace
        first_ledger_published, second_done = Event(), Event()
        statuses = []

        def delayed_replace(path, target):
            result = original_replace(path, target)
            if path.name == "ledger.csv" and current_thread() is first:
                first_ledger_published.set()
                second_done.wait(timeout=1)
            return result

        def run(directory, done=None):
            try:
                statuses.append(main(["--input", str(directory), "--out", str(self.output)]))
            finally:
                if done is not None:
                    done.set()

        first = Thread(target=run, args=(self.input,))
        second = Thread(target=run, args=(other, second_done))
        with patch.object(Path, "replace", delayed_replace):
            first.start()
            self.assertTrue(first_ledger_published.wait(timeout=5))
            second.start()
            first.join(timeout=5)
            second.join(timeout=5)

        self.assertEqual(statuses, [0, 0])
        self.assertEqual(self.report("ledger")[0]["ticker"], self.report("pnl")[0]["ticker"])
