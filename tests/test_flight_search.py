import json
import sqlite3
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import japan_trips as fs


def config():
    return {
        "search": {
            "origins": ["BUD", "VIE"],
            "destinations": ["TYO", "OSA"],
            "date_start": "2027-03-22",
            "date_end": "2027-04-03",
            "trip_min_days": 12,
            "trip_max_days": 12,
            "max_stops": 2,
            "checked_bags": 1,
            "adults": 2,
            "step_days": 1,
        },
        "costs": {
            "shinkansen_eur": 90.0,
            "domestic_flight_eur": 65.0,
            "flixbus_eur": 15.0,
        },
        "currency": {"huf_per_eur": 400.0, "eur_per_gbp": 1.2},
        "cache": {"ttl_hours": 4, "max_rank_age_hours": 12},
        "scan": {
            "workers": 1,
            "requests_per_second": 1000,
            "top_n": 40,
            "history_top_n": 6,
        },
        "ranking": {"max_leg_hours": 30, "max_leg_hours_display": 48},
        "skyscanner": {
            "enabled": False,
            "max_age_hours": 36,
            "currency": "HUF",
        },
        "history": {"retention_days": 180},
    }


def detail(route, hours=18):
    start, end = route.split(" -> ")[0], route.split(" -> ")[-1]
    return {
        "price": 500.0,
        "route": route,
        "stops": route.count(" -> ") - 1,
        "dur_h": hours,
        "airlines": ["Test Air"],
        "legs": [{"from": start, "to": end, "date": "2027-03-22"}],
    }


class BagFeeTests(unittest.TestCase):
    def test_unknown_carrier_is_treated_as_bag_inclusive(self):
        pp, items, included = fs.bag_fees_for_legs(
            [("outbound", ["Airline"]), ("return", ["Airline"])], 2
        )
        self.assertEqual(pp, 0)
        self.assertEqual(items, [])
        self.assertTrue(included)

    def test_checked_fee_is_one_shared_bag_over_the_party(self):
        pp, items, included = fs.bag_fees_for_legs(
            [("outbound", ["Scoot"]), ("return", ["Scoot"])], 2
        )
        # 2 directions x EUR 45 for one shared bag, split over 2 adults
        self.assertAlmostEqual(pp, 45.0)
        self.assertFalse(included)
        self.assertEqual(
            [n for n, _ in items],
            ["Checked bag · Scoot (outbound)", "Checked bag · Scoot (return)"],
        )

    def test_cabin_fee_is_charged_per_person(self):
        pp, items, _ = fs.bag_fees_for_legs(
            [("outbound", ["Wizz Air"]), ("return", [])], 2
        )
        self.assertAlmostEqual(pp, (35.0 + 2 * 15.0) / 2)
        self.assertIn(("Cabin bag · Wizz Air (outbound)", 15.0), items)

    def test_name_normalization_matches_ota_and_gf_names(self):
        self.assertEqual(fs._bag_fees("ANA (All Nippon Airways)"), (0.0, 0.0))
        self.assertEqual(fs._bag_fees("Austrian Airlines"), (70.0, 0.0))
        self.assertEqual(fs._bag_fees("Lufthansa City Airlines"), (70.0, 0.0))
        self.assertEqual(fs._bag_fees("Jetstar Japan"), (25.0, 0.0))
        self.assertEqual(fs._bag_fees("SWISS"), (70.0, 0.0))
        self.assertEqual(fs._bag_fees("Korean Air"), (0.0, 0.0))

    def test_mixed_carriers_sum_the_unique_charging_ones(self):
        pp, items, _ = fs.bag_fees_for_legs(
            [("outbound", ["Lufthansa", "ANA", "Scoot", "Lufthansa"])], 2
        )
        self.assertAlmostEqual(pp, (70.0 + 45.0) / 2)
        self.assertEqual(len(items), 2)


def ss_row(
    deals_json,
    fetched_at,
    origin="BUD",
    in_city="TYO",
    out_city=None,
    home=None,
    d1="2027-03-22",
    d2="2027-04-03",
    total=1,
    adults=2,
    currency="HUF",
):
    """Build a skyscanner_prices row tuple in the shape _ss_itineraries reads.
    Defaults to a BUD-TYO round trip. out_city/home turn it into an open-jaw
    (multi-city) row with key v2_2|OJ|origin|in_city|out_city|home|d1|d2."""
    if out_city is not None or home is not None:
        oc = out_city or in_city
        h = home or origin
        key = f"v2_2|OJ|{origin}|{in_city}|{oc}|{h}|{d1}|{d2}"
        return (
            key,
            origin,
            h,
            d1,
            d2,
            total,
            deals_json,
            fetched_at,
            adults,
            currency,
        )
    return (
        f"v2_2|{origin}|{in_city}|{d1}|{d2}",
        origin,
        in_city,
        d1,
        d2,
        total,
        deals_json,
        fetched_at,
        adults,
        currency,
    )


class RankingTests(unittest.TestCase):
    def test_round_trip_endpoint_cost_and_open_jaw_uniqueness(self):
        cfg = config()
        rows = {
            ("RT", "VIE", "TYO", "2027-03-22", "2027-04-03"): detail("VIE -> HND"),
            ("OW", "VIE", "OSA", "2027-03-22", ""): detail("VIE -> KIX"),
            ("OW", "TYO", "VIE", "2027-04-03", ""): detail("HND -> VIE"),
        }

        itins = fs.build_itineraries(cfg, rows)
        rt = next(it for it in itins if it["kind"] == "RT")
        oj = [it for it in itins if it["kind"] == "OJ"]

        self.assertEqual(rt["ret_dest"], "VIE")
        self.assertEqual(rt["transfers"], 185.0)
        self.assertEqual(len(oj), 1)
        self.assertEqual(len({it["key"] for it in itins}), len(itins))

    def test_cache_key_contains_passenger_and_query_semantics(self):
        cfg = config()
        key = fs.key_of("RT", "BUD", "TYO", "2027-03-22", "2027-04-03", cfg)
        self.assertIn("|economy|EUR|en|2|", key)
        cfg["search"]["adults"] = 3
        self.assertNotEqual(
            key,
            fs.key_of("RT", "BUD", "TYO", "2027-03-22", "2027-04-03", cfg),
        )

    def test_normalizes_party_total_and_filters_long_options(self):
        cfg = config()
        itins = [detail("BUD -> HND", 35), detail("BUD -> HND", 20)]
        itins[0]["price"] = 800
        itins[1]["price"] = 1000
        fs.normalize_per_person(itins, 2)
        price, selected = fs.summarize(itins, cfg)
        self.assertEqual(price, 500)
        self.assertEqual(selected["party_price"], 1000)

    def test_all_options_over_max_leg_hours_raise_too_long(self):
        cfg = config()
        itins = [detail("BUD -> HND", 35)]
        with self.assertRaises(fs.TooLongError):
            fs.summarize(itins, cfg)


class FailureTests(unittest.TestCase):
    @patch("japan_trips.google.time.sleep")
    @patch("japan_trips.google.fetch_html", side_effect=OSError("network down"))
    def test_transport_errors_are_retried_and_returned(self, fetch, _sleep):
        itins, error, suggestions, client, page = fs.fetch_with_retry(None)
        self.assertIsNone(itins)
        self.assertIn("network down", error)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(suggestions, [])
        self.assertIsNone(client)
        self.assertIsNone(page)

    @patch(
        "japan_trips.google.fetch_with_retry",
        return_value=(None, "OSError: temporary", [], None, None),
    )
    def test_failed_refresh_retains_last_good_price(self, _fetch):
        cfg = config()
        cfg["search"]["origins"] = ["BUD"]
        cfg["search"]["destinations"] = ["TYO"]
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        key = fs.key_of("RT", "BUD", "TYO", "2027-03-22", "2027-04-03", cfg)
        conn.execute(
            """INSERT INTO price_cache
               (key, kind, origin, dest, d1, d2, price, n_results, detail, fetched_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                key,
                "RT",
                "BUD",
                "TYO",
                "2027-03-22",
                "2027-04-03",
                700.0,
                1,
                json.dumps(detail("BUD -> HND")),
                "2026-01-01T00:00:00Z",
            ),
        )
        args = SimpleNamespace(workers=1, step=0, rank_only=False, force=True, limit=1)

        progress = fs.run_scan(cfg, conn, args, "2026-09-13T00:00:00Z")
        row = conn.execute(
            "SELECT price, fetched_at, last_attempt_at, last_error "
            "FROM price_cache WHERE key=?",
            (key,),
        ).fetchone()

        self.assertEqual(progress["fail"], 1)
        self.assertEqual(row[0], 700.0)
        self.assertEqual(row[1], "2026-01-01T00:00:00Z")
        self.assertIsNotNone(row[2])
        self.assertIn("temporary", row[3])

    @patch(
        "japan_trips.google.fetch_with_retry",
        return_value=(None, "OSError: persistent", [], None, None),
    )
    def test_failed_query_does_not_starve_unseen_queries(self, _fetch):
        cfg = config()
        cfg["search"]["origins"] = ["BUD"]
        cfg["search"]["destinations"] = ["TYO"]
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        args = SimpleNamespace(workers=1, step=0, rank_only=False, force=False, limit=1)

        fs.run_scan(cfg, conn, args, "2026-09-13T00:00:00Z")
        fs.run_scan(cfg, conn, args, "2026-09-13T01:00:00Z")

        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM price_cache").fetchone()[0], 2
        )

    @patch("japan_trips.google.fetch_return_legs")
    @patch("japan_trips.google.fetch_with_retry")
    def test_invalid_return_is_not_recorded_as_success(self, fetch, returns):
        cfg = config()
        cfg["search"]["origins"] = ["BUD"]
        cfg["search"]["destinations"] = ["TYO"]
        outbound = detail("BUD -> HND", 20)
        outbound["price"] = 2000
        outbound["legs"] = [{"from": "BUD", "to": "HND", "date": "2027-03-22"}]
        returned = detail("HND -> BUD", 40)
        returned["price"] = 2000
        returned["legs"] = [{"from": "HND", "to": "BUD", "date": "2027-04-03"}]
        fetch.return_value = ([outbound], None, [], object(), "page")
        returns.return_value = [returned]
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        args = SimpleNamespace(workers=1, step=0, rank_only=False, force=False, limit=1)

        progress = fs.run_scan(cfg, conn, args, "2026-09-13T00:00:00Z")

        self.assertEqual(progress["fail"], 1)
        self.assertIsNone(conn.execute("SELECT price FROM price_cache").fetchone()[0])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0], 0
        )

    @patch("japan_trips.google.fetch_return_legs")
    @patch("japan_trips.google.fetch_with_retry")
    def test_next_outbound_is_used_when_cheapest_return_is_invalid(
        self, fetch, returns
    ):
        cfg = config()
        cfg["search"]["origins"] = ["BUD"]
        cfg["search"]["destinations"] = ["TYO"]
        first = detail("BUD -> HND", 20)
        first["price"] = 2000
        first["legs"] = [{"from": "BUD", "to": "HND", "date": "2027-03-22"}]
        second = deepcopy(first)
        second["price"] = 2200
        invalid_return = detail("HND -> BUD", 40)
        invalid_return["price"] = 2000
        invalid_return["legs"] = [{"from": "HND", "to": "BUD", "date": "2027-04-03"}]
        valid_return = deepcopy(invalid_return)
        valid_return["price"] = 2100
        valid_return["dur_h"] = 20
        fetch.return_value = ([first, second], None, [], object(), "page")
        returns.side_effect = [[invalid_return], [valid_return]]
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        args = SimpleNamespace(workers=1, step=0, rank_only=False, force=False, limit=1)

        progress = fs.run_scan(cfg, conn, args, "2026-09-13T00:00:00Z")

        self.assertEqual(progress["fail"], 0)
        self.assertEqual(
            conn.execute("SELECT price FROM price_cache").fetchone()[0], 1050
        )
        self.assertEqual(returns.call_count, 2)


class SkyscannerTests(unittest.TestCase):
    def test_currency_conversion_is_explicit(self):
        self.assertEqual(fs._ss_eur(40000, "HUF", 400, 1.2), 100)
        self.assertEqual(fs._ss_eur(100, "GBP", 400, 1.2), 120)
        self.assertEqual(fs._ss_eur(100, "EUR", 400, 1.2), 100)
        with self.assertRaises(ValueError):
            fs._ss_eur(100, "USD", 400, 1.2)

    def test_fast_payload_uses_configured_party_size(self):
        payload = fs._ss_fast_payload(
            "BUD", "TYO", "2027-03-22", "2027-04-03", adults=2
        )
        self.assertEqual(payload["adults"], 2)

    def test_identity_is_stable_across_price_changes(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "price_raw": 300000,
            "price_fmt": "300 000 Ft",
            "currency": "HUF",
            "eur": 375.0,
            "agents": ["Agent"],
            "self_transfer": True,
            "protected": False,
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                    "arr": "2027-03-23T10:00",
                    "dur_min": 1200,
                    "carriers": ["Airline"],
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                    "arr": "2027-04-03T20:00",
                    "dur_min": 1200,
                    "carriers": ["Airline"],
                },
            ],
        }
        row = ss_row(json.dumps([deal]), fetched, total=100)
        first = fs._ss_itineraries(cfg, [row])
        changed = deepcopy(deal)
        changed["eur"] = 350.0
        changed["price_fmt"] = "280 000 Ft"
        second_row = (*row[:6], json.dumps([changed]), *row[7:])
        second = fs._ss_itineraries(cfg, [second_row])

        self.assertEqual(first[0]["key"], second[0]["key"])
        self.assertTrue(first[0]["bag_included"])
        self.assertTrue(first[0]["self_transfer"])

    def test_over_stop_limit_is_excluded(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "eur": 300,
            "agents": ["Agent"],
            "legs": [
                {"from": "BUD", "to": "HND", "stops": 3},
                {"from": "HND", "to": "BUD", "stops": 1},
            ],
        }
        row = ss_row(json.dumps([deal]), fetched)
        self.assertEqual(fs._ss_itineraries(cfg, [row]), [])

    def test_invalid_deals_are_skipped_before_accepting_eligible_ones(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        invalid = {
            "eur": 200,
            "agents": ["Invalid"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 3,
                    "dep": "2027-03-22T10:00",
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                },
            ],
        }
        valid = deepcopy(invalid)
        valid["eur"] = 300
        valid["agents"] = ["Valid"]
        valid["legs"][0]["stops"] = 1
        row = ss_row(json.dumps([invalid, invalid, valid]), fetched, total=3)

        result = fs._ss_itineraries(cfg, [row])

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["agent"], "Valid")

    def test_deal_without_google_match_is_still_ranked(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "eur": 300,
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                    "arr": "2027-03-23T10:00",
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                    "arr": "2027-04-03T20:00",
                },
            ],
        }
        row = ss_row(json.dumps([deal]), fetched)

        result = fs._ss_itineraries(cfg, [row])

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["ota_base_fare"], 300)
        self.assertEqual(result[0]["bag_fee_pp"], 0)

    def test_up_to_five_unique_deals_per_pair_are_accepted(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deals = []
        for i in range(6):
            deals.append(
                {
                    "eur": 300 + i,
                    "agents": [f"Agent{i}"],
                    "legs": [
                        {
                            "from": "BUD",
                            "to": "HND",
                            "stops": 1,
                            "dep": "2027-03-22T10:00",
                            "arr": "2027-03-23T10:00",
                        },
                        {
                            "from": "HND",
                            "to": "BUD",
                            "stops": 1,
                            "dep": "2027-04-03T10:00",
                            "arr": "2027-04-03T20:00",
                        },
                    ],
                }
            )
        row = ss_row(json.dumps(deals), fetched, total=6)

        result = fs._ss_itineraries(cfg, [row])

        self.assertEqual(len(result), 5)

    def test_stale_rows_become_indicative_then_expire(self):
        cfg = config()
        cfg["skyscanner"]["max_age_hours"] = 168
        cfg["skyscanner"]["indicative_after_hours"] = 24
        deal = {
            "eur": 300,
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                },
            ],
        }
        # ~96h old -> inside the indicative window (24h < age <= max_age 168h)
        fetched = (datetime.now(UTC) - timedelta(hours=96)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        row = ss_row(json.dumps([deal]), fetched)
        result = fs._ss_itineraries(cfg, [row])
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]["indicative"])

        # older than max_age_hours -> dropped
        expired = (datetime.now(UTC) - timedelta(hours=200)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        expired_row = ss_row(json.dumps([deal]), expired)
        self.assertEqual(fs._ss_itineraries(cfg, [expired_row]), [])

    def test_deal_cheaper_than_google_is_not_required_anymore(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "eur": 600,
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                },
            ],
        }
        row = ss_row(json.dumps([deal]), fetched)

        # Google RT at 500 — the deal is more expensive but still ranked
        result = fs._ss_itineraries(cfg, [row])

        self.assertEqual(len(result), 1)

    @staticmethod
    def _long_leg_row(dur_min_out, dur_min_ret):
        deal = {
            "eur": 300,
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                    "dur_min": dur_min_out,
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                    "dur_min": dur_min_ret,
                },
            ],
        }
        return ss_row(
            json.dumps([deal]),
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def test_ota_deals_over_google_leg_cap_kept_up_to_display_cap(self):
        cfg = config()
        # 31h + 38h legs: over max_leg_hours (30) but under display cap (48)
        kept = fs._ss_itineraries(cfg, [self._long_leg_row(1860, 2290)])
        self.assertEqual(len(kept), 1)

        # over the display cap: excluded
        cfg["ranking"]["max_leg_hours_display"] = 48
        self.assertEqual(fs._ss_itineraries(cfg, [self._long_leg_row(1860, 3200)]), [])

        # display cap disabled -> falls back to max_leg_hours
        cfg["ranking"]["max_leg_hours_display"] = 0
        self.assertEqual(fs._ss_itineraries(cfg, [self._long_leg_row(1860, 2290)]), [])

    def test_universe_matches_rt_plan(self):
        cfg = config()
        universe = set(fs._ss_universe(cfg))
        rt_plan = {spec[1:] for spec in fs.plan_queries(cfg) if spec[0] == "RT"}
        self.assertEqual(universe, rt_plan)

    def test_exploration_is_oldest_first_and_balanced(self):
        due = [
            ((0, "", c), c)
            for c in [
                ("RT", "BUD", "TYO", "2027-03-22", "2027-04-03"),
                ("RT", "BUD", "OSA", "2027-03-22", "2027-04-03"),
                ("RT", "VIE", "TYO", "2027-03-22", "2027-04-03"),
                ("RT", "VIE", "OSA", "2027-03-22", "2027-04-05"),
                ("RT", "VIE", "OSA", "2027-03-23", "2027-04-06"),
            ]
        ]
        picked = fs._select_exploration(due, 3)
        self.assertEqual(len(picked), 3)
        # round-robin across (route, duration) cells, oldest within each
        routes = {(c[1], c[2]) for c in picked}
        self.assertLessEqual(len(routes), 3)

    def test_wrong_route_or_date_is_excluded(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "eur": 300,
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "VIE",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-23T10:00",
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                },
            ],
        }
        row = ss_row(json.dumps([deal]), fetched, origin="VIE")

        self.assertEqual(fs._ss_itineraries(cfg, [row]), [])

    def test_duplicate_deals_do_not_hide_next_unique_deal(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        first = {
            "eur": 300,
            "agents": ["First"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                    "arr": "2027-03-23T10:00",
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                    "arr": "2027-04-03T20:00",
                },
            ],
        }
        second = deepcopy(first)
        second["agents"] = ["Second"]
        row = ss_row(json.dumps([first, first, second]), fetched, total=3)

        result = fs._ss_itineraries(cfg, [row])

        self.assertEqual(len(result), 2)

    def test_open_jaw_deal_is_ranked_as_oj(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "eur": 400,
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "VIE",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T12:10",
                    "arr": "2027-03-23T18:05",
                },
                {
                    "from": "KIX",
                    "to": "BUD",
                    "stops": 2,
                    "dep": "2027-04-03T14:00",
                    "arr": "2027-04-04T07:00",
                },
            ],
        }
        row = ss_row(
            json.dumps([deal]),
            fetched,
            origin="VIE",
            in_city="TYO",
            out_city="OSA",
            home="BUD",
        )

        result = fs._ss_itineraries(cfg, [row])

        self.assertEqual(len(result), 1)
        it = result[0]
        self.assertTrue(it["ss_oj"])
        self.assertEqual(it["out_origin"], "VIE")
        self.assertEqual(it["in_city"], "TYO")
        self.assertEqual(it["out_city"], "OSA")
        self.assertEqual(it["ret_dest"], "BUD")
        # open jaw: shinkansen only (no domestic flight), one FlixBus leg (VIE out)
        self.assertEqual(it["transfers"], 105.0)
        self.assertTrue(it["key"].startswith("SS|OJ|VIE|TYO|OSA|BUD|"))

    def test_open_jaw_wrong_return_city_is_excluded(self):
        cfg = config()
        fetched = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        deal = {
            "eur": 400,
            "agents": ["Agent"],
            "legs": [
                {"from": "VIE", "to": "HND", "stops": 1, "dep": "2027-03-22T12:10"},
                {"from": "KIX", "to": "VIE", "stops": 1, "dep": "2027-04-03T14:00"},
            ],
        }
        row = ss_row(
            json.dumps([deal]),
            fetched,
            origin="VIE",
            in_city="TYO",
            out_city="OSA",
            home="BUD",
        )
        self.assertEqual(fs._ss_itineraries(cfg, [row]), [])

    def test_open_jaw_universe_shapes_and_dates(self):
        cfg = config()
        universe = fs._ss_oj_universe(cfg)
        # 2 out origins x 2 return homes x 2 Japan directions x 1 date pair
        self.assertEqual(len(universe), 8)
        for combo in universe:
            self.assertEqual(combo[0], "OJ")
            self.assertIn((combo[2], combo[3]), (("TYO", "OSA"), ("OSA", "TYO")))
            self.assertIn(combo[1], ("BUD", "VIE"))
            self.assertIn(combo[4], ("BUD", "VIE"))
        # no pure round trips: Japan cities always differ
        self.assertTrue(all(c[2] != c[3] for c in universe))

    def test_combo_key_and_parse_round_trip(self):
        rt = ("RT", "BUD", "TYO", "2027-03-22", "2027-04-03")
        oj = ("OJ", "VIE", "TYO", "OSA", "BUD", "2027-03-22", "2027-04-03")
        self.assertEqual(fs.parse_ss_key(fs.combo_key(rt, "v2_2")), rt)
        self.assertEqual(fs.parse_ss_key(fs.combo_key(oj, "v2_2")), oj)
        self.assertIsNone(fs.parse_ss_key("v2_2|garbage"))

    def test_oj_fast_payload_legs(self):
        payload = fs._ss_fast_payload_legs(
            [("VIE", "TYO", "2027-04-06"), ("OSA", "BUD", "2027-04-21")], adults=2
        )
        self.assertEqual(len(payload["legs"]), 2)
        self.assertEqual(
            payload["legs"][0]["legDestination"]["entityId"],
            fs._SS_ENTITY_IDS["TYO"],
        )
        self.assertEqual(
            payload["legs"][1]["legOrigin"]["entityId"],
            fs._SS_ENTITY_IDS["OSA"],
        )
        # RT payload is unchanged by the generalization
        rt = fs._ss_fast_payload("BUD", "TYO", "2027-03-22", "2027-04-03", adults=2)
        self.assertEqual(len(rt["legs"]), 2)
        self.assertNotIn("placeOfStay", rt["legs"][1])
        self.assertEqual(
            rt["legs"][1]["legOrigin"]["entityId"], fs._SS_ENTITY_IDS["TYO"]
        )

    def test_multicity_url(self):
        url = fs._ss_multicity_url(
            [("VIE", "TYO", "2027-04-06"), ("OSA", "BUD", "2027-04-21")],
            "skyscanner.hu",
            2,
        )
        self.assertIn(
            "https://www.skyscanner.hu/transport/d/vie/2027-04-06/tyoa/osaa/2027-04-21/bud/",
            url,
        )
        self.assertIn("adultsv2=2", url)
        self.assertIn("cabinclass=economy", url)


class SchedulerTests(unittest.TestCase):
    def _cfg(self):
        cfg = config()
        cfg["skyscanner"] = {
            "enabled": True,
            "min_age_hours": 3,
            "hot_combos": 1,
            "neighbour_combos": 0,
            "explore_combos": 3,
            "oj_enabled": False,
            "hot_refresh_hours": 18,
            "explore_refresh_hours": 120,
            "top_deals": 10,
            "eligible_deals": 5,
            "max_age_hours": 168,
            "indicative_after_hours": 24,
            "currency": "HUF",
            "domain": "skyscanner.hu",
        }
        return cfg

    @staticmethod
    def _raw_deal(price_raw=60000):
        return {
            "price_raw": price_raw,
            "price_fmt": f"{price_raw} Ft",
            "currency": "HUF",
            "agents": ["Agent"],
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                    "arr": "2027-03-23T10:00",
                    "dur_min": 1200,
                    "carriers": ["Airline"],
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                    "arr": "2027-04-03T20:00",
                    "dur_min": 1200,
                    "carriers": ["Airline"],
                },
            ],
        }

    @patch("japan_trips.skyscanner._travelpayouts_cheap_pairs", return_value={})
    @patch("japan_trips.skyscanner.skyscanner_spotcheck")
    def test_tiered_selection_and_persistence(self, spotcheck, _tp):
        cfg = self._cfg()
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        winner = ("BUD", "TYO", "2027-03-22", "2027-04-03")
        conn.execute(
            """INSERT INTO skyscanner_prices
               (key, origin, dest, d1, d2, total_results, deals_json,
                fetched_at, adults, currency)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                "v2_2|" + "|".join(winner),
                *winner,
                1,
                json.dumps([{"eur": 300.0, "agents": ["Agent"]}]),
                "2026-09-11T00:00:00Z",  # older than hot_refresh_hours
                2,
                "HUF",
            ),
        )
        spotcheck.return_value = [("RT", *winner, 5, [self._raw_deal()])]
        args = SimpleNamespace(rank_only=False, no_skyscanner=False)

        fs.run_skyscanner_if_due(cfg, conn, args, [])

        combos = {
            tuple(r[0].split("|")[1:])
            for r in conn.execute("SELECT key FROM skyscanner_attempts")
        }
        # hot tier refreshed the stored winner; exploration filled the rest
        self.assertIn(winner, combos)
        self.assertEqual(len(combos), 4)
        self.assertEqual(spotcheck.call_count, 1)
        selected = spotcheck.call_args[0][2]
        self.assertIn(("RT", *winner), selected)
        self.assertEqual(len(selected), 4)
        # results persisted
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM skyscanner_prices WHERE key LIKE 'v2_2|%'"
            ).fetchone()[0],
            1,
        )
        self.assertIsNotNone(
            conn.execute(
                "SELECT value FROM state WHERE key='skyscanner_last_run_v2_2'"
            ).fetchone()
        )

    @patch("japan_trips.skyscanner._travelpayouts_cheap_pairs", return_value={})
    @patch("japan_trips.skyscanner.skyscanner_spotcheck")
    def test_recent_run_blocks_rescan(self, spotcheck, _tp):
        cfg = self._cfg()
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        conn.execute(
            "INSERT INTO state (key, value) VALUES ('skyscanner_last_run_v2_2', ?)",
            (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),),
        )
        args = SimpleNamespace(rank_only=False, no_skyscanner=False)

        fs.run_skyscanner_if_due(cfg, conn, args, [])

        spotcheck.assert_not_called()

    @patch("japan_trips.skyscanner._travelpayouts_cheap_pairs", return_value={})
    @patch("japan_trips.skyscanner.skyscanner_spotcheck")
    def test_oj_exploration_quota_and_persistence(self, spotcheck, _tp):
        cfg = self._cfg()
        cfg["skyscanner"]["oj_enabled"] = True
        cfg["skyscanner"]["explore_oj_combos"] = 2
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)

        def fake_spotcheck(_cfg, _conn, combos):
            out = []
            for c in combos:
                deal = self._raw_deal()
                if c[0] == "OJ":
                    deal["legs"] = [
                        {
                            "from": c[1],
                            "to": "HND",
                            "stops": 1,
                            "dep": f"{c[5]}T10:00",
                            "dur_min": 1200,
                            "carriers": ["Airline"],
                        },
                        {
                            "from": "KIX",
                            "to": c[4],
                            "stops": 1,
                            "dep": f"{c[6]}T10:00",
                            "dur_min": 1200,
                            "carriers": ["Airline"],
                        },
                    ]
                out.append((*c, 5, [deal]))
            return out

        spotcheck.side_effect = fake_spotcheck
        args = SimpleNamespace(rank_only=False, no_skyscanner=False)

        fs.run_skyscanner_if_due(cfg, conn, args, [])

        selected = spotcheck.call_args[0][2]
        n_oj = sum(1 for c in selected if c[0] == "OJ")
        self.assertEqual(n_oj, 2)
        oj_rows = conn.execute(
            "SELECT key FROM skyscanner_prices WHERE key LIKE 'v2_2|OJ|%'"
        ).fetchall()
        self.assertEqual(len(oj_rows), 2)
        # OJ keys carry all four cities + dates
        for (k,) in oj_rows:
            self.assertEqual(len(k.split("|")), 8)

    @patch("japan_trips.skyscanner._travelpayouts_cheap_pairs", return_value={})
    @patch("japan_trips.skyscanner.skyscanner_spotcheck")
    def test_neighbour_tier_shifts_tagged_rt_combos(self, spotcheck, _tp):
        cfg = self._cfg()
        cfg["skyscanner"]["hot_combos"] = 0
        cfg["skyscanner"]["neighbour_combos"] = 2
        cfg["skyscanner"]["explore_combos"] = 0
        # widen the window so +/-1..3-day shifts have room inside it
        cfg["search"]["date_end"] = "2027-04-10"
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        # stored RT deal at 100 vs Google RT at 500 -> strong gap -> neighbour
        conn.execute(
            """INSERT INTO skyscanner_prices
               (key, origin, dest, d1, d2, total_results, deals_json,
                fetched_at, adults, currency)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                "v2_2|BUD|TYO|2027-03-22|2027-04-03",
                "BUD",
                "TYO",
                "2027-03-22",
                "2027-04-03",
                1,
                json.dumps([{"eur": 100.0, "agents": ["Agent"]}]),
                "2026-09-11T00:00:00Z",
                2,
                "HUF",
            ),
        )
        google_rt = {
            "kind": "RT",
            "out_origin": "BUD",
            "in_city": "TYO",
            "out_city": "TYO",
            "ret_dest": "BUD",
            "d1": "2027-03-22",
            "d2": "2027-04-03",
            "airfare": 500.0,
        }
        spotcheck.side_effect = lambda _c, _n, combos: [
            (*c, 5, [self._raw_deal()]) for c in combos
        ]
        args = SimpleNamespace(rank_only=False, no_skyscanner=False)

        fs.run_skyscanner_if_due(cfg, conn, args, [google_rt])

        selected = spotcheck.call_args[0][2]
        self.assertTrue(selected)
        for c in selected:
            self.assertEqual(c[0], "RT")
            # +/-1..3-day shifts around the stored pair, inside the window
            d1d = fs.date.fromisoformat(c[3])
            d2d = fs.date.fromisoformat(c[4])
            self.assertTrue(
                fs.date.fromisoformat("2027-03-22")
                <= d1d
                < d2d
                <= fs.date.fromisoformat("2027-04-10")
            )


class TooLongTests(unittest.TestCase):
    def _long_itin(self):
        it = detail("BUD -> HND", 35)
        it["price"] = 1400
        it["legs"] = [{"from": "BUD", "to": "HND", "date": "2027-03-22"}]
        return it

    @patch("japan_trips.google.fetch_with_retry")
    def test_too_long_result_is_recorded_as_confirmed(self, fetch):
        cfg = config()
        cfg["search"]["origins"] = ["BUD"]
        cfg["search"]["destinations"] = ["TYO"]
        fetch.return_value = ([self._long_itin()], None, [], object(), "page")
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        args = SimpleNamespace(workers=1, step=0, rank_only=False, force=False, limit=1)

        progress = fs.run_scan(cfg, conn, args, "2026-09-13T00:00:00Z")

        row = conn.execute(
            "SELECT price, fetched_at, detail FROM price_cache"
        ).fetchone()
        self.assertEqual(progress["fail"], 0)
        self.assertEqual(progress["too_long"], 1)
        self.assertIsNone(row[0])
        self.assertIsNotNone(row[1])
        self.assertIn("too_long", row[2])

        # confirmed rows are only TTL-refreshed, not retried every run:
        # the second run only fetches never-seen OW queries; the RT row stays
        fetch.reset_mock()
        fs.run_scan(cfg, conn, args, "2026-09-13T01:00:00Z")
        rt_fetched, rt_detail = conn.execute(
            "SELECT fetched_at, detail FROM price_cache WHERE key LIKE '%|RT|%'"
        ).fetchone()
        self.assertEqual(rt_fetched, row[1])
        self.assertIn("too_long", rt_detail)


class ParserTests(unittest.TestCase):
    def test_unrecognized_rpc_json_is_not_confirmed_empty(self):
        body = '[["wrb.fr","rpc", "{\\"error\\":true}"]]'
        itins, recognized = fs._parse_rpc_itins(body, with_envelope=True)
        self.assertEqual(itins, [])
        self.assertFalse(recognized)

    def test_ds1_payload_with_trailing_metadata_parses(self):
        html = (
            '<html><script id="ds:1" nonce="abc">'
            "AF_initDataCallback({key: 'ds:1', data:[null,null,[],null], "
            "sideFreebird:true, errorHasStatus: true});</script></html>"
        )
        # the old split/rsplit extraction turned the trailing metadata into
        # "Extra data" JSONDecodeErrors on ~11/450 real pages
        itins, suggestions = fs.parse_payload(html)
        self.assertEqual(itins, [])
        self.assertEqual(suggestions, [])

    def test_ds1_short_or_empty_payload_does_not_raise_index_error(self):
        for data_lit in ("[]", "[null,null,[]]", "[null,null,[],[]]"):
            html = (
                '<html><script id="ds:1">'
                f"AF_initDataCallback({{key: 'ds:1', data:{data_lit}}});"
                "</script></html>"
            )
            itins, suggestions = fs.parse_payload(html)
            self.assertEqual(itins, [])
            self.assertEqual(suggestions, [])

    def test_rpc_empty_block_does_not_raise_index_error(self):
        inner = json.dumps([None, None, [[]], [[]]])
        body = json.dumps([["wrb.fr", "rpc", inner]])
        itins, recognized = fs._parse_rpc_itins(body, with_envelope=True)
        self.assertEqual(itins, [])
        self.assertTrue(recognized)

    def test_verification_interstitial_is_classified(self):
        html = (
            "<html><head><title>Verifying...</title>"
            "<style>.x{animation-name:sgsync-verification-fade}</style></head></html>"
        )
        with self.assertRaisesRegex(RuntimeError, "verification"):
            fs.parse_payload(html)


class RenderTests(unittest.TestCase):
    def test_stylesheet_is_external(self):
        self.assertIn('<link rel="stylesheet" href="assets/results.css">', fs.TEMPLATE)
        self.assertNotIn("<style>", fs.TEMPLATE)
        with open("assets/results.css") as f:
            self.assertIn(".cards", f.read())

    def test_table_filters_and_per_bucket_candidates_are_rendered(self):
        cfg = config()
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        rows = {
            ("RT", "BUD", "TYO", "2027-03-22", "2027-04-03"): detail("BUD -> HND"),
            ("RT", "VIE", "TYO", "2027-03-22", "2027-04-03"): detail("VIE -> HND"),
        }
        itins = fs.build_itineraries(cfg, rows)
        fs.label_itins(itins)
        args = SimpleNamespace(top=1)
        progress = {"n": 0, "fail": 0, "empty": 0, "deferred": 0}

        rendered = fs.render_html(
            cfg,
            itins,
            {},
            None,
            "2026-09-13T00:00:00Z",
            conn,
            args,
            progress,
        )

        self.assertIn('id="filter-origin"', rendered)
        self.assertIn('<option selected value="BUD">Budapest (BUD)', rendered)
        self.assertIn('value="VIE">Vienna (VIE)', rendered)
        self.assertIn("<title>Japan Flights</title>", rendered)
        self.assertIn('rel="icon"', rendered)
        self.assertIn("%E2%9C%88%EF%B8%8F", rendered)
        self.assertIn("${esc(name)} ↗", rendered)
        self.assertIn('id="filter-days-min"', rendered)
        self.assertIn('data-origin="BUD" data-days="12"', rendered)
        self.assertIn('data-origin="VIE" data-days="12"', rendered)
        self.assertIn("const TABLE_LIMIT = 1;", rendered)
        # layout: cards on top, then filters directly above the table,
        # then stats section + route chart below the table
        order = [
            rendered.index('class="cards"'),
            rendered.index('class="toolbar"'),
            rendered.index('class="panel table-wrap"'),
            rendered.index('class="insights"'),
        ]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("match-count", rendered)
        self.assertIn("Scan status", rendered)
        self.assertIn('id="c3"', rendered)
        self.assertIn('id="c1"', rendered)
        self.assertIn('id="c2"', rendered)
        self.assertIn("const CAL_DATA =", rendered)
        self.assertIn("const ROUTE_DATA =", rendered)
        self.assertIn("const HIST_DAILY =", rendered)
        self.assertIn('id="cal-origin"', rendered)
        self.assertIn('id="hist-30"', rendered)
        self.assertIn("<details", rendered)
        self.assertNotIn("data-eur-total", rendered.split("</thead>")[0])

    def test_ss_rows_render_source_kind_indicative_and_fare_breakdown(self):
        cfg = config()
        cfg["skyscanner"] = {
            "enabled": True,
            "max_age_hours": 168,
            "indicative_after_hours": 24,
            "eligible_deals": 5,
            "currency": "HUF",
        }
        # ~60h old -> inside the indicative window (24h < age <= max_age 168h)
        fetched = (datetime.now(UTC) - timedelta(hours=60)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        deal = {
            "eur": 300,
            "agents": ["Agent"],
            "self_transfer": True,
            "legs": [
                {
                    "from": "BUD",
                    "to": "HND",
                    "stops": 1,
                    "dep": "2027-03-22T10:00",
                    "arr": "2027-03-23T10:00",
                    "dur_min": 1200,
                    "carriers": ["Scoot"],
                },
                {
                    "from": "HND",
                    "to": "BUD",
                    "stops": 1,
                    "dep": "2027-04-03T10:00",
                    "arr": "2027-04-03T20:00",
                    "dur_min": 1200,
                    "carriers": ["Scoot"],
                },
            ],
        }
        row = ss_row(json.dumps([deal]), fetched)
        itins = fs.build_itineraries(cfg, {}, ss_rows=[row])
        fs.label_itins(itins)
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        args = SimpleNamespace(top=40)
        progress = {"n": 0, "fail": 0, "empty": 0, "deferred": 0}

        rendered = fs.render_html(
            cfg, itins, {}, None, "2026-09-13T00:00:00Z", conn, args, progress
        )

        self.assertIn('data-kind="SS"', rendered)
        self.assertRegex(rendered, r"indicative</b>, checked \d+h ago")
        self.assertIn('value="ota">OTA (Skyscanner)', rendered)
        self.assertIn("Cheapest OTA (Skyscanner)", rendered)
        self.assertIn('id="filter-leg-max"', rendered)
        self.assertIn('value="35"', rendered)
        self.assertIn('id="filter-bags"', rendered)
        self.assertIn('id="filter-transfers"', rendered)
        self.assertNotIn('id="filter-bags" type="checkbox" checked', rendered)
        self.assertNotIn('id="filter-transfers" type="checkbox" checked', rendered)
        self.assertIn("let sortKey = 8, sortAsc = true;", rendered)
        self.assertIn('id="tbl" class="no-bags no-transfers"', rendered)
        self.assertRegex(rendered, r'data-out-dur="20\.0"')
        self.assertRegex(rendered, r'data-ret-dur="20\.0"')
        # Scoot: EUR 45 checked fee per direction, 1 shared bag over 2 adults
        self.assertRegex(rendered, r'data-bag="45\.00"')
        self.assertRegex(rendered, r'data-base-fare="300\.00"')
        self.assertIn(
            '<span data-eur="300">300</span> fare + <span data-eur="45">45</span> bags',
            rendered,
        )
        self.assertIn("Checked bag · Scoot (outbound)", rendered)
        self.assertIn("Checked bag · Scoot (return)", rendered)
        self.assertRegex(rendered, r'data-sort-number="345\.00"')
        self.assertEqual(
            [it["kind"] for it in itins],
            ["SS"],
        )


class DatabaseTests(unittest.TestCase):
    def test_history_key_is_unique_per_run(self):
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        row = ("run", "key", "RT", "label", 1, 2, 3)
        conn.execute("INSERT INTO itinerary_history VALUES (?,?,?,?,?,?,?)", row)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO itinerary_history VALUES (?,?,?,?,?,?,?)", row)

    def test_malformed_stored_skyscanner_data_falls_back_to_google(self):
        cfg = config()
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        conn.execute(
            """INSERT INTO skyscanner_prices
               (key, origin, dest, d1, d2, total_results, deals_json,
                fetched_at, adults, currency)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                "v2_2|BUD|TYO|2027-03-22|2027-04-03",
                "BUD",
                "TYO",
                "2027-03-22",
                "2027-04-03",
                1,
                "not-json",
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                2,
                "HUF",
            ),
        )
        rows = {("RT", "BUD", "TYO", "2027-03-22", "2027-04-03"): detail("BUD -> HND")}

        with self.assertLogs("japan_trips", level="ERROR"):
            result = fs.build_with_optional_skyscanner(cfg, conn, rows)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["kind"], "RT")

    def test_compact_db_strips_ss_links_and_deduplicates_history(self):
        cfg = config()
        cfg["history"]["price_history_days"] = 30
        conn = fs.init_db(":memory:")
        self.addCleanup(conn.close)
        recent = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        old = (datetime.now(UTC) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Legacy v1 rows and current v2 rows
        conn.execute(
            "INSERT INTO price_cache (key, kind, origin, dest, d1, price, fetched_at) "
            "VALUES ('OW|legacy', 'OW', 'BUD', 'TYO', '2027-03-22', 500, ?)",
            (recent,),
        )
        conn.execute(
            "INSERT INTO price_cache (key, kind, origin, dest, d1, price, fetched_at) "
            "VALUES ('v2|OW|cur', 'OW', 'BUD', 'TYO', '2027-03-22', 500, ?)",
            (recent,),
        )
        # Consecutive unchanged prices + old point + legacy key
        conn.executemany(
            "INSERT INTO price_history (key, price, fetched_at) VALUES (?,?,?)",
            [
                ("v2|OW|cur", 500, old),
                ("v2|OW|cur", 500, recent),
                ("v2|OW|cur", 500, recent),
                ("v2|OW|cur", 480, recent),
                ("OW|legacy", 500, recent),
            ],
        )
        # Skyscanner deal with huge unused link field + legacy row
        conn.execute(
            "INSERT INTO skyscanner_prices (key, origin, dest, d1, d2, total_results, "
            "deals_json, fetched_at, adults, currency) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "v2_2|BUD|TYO|2027-03-22|2027-04-03",
                "BUD",
                "TYO",
                "2027-03-22",
                "2027-04-03",
                1,
                json.dumps([{"eur": 500, "link": "https://example.com/" + "x" * 500}]),
                recent,
                2,
                "HUF",
            ),
        )
        conn.execute(
            "INSERT INTO skyscanner_prices (key, origin, dest, d1, d2, total_results, "
            "deals_json, fetched_at, adults, currency) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("BUD|TYO|old", "BUD", "TYO", "2027-03-22", "2027-04-03", 1, "[]", recent, 2, "HUF"),
        )
        conn.commit()

        stats = fs.compact_db(conn, cfg)

        self.assertEqual(stats["ss_links_stripped"], 1)
        self.assertEqual(stats["legacy_deleted"], 3)
        deals = json.loads(
            conn.execute(
                "SELECT deals_json FROM skyscanner_prices WHERE key LIKE 'v2_2|%'"
            ).fetchone()[0]
        )
        self.assertNotIn("link", deals[0])
        hist_prices = [
            r[0]
            for r in conn.execute(
                "SELECT price FROM price_history ORDER BY rowid"
            ).fetchall()
        ]
        # 45-day-old row pruned, consecutive duplicate 500 removed -> [500, 480]
        self.assertEqual(hist_prices, [500.0, 480.0])


if __name__ == "__main__":
    unittest.main()
