"""Stage 1 checks: the SQLite schema and the settlement-station registry.

Run from the project folder:  python -m unittest discover -s tests -v
Uses only the standard library, so it runs on a fresh Termux install.
"""
import json
import sqlite3
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "config" / "schema.sql"
STATIONS = ROOT / "config" / "stations.json"
NOW = "2026-12-06T09:00:00.000Z"


def fresh_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    return con


def seed_market(con: sqlite3.Connection) -> None:
    con.execute(
        "INSERT INTO stations(city, icao, tz, unit, bucket_width, settlement, v1_supported, updated_at)"
        " VALUES ('nyc', 'KLGA', 'America/New_York', 'F', 2, 'metar_routine', 1, ?)", (NOW,))
    con.execute(
        "INSERT INTO events(event_id, slug, title, city, metric, obs_date, unit, station_icao,"
        " rules_text, rules_hash, first_seen_at, last_seen_at)"
        " VALUES ('e1', 'highest-temperature-in-nyc-on-december-6-2026', 't', 'nyc', 'high',"
        " '2026-12-06', 'F', 'KLGA', 'rules', 'h', ?, ?)", (NOW, NOW))
    con.execute(
        "INSERT INTO markets(condition_id, market_id, event_id, question, bucket_label, bucket_lo,"
        " bucket_hi, yes_token_id, no_token_id, tick_size, min_order_size, fee_rate, updated_at)"
        " VALUES ('c1', 'm1', 'e1', 'q', '54-55°F', 54, 55, 'yes1', 'no1', 0.01, 5, 0.01, ?)", (NOW,))


def add_order(con, coid, status="OPEN", mode="paper", side="BUY", token="yes1", price=0.30):
    con.execute(
        "INSERT INTO orders(client_order_id, mode, condition_id, token_id, outcome, side, order_type,"
        " price, size_shares, status, created_at, updated_at)"
        " VALUES (?, ?, 'c1', ?, 'YES', ?, 'GTC', ?, 5, ?, ?, ?)",
        (coid, mode, token, side, price, status, NOW, NOW))


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.con = fresh_db()
        seed_market(self.con)

    def test_schema_is_idempotent(self):
        # Re-running the script on an existing database must not fail or duplicate rows.
        self.con.executescript(SCHEMA.read_text(encoding="utf-8"))
        n = self.con.execute("SELECT COUNT(*) FROM schema_meta").fetchone()[0]
        self.assertEqual(n, 1)

    def test_client_order_id_is_unique(self):
        add_order(self.con, "k1")
        with self.assertRaises(sqlite3.IntegrityError):
            add_order(self.con, "k1", status="FILLED")

    def test_one_working_order_per_token_and_side(self):
        add_order(self.con, "k1", status="OPEN")
        with self.assertRaises(sqlite3.IntegrityError):
            add_order(self.con, "k2", status="PENDING_SUBMIT")

    def test_unknown_status_still_blocks_duplicates(self):
        # After a crash mid-submit the order is UNKNOWN until reconciled: no re-submit.
        add_order(self.con, "k1", status="UNKNOWN")
        with self.assertRaises(sqlite3.IntegrityError):
            add_order(self.con, "k2", status="OPEN")

    def test_finished_orders_do_not_block_new_ones(self):
        add_order(self.con, "k1", status="CANCELLED")
        add_order(self.con, "k2", status="FILLED")
        add_order(self.con, "k3", status="OPEN")  # allowed

    def test_paper_and_live_are_separate(self):
        add_order(self.con, "k1", mode="paper")
        add_order(self.con, "k2", mode="live")  # different mode: allowed
        with self.assertRaises(sqlite3.IntegrityError):
            add_order(self.con, "k3", mode="banana")

    def test_buy_and_sell_can_coexist(self):
        add_order(self.con, "k1", side="BUY")
        add_order(self.con, "k2", side="SELL")

    def test_price_must_be_a_probability(self):
        for bad in (0.0, 1.0, 1.5, -0.1):
            with self.assertRaises(sqlite3.IntegrityError):
                add_order(self.con, f"bad{bad}", price=bad, token=f"t{bad}")

    def test_foreign_keys_enforced(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute(
                "INSERT INTO fills(fill_id, client_order_id, mode, ts, price, size_shares)"
                " VALUES ('f1', 'no-such-order', 'paper', ?, 0.3, 5)", (NOW,))

    def test_ledger_balance(self):
        rows = [("DEPOSIT", 40.0), ("BUY", -1.5), ("FEE", -0.0105), ("REDEEM", 5.0)]
        for kind, amt in rows:
            self.con.execute("INSERT INTO ledger(ts, mode, kind, amount_usd) VALUES (?, 'paper', ?, ?)",
                             (NOW, kind, amt))
        bal = self.con.execute("SELECT ROUND(SUM(amount_usd), 6) FROM ledger WHERE mode='paper'").fetchone()[0]
        self.assertAlmostEqual(bal, 43.4895, places=6)
        live = self.con.execute("SELECT COALESCE(SUM(amount_usd), 0) FROM ledger WHERE mode='live'").fetchone()[0]
        self.assertEqual(live, 0)


class StationRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = json.loads(STATIONS.read_text(encoding="utf-8"))
        cls.stations = cls.doc["stations"]

    def test_cities_unique(self):
        cities = [s["city"] for s in self.stations]
        self.assertEqual(len(cities), len(set(cities)))

    def test_every_timezone_is_valid(self):
        for s in self.stations:
            ZoneInfo(s["tz"])  # raises if unknown

    def test_supported_stations_are_complete(self):
        for s in self.stations:
            if not s["v1_supported"]:
                self.assertTrue(s["unsupported_reason"], s["city"])
                continue
            self.assertRegex(s["icao"], r"^[A-Z0-9]{4}$")
            self.assertEqual(s["settlement"], "metar_routine")
            self.assertTrue(-90 <= s["lat"] <= 90 and -180 <= s["lon"] <= 180, s["city"])
            self.assertIn(s["unit"], ("F", "C"))
            self.assertEqual(s["bucket_width"], 2 if s["unit"] == "F" else 1)

    def test_known_settlement_stations(self):
        # Spot checks against live event rules read on 2026-12-06.
        by_city = {s["city"]: s for s in self.stations}
        self.assertEqual(by_city["nyc"]["icao"], "KLGA")
        self.assertEqual(by_city["london"]["icao"], "EGLC")
        self.assertEqual(by_city["chicago"]["icao"], "KORD")
        self.assertEqual(by_city["seoul"]["icao"], "RKSI")
        self.assertEqual(by_city["nyc"]["unit"], "F")
        self.assertEqual(by_city["london"]["unit"], "C")

    def test_registry_loads_into_schema(self):
        con = fresh_db()
        for s in self.stations:
            con.execute(
                "INSERT INTO stations(city, icao, name, lat, lon, elev_m, tz, unit, bucket_width,"
                " settlement, v1_supported, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (s["city"], s["icao"], s["name"], s["lat"], s["lon"], s["elev_m"], s["tz"], s["unit"],
                 s["bucket_width"], s["settlement"], int(s["v1_supported"]), NOW))
        n = con.execute("SELECT COUNT(*) FROM stations WHERE v1_supported=1").fetchone()[0]
        self.assertGreaterEqual(n, 40)


if __name__ == "__main__":
    unittest.main()
