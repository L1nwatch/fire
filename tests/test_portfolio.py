import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from threading import Barrier

from pydantic import ValidationError

from app import db
from app.portfolio import PortfolioTrade, record_portfolio_trade


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "fire.sqlite3"
        self.conn = db.connect(self.path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.order = dict(
            account_id="WS-TFSA", symbol="VFV.TO", side="BUY", quantity=4, average_price=100.25,
            net_amount=401, currency="CAD", filled_at="2026-06-01T10:15:00-04:00",
            source="wealthsimple", idempotency_key="demo-fill-001", expected_revision="r1", dry_run=False,
        )
        items = [
            dict(id="vfv", account="WS-TFSA", symbol="VFV.TO", type="ETF", shares=10, costBasis=120, unitPrice=130),
            dict(id="cash", account="WS-TFSA", type="Cash", amount=2000),
            dict(id="usd", account="WS-TFSA", type="Cash", amount=700, currency="USD"),
            dict(id="other", account="IBKR", symbol="VFV.TO", type="Stock", shares=2, costBasis=88, unitPrice=110),
            dict(id="other-cash", account="IBKR", type="Cash", amount=300),
        ]
        db.save_portfolio_state(self.conn, {
            "revision": "r0", "snapshots": [{"date": "CURRENT", "id": "today", "items": items}],
        })
        with self.conn:
            self.conn.execute("INSERT INTO portfolio_snapshots (id, date) VALUES ('history', '2025-01-01')")
            self.conn.execute("""INSERT INTO portfolio_items
                (id, snapshot_id, name, item_type, account, symbol, shares, cost_basis)
                VALUES ('old', 'history', 'VFV', 'ETF', 'WS-TFSA', 'VFV.TO', 10, 119.99)""")

    def book(self, **changes):
        return record_portfolio_trade(self.conn, PortfolioTrade(**(self.order | changes)), actor="tester")

    def state(self):
        return db.load_portfolio_state(self.conn)

    def dump(self):
        return list(self.conn.iterdump())

    def test_preview_post_and_idempotency(self):
        original = self.dump()
        initial = self.state()
        with closing(sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            preview = record_portfolio_trade(reader, PortfolioTrade(**(self.order | {"dry_run": True})), actor="tester")
        self.assertEqual(self.dump(), original)
        self.assertIsNone(preview["trade_id"])
        self.assertEqual(preview["revision"], "r1")
        result = self.book()
        self.assertEqual(result["after"], preview["after"])
        self.assertEqual(result["revision"], "r2")
        self.assertEqual(result["before"]["total_cost"], "1200")
        self.assertEqual(result["after"]["total_cost"], "1601")
        self.assertAlmostEqual(float(result["after"]["average_cost"]), 114.36, places=2)
        current, history = self.state()["snapshots"]
        holding, cash, *others = current["items"]
        self.assertEqual((holding["shares"], holding["amount"], holding["unitPrice"]), (14, 1820, 130))
        self.assertEqual((cash["amount"], cash["costBasis"]), (1599, 1599))
        self.assertEqual(others, initial["snapshots"][0]["items"][2:])
        self.assertEqual(history, initial["snapshots"][1])
        self.assertEqual(history["items"][0]["totalCost"], "1199.9")
        committed = self.dump()
        replay = self.book(net_amount="401.00", filled_at="2026-06-01T14:15:00Z")
        self.assertEqual(replay, {**result, "replayed": True})
        with self.assertRaisesRegex(ValueError, "idempotency_key"):
            self.book(quantity="4.01")
        self.assertEqual(self.dump(), committed)
        audit, = self.conn.execute("SELECT * FROM portfolio_trades").fetchall()
        self.assertEqual(json.loads(audit["result_json"]), result)
        self.assertEqual(audit["actor"], "tester")
        self.assertEqual(json.loads(audit["request_json"])["average_price"], "100.25")

    def test_fractional_fee_inclusive_net_and_web_round_trip(self):
        self.book()
        result = self.book(quantity="0.123456789123", average_price="100", net_amount="12.390000000001",
                           expected_revision="r2", idempotency_key="fraction")
        self.assertEqual(result["after"]["total_cost"], "1613.390000000001")
        self.assertEqual(result["after"]["cash_balance"], "1586.609999999999")
        state = self.state()
        holding = state["snapshots"][0]["items"][0]
        holding["unitPrice"] = 133.5
        state["snapshots"][1]["notes"] = "attempted history change"
        self.assertEqual(db.save_portfolio_state(self.conn, state), "r4")
        current, history = self.state()["snapshots"]
        self.assertEqual(history["notes"], "")
        holding, cash = current["items"][:2]
        self.assertEqual(holding["id"], "vfv")
        self.assertEqual(holding["sharesExact"], "14.123456789123")
        self.assertEqual(holding["totalCost"], result["after"]["total_cost"])
        self.assertEqual(cash["amountExact"], result["after"]["cash_balance"])
        self.assertEqual(holding["unitPrice"], 133.5)
        result = self.book(quantity="0.876543210877", net_amount="100.01",
                           expected_revision="r4", idempotency_key="again")
        self.assertEqual(result["after"]["shares"], "15")
        self.assertEqual(result["after"]["total_cost"], "1713.400000000001")

    def test_sale_preserves_recurring_average_across_receipts(self):
        buy = self.book()
        sell = self.book(side="SELL", quantity=2, net_amount=245,
                         expected_revision="r2", idempotency_key="sell")
        self.assertEqual(sell["after"]["average_cost"], buy["after"]["average_cost"])
        self.assertEqual(Decimal(sell["after"]["total_cost"]).quantize(Decimal(".01")), Decimal("1372.29"))
        next_buy = self.book(quantity=1, net_amount=100, expected_revision="r3", idempotency_key="next")
        self.assertEqual(next_buy["before"], sell["after"])

    def test_partial_sale_liquidation_and_reopening(self):
        partial = self.book(side="SELL", quantity="2.125", average_price=140, net_amount="296.50")
        self.assertEqual(partial["after"], {
            "shares": "7.875", "total_cost": "945", "average_cost": "120", "cash_balance": "2296.5",
        })
        close = self.book(side="SELL", quantity="7.875", net_amount=800,
                          expected_revision="r2", idempotency_key="exit")
        self.assertEqual(close["after"], {
            "shares": "0", "total_cost": "0", "average_cost": "0", "cash_balance": "3096.5",
        })
        holding = self.state()["snapshots"][0]["items"][0]
        self.assertEqual((holding["amount"], holding["costBasis"], holding["unitPrice"]), (0, 0, 130))
        db.save_portfolio_state(self.conn, self.state())
        entry = self.book(idempotency_key="new", expected_revision="r4")
        self.assertEqual(entry["holding_id"], "vfv")
        self.assertEqual(Decimal(entry["after"]["average_cost"]), Decimal("100.25"))

    def test_fail_closed_without_partial_writes(self):
        original = self.dump()
        for changes in [dict(net_amount=2001), dict(side="SELL", quantity="10.00001"),
                        dict(expected_revision="r0"), dict(account_id="unknown"), dict(symbol="VFV"),
                        dict(currency="USD"), dict(symbol="NEW"), dict(quantity=0), dict(net_amount=-2),
                        dict(average_price="Infinity"), dict(filled_at="2026-01-01T00:00:00"),
                        dict(filled_at="2026-02-31T00:00:00Z"), dict(quantity=True), dict(account_id=" ")]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.book(**changes)
            self.assertEqual(self.dump(), original)
        for field in ("expected_revision", "idempotency_key"):
            with self.assertRaises(ValidationError):
                PortfolioTrade(**{k: v for k, v in self.order.items() if k != field})

    def test_unbound_or_ambiguous_rows_and_missing_current(self):
        for sql in [
            "UPDATE portfolio_items SET account = '', name = 'Cash' WHERE id = 'cash'",
            "UPDATE portfolio_items SET account = '' WHERE id = 'vfv'",
            "UPDATE portfolio_items SET account = 'WS-TFSA' WHERE id = 'other'",
            "UPDATE portfolio_items SET account = 'WS-TFSA' WHERE id = 'other-cash'",
            "UPDATE portfolio_items SET item_type = 'Option' WHERE id = 'vfv'",
            "UPDATE portfolio_snapshots SET date = '2026-01-01' WHERE date = 'CURRENT'",
        ]:
            with self.subTest(sql=sql):
                with self.conn:
                    self.conn.execute(sql)
                before = self.dump()
                with self.assertRaises(ValueError):
                    self.book()
                self.assertEqual(self.dump(), before)
                with self.conn:
                    self.conn.execute("UPDATE portfolio_items SET account = 'WS-TFSA' WHERE id IN ('cash', 'vfv')")
                    self.conn.execute("UPDATE portfolio_items SET account = 'IBKR' WHERE id LIKE 'other%'")
                    self.conn.execute("UPDATE portfolio_items SET item_type = 'ETF' WHERE id = 'vfv'")

    def use_asset_names(self, account="WS-TFSA", other="WS-RRSP"):
        with self.conn:
            self.conn.executemany("UPDATE portfolio_items SET account = '', name = ? WHERE id = ?", [
                (f"{account}-VFV", "vfv"), (f"{account}-CASH", "cash"),
                (f"{other}-VFV", "other"), (f"{other}-CASH", "other-cash"),
                ("WS-CASH", "usd"),
            ])
        del self.order["account_id"]

    def test_full_asset_name_selects_exact_account_and_cash(self):
        self.use_asset_names()
        before = self.dump()
        with self.assertRaisesRegex(ValueError, "exactly one CURRENT holding"):
            self.book()
        preview = self.book(symbol="ws-tfsa-vfv", dry_run=True)
        self.assertEqual(self.dump(), before)
        self.assertEqual(preview["cash_name"], "WS-TFSA-CASH")
        self.assertEqual(preview["fill"]["symbol"], "VFV.TO")
        self.assertEqual(preview["fill"]["account_id"], "WS-TFSA")
        posted = self.book(symbol="WS-TFSA-VFV")
        self.assertTrue(self.book(symbol="WS-TFSA-VFV")["replayed"])
        self.assertEqual(posted["after"], preview["after"])
        self.assertEqual(posted["after"]["total_cost"], "1601")
        holding, cash, usd, other, other_cash = self.state()["snapshots"][0]["items"]
        self.assertEqual((holding["shares"], cash["amount"]), (14, 1599))
        self.assertEqual((other["shares"], other_cash["amount"], usd["amount"]), (2, 300, 700))
        self.assertEqual((holding["account"], cash["account"]), ("", ""))
        self.assertEqual((holding["name"], cash["name"]), ("WS-TFSA-VFV", "WS-TFSA-CASH"))
        self.assertEqual(self.book(side="SELL", account_id="WS-TFSA", expected_revision="r2",
                                   idempotency_key="sale")["after"]["shares"], "10")

    def test_two_part_names_and_unique_broker_match(self):
        self.use_asset_names("WS", "IBKR")
        result = self.book(symbol="WS-VFV")
        self.assertEqual(result["cash_name"], "WS-CASH")
        result = self.book(source="ibkr", expected_revision="r2", quantity=1,
                           net_amount=100, idempotency_key="ibkr")
        self.assertEqual((result["holding_name"], result["cash_name"]), ("IBKR-VFV", "IBKR-CASH"))
        self.assertEqual(result["after"]["cash_balance"], "200")

    def test_named_accounts_reject_conflicts_and_missing_currency(self):
        self.use_asset_names()
        with self.conn:
            self.conn.execute("UPDATE portfolio_items SET currency='USD' WHERE id='cash'")
        before = self.dump()
        for changes in [
            {"symbol": "WS-TFSA-VFV"}, {"symbol": "WS-TFSA-VFV", "account_id": "WS-RRSP"},
            {"symbol": "WS-RRSP-VFV", "source": "ibkr"}, {"symbol": "WS-RRSP-VFV", "currency": "USD"},
            {"symbol": "VFV.TO"},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.book(**changes)
        self.assertEqual(before, self.dump())
        with self.conn:
            self.conn.execute("UPDATE portfolio_items SET account='WS-TFSA' WHERE id='other'")
        self.assertIsNone(self.state()["snapshots"][0]["items"][3]["account_id"])
        with self.assertRaisesRegex(ValueError, "conflicting account"):
            self.book(symbol="WS-RRSP-VFV")

    def test_rename_rederives_account_and_keeps_hyphenated_symbol(self):
        self.use_asset_names()
        state = self.state()
        holding, cash = state["snapshots"][0]["items"][:2]
        holding.update(name="ACCT-KILO-B", symbol="KILO-B.TO")
        cash["name"] = "ACCT-CASH"
        db.save_portfolio_state(self.conn, state)
        saved = self.state()["snapshots"][0]["items"][0]
        self.assertEqual((saved["account_id"], saved["account"]), ("ACCT", ""))
        result = self.book(symbol="ACCT-KILO-B", expected_revision="r2")
        self.assertEqual(result["cash_name"], "ACCT-CASH")
        for name in ("KILO-B", "ACCT--KILO-B", "Stock", "WS TFSA KILO"):
            with self.subTest(name=name):
                self.assertIsNone(db.portfolio_name_parts({
                    "name": name, "item_type": "ETF", "symbol": "KILO-B.TO",
                }))

    def test_rollback_on_audit_failure(self):
        self.conn.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON portfolio_trades
                          BEGIN SELECT RAISE(ABORT, 'storage failure'); END""")
        before = self.dump()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "storage failure"):
            self.book()
        self.assertEqual(self.dump(), before)

    def race(self, keys):
        barrier = Barrier(len(keys))

        def worker(key):
            with closing(db.connect(self.path)) as conn:
                barrier.wait(timeout=5)
                try:
                    trade = PortfolioTrade(**(self.order | {"idempotency_key": key}))
                    return record_portfolio_trade(conn, trade, actor="tester")
                except db.PortfolioConflict:
                    return None

        with ThreadPoolExecutor(max_workers=len(keys)) as pool:
            return list(pool.map(worker, keys))

    def test_concurrent_duplicate_receipts(self):
        results = self.race(["same", "same"])
        self.assertEqual(len({item["trade_id"] for item in results}), 1)
        self.assertEqual(sum(item["replayed"] for item in results), 1)
        self.assertEqual(self.state()["revision"], "r2")

    def test_concurrent_different_keys(self):
        results = self.race(["first", "second"])
        self.assertEqual(results.count(None), 1)
        self.assertEqual(self.state()["revision"], "r2")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM portfolio_trades").fetchone()[0], 1)

    def test_upgrade_legacy_portfolio_keeps_ids_and_data(self):
        with closing(db.connect(self.path.with_name("legacy.sqlite3"))) as conn:
            conn.executescript("""
                CREATE TABLE portfolio_items (id TEXT PRIMARY KEY, snapshot_id TEXT,
                    name TEXT, symbol TEXT, account TEXT, item_type TEXT, category TEXT,
                    shares REAL, unit_price REAL, cost_basis REAL, amount REAL,
                    currency TEXT, notes TEXT, position INTEGER);
                CREATE TABLE portfolio_snapshots (id TEXT PRIMARY KEY, date TEXT, currency TEXT, notes TEXT);
                INSERT INTO portfolio_snapshots VALUES ('today','CURRENT','CAD','');
                INSERT INTO portfolio_items VALUES
                    ('legacy','today','WS-TFSA-VFV.TO','VFV.TO','','ETF','Available',0.125,140,120,17.5,'CAD','',0);
            """)
            db.init_db(conn)
            state = db.load_portfolio_state(conn)
            item = state["snapshots"][0]["items"][0]
            self.assertEqual(item["account_id"], "WS-TFSA")
            self.assertEqual(item["account"], "")
            self.assertEqual(item["totalCost"], "15")
            self.assertEqual(item["holding_id"], "legacy")
            db.save_portfolio_state(conn, state)
            self.assertEqual(conn.execute("SELECT account FROM portfolio_items").fetchone()[0], "")
            db.init_db(conn)
            saved = db.load_portfolio_state(conn)
            self.assertEqual(saved["revision"], "r1")
            self.assertEqual(saved["snapshots"][0]["items"][0]["account_id"], "WS-TFSA")
