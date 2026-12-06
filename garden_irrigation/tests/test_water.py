"""End-to-end HTTP tests for water settlement (用水结算).

Covers scheme enablement bound to existing network outlets, versioned
reading/handover records with optimistic version references, atomic
correction batches, UTC-month coverage and proportional interpolation, the
master-minus-subs per-period dominance rule, exact largest-remainder fen
allocation with the group-lexicographic / garden-last tie break, monthly
billing order and elapsed gate, post-bill corrections producing signed
adjustments, payment arrears guards and credit offset, group-scoped reads,
concurrent acceptance ordering, request-no idempotency and restart
persistence.

Run from the project root::

    python3 -m unittest tests.test_water -v
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

from garden.httpapi import create_server

TOK_ADMIN = "tok-admin-0001"
TOK_A = "tok-team-a-0002"
TOK_B = "tok-team-b-0003"
TOK_C = "tok-team-c-0004"
TOK_WANG = "tok-wang-0005"

# 2026-01-01T00:00:00Z (UTC month boundary) and friends.  The scenario clock
# in this environment is 2026-12, so 2026 months are all in the past.
T0 = 1767225600
DAY = 86400
JAN_START = T0
JAN_END = T0 + 31 * DAY          # 2026-02-01T00:00:00Z
FEB_END = T0 + 59 * DAY          # 2026-03-01T00:00:00Z (2026 is not a leap year)


def rid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class Client:
    def __init__(self, base: str):
        self.base = base

    def request(self, method, path, body=None, token=None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return (resp.status,
                        {k.lower(): v for k, v in resp.headers.items()},
                        json.loads(resp.read().decode("utf-8") or "{}"))
        except urllib.error.HTTPError as exc:
            return (exc.code,
                    {k.lower(): v for k, v in exc.headers.items()},
                    json.loads(exc.read().decode("utf-8") or "{}"))

    def get(self, path, token=TOK_ADMIN):
        return self.request("GET", path, token=token)

    def post(self, path, body, token=TOK_ADMIN):
        return self.request("POST", path, body=body, token=token)


def water_network() -> dict:
    """Source S feeds one critical outlet C and three ordinary outlets."""
    return {
        "nodes": [
            {"node_id": "S", "kind": "source"},
            {"node_id": "C", "kind": "outlet", "critical": True},
            {"node_id": "P-A", "kind": "outlet", "weight": 10},
            {"node_id": "P-B", "kind": "outlet", "weight": 10},
            {"node_id": "P-C", "kind": "outlet", "weight": 10},
        ],
        "pipes": [
            {"a": "S", "b": "C"},
            {"a": "S", "b": "P-A"},
            {"a": "S", "b": "P-B"},
            {"a": "S", "b": "P-C"},
        ],
    }


def default_scheme(price: int = 1, *, subs=None, start_at: int = T0) -> dict:
    """Three sub-meters on P-A/P-B/P-C owned initially by team-a/b/c."""
    if subs is None:
        subs = [
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
            {"meter_id": "M-B", "outlet_id": "P-B", "initial_reading": 0,
             "initial_group_id": "team-b"},
            {"meter_id": "M-C", "outlet_id": "P-C", "initial_reading": 0,
             "initial_group_id": "team-c"},
        ]
    return {
        "request_no": rid("scheme"),
        "start_at": start_at,
        "unit_price_fen": price,
        "master_meter": {"meter_id": "M-TOTAL", "initial_reading": 0},
        "sub_meters": subs,
    }


class WaterHarness:
    def __init__(self, db_path: str | None = None):
        self._tmpdir = None
        if db_path is None:
            self._tmpdir = tempfile.mkdtemp(prefix="garden-water-")
            db_path = os.path.join(self._tmpdir, "garden.db")
        self.db_path = db_path
        self.httpd, self.service = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="water-http", daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.http = Client(self.base)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)

    # -- helpers -----------------------------------------------------------
    def register_network(self, payload=None, request_no=None):
        payload = dict(payload or water_network())
        payload["request_no"] = request_no or rid("net")
        return self.http.post("/api/network", payload)

    def enable(self, scheme=None, request_no=None):
        body = dict(scheme or default_scheme())
        body["request_no"] = request_no or rid("scheme")
        return self.http.post("/api/water/scheme", body)

    def correct(self, readings=None, handovers=None, request_no=None,
                token=TOK_ADMIN):
        body = {"request_no": request_no or rid("wc")}
        if readings is not None:
            body["readings"] = readings
        if handovers is not None:
            body["handovers"] = handovers
        return self.http.post("/api/water/corrections", body, token=token)

    def bill(self, month="2026-01", request_no=None, token=TOK_ADMIN):
        return self.http.post("/api/water/bills", {
            "request_no": request_no or rid("bill"), "month": month}, token=token)

    def pay(self, group_id, amount, request_no=None, token=TOK_ADMIN):
        return self.http.post("/api/water/payments", {
            "request_no": request_no or rid("pay"),
            "group_id": group_id, "amount_fen": amount}, token=token)

    def scheme_get(self, token=TOK_ADMIN):
        return self.http.get("/api/water/scheme", token=token)

    def bill_get(self, bill_no="WB-2026-01", token=TOK_ADMIN):
        return self.http.get(f"/api/water/bills/{bill_no}", token=token)

    def my(self, token=TOK_A):
        return self.http.get("/api/water/my/settlement", token=token)

    def balances(self, token=TOK_ADMIN):
        return self.http.get("/api/water/balances", token=token)

    def adjustment_get(self, no, token=TOK_ADMIN):
        return self.http.get(f"/api/water/adjustments/{no}", token=token)

    def payment_get(self, no, token=TOK_ADMIN):
        return self.http.get(f"/api/water/payments/{no}", token=token)

    def party_amount(self, bill_body, group_id):
        for p in bill_body["bill"]["parties"]:
            if p["party_type"] == "group" and p["group_id"] == group_id:
                return p
        raise KeyError(group_id)

    def balance_of(self, body, group_id):
        for g in body["groups"]:
            if g["group_id"] == group_id:
                return g
        raise KeyError(group_id)


class WaterSchemeTestCase(unittest.TestCase):
    def setUp(self):
        self.h = WaterHarness()

    def tearDown(self):
        self.h.stop()

    def test_scheme_requires_network_and_validates_payload(self):
        h = self.h
        # Sub-meters bind to existing network outlets -> network first.
        st, _, body = h.enable()
        self.assertEqual(st, 409, body)
        self.assertEqual(body["error"]["code"], "network_not_registered")

        self.assertEqual(h.register_network()[0], 201)

        # start_at must be a UTC month boundary.
        bad = default_scheme(start_at=T0 + 1)
        st, _, body = h.enable(bad, request_no="scheme-bad-start")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "invalid_start_at")

        # Unit price must be a positive integer of fen.
        bad = default_scheme(price=0)
        st, _, body = h.enable(bad, request_no="scheme-price-zero")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "invalid_integer")
        bad = default_scheme(price=3.5)
        bad["unit_price_fen"] = 3.5
        st, _, body = h.enable(bad, request_no="scheme-price-float")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "invalid_integer")

        # Unknown outlet.
        bad = default_scheme(subs=[{
            "meter_id": "M-X", "outlet_id": "NOPE",
            "initial_reading": 0, "initial_group_id": "team-a"}])
        st, _, body = h.enable(bad, request_no="scheme-bad-outlet")
        self.assertEqual(st, 404)
        self.assertEqual(body["error"]["code"], "outlet_not_found")

        # Binding a non-outlet node (the source S).
        bad = default_scheme(subs=[{
            "meter_id": "M-X", "outlet_id": "S",
            "initial_reading": 0, "initial_group_id": "team-a"}])
        st, _, body = h.enable(bad, request_no="scheme-source-outlet")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "outlet_must_be_water_point")

        # Two sub-meters on the same outlet.
        bad = default_scheme(subs=[
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
            {"meter_id": "M-A2", "outlet_id": "P-A", "initial_reading": 1,
             "initial_group_id": "team-b"}])
        st, _, body = h.enable(bad, request_no="scheme-dup-outlet")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "duplicate_outlet_binding")

        # Unknown paying group.
        bad = default_scheme(subs=[{
            "meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
            "initial_group_id": "team-ghost"}])
        st, _, body = h.enable(bad, request_no="scheme-bad-group")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "unknown_group")

        # Duplicate meter id against the master.
        bad = default_scheme()
        bad["master_meter"] = {"meter_id": "M-A", "initial_reading": 0}
        st, _, body = h.enable(bad, request_no="scheme-dup-meter")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "duplicate_meter_id")

        # Happy path.
        st, _, body = h.enable(request_no="scheme-ok")
        self.assertEqual(st, 201, body)
        meters = {m["meter_id"]: m for m in body["scheme"]["meters"]}
        self.assertEqual(set(meters), {"M-TOTAL", "M-A", "M-B", "M-C"})
        master = meters["M-TOTAL"]
        self.assertEqual(master["meter_role"], "master")
        self.assertIsNone(master["outlet_id"])
        init = master["current_readings"][0]
        self.assertEqual((init["version"], init["at"], init["reading"],
                          init["kind"]), (1, T0, 0, "initial"))
        ma = meters["M-A"]
        self.assertEqual(ma["outlet_id"], "P-A")
        self.assertEqual(ma["initial_group_id"], "team-a")
        self.assertEqual(ma["current_readings"][0]["at"], T0)

        # One scheme per database.
        st, _, body = h.enable(request_no="scheme-second")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "water_scheme_exists")

        # Scheme is admin-only; groups use their own settlement view.
        st, _, _ = h.scheme_get(token=TOK_A)
        self.assertEqual(st, 403)
        st, _, body = h.scheme_get()
        self.assertEqual(st, 200)
        self.assertEqual(len(body["meters"]), 4)


class WaterBillingRulesTestCase(unittest.TestCase):
    def setUp(self):
        self.h = WaterHarness()
        self.assertEqual(self.h.register_network()[0], 201)
        self.assertEqual(self.h.enable(request_no="scheme-1")[0], 201)

    def tearDown(self):
        self.h.stop()

    def _jan_end_readings(self, master=10000, a=4000, b=3000, c=2000,
                          request_no="read-jan-end"):
        return self.h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": master},
            {"meter_id": "M-A", "at": JAN_END, "reading": a},
            {"meter_id": "M-B", "at": JAN_END, "reading": b},
            {"meter_id": "M-C", "at": JAN_END, "reading": c},
        ], request_no=request_no)

    def test_coverage_order_duplicate_and_elapsed_gates(self):
        h = self.h
        # No readings cover January -> rejected with coverage details.
        st, _, body = h.bill("2026-01", request_no="bill-jan-empty")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "month_reading_coverage_incomplete")
        self.assertEqual(body["error"]["details"]["meter_id"], "M-TOTAL")

        # Full coverage at the month boundary -> billed.
        self.assertEqual(self._jan_end_readings()[0], 201)
        st, _, body = h.bill("2026-01", request_no="bill-jan-ok")
        self.assertEqual(st, 201, body)
        self.assertEqual(body["bill"]["bill_no"], "WB-2026-01")
        self.assertEqual(body["bill"]["period_start"], T0)
        self.assertEqual(body["bill"]["period_end"], JAN_END)

        # Duplicate month.
        st, _, body = h.bill("2026-01", request_no="bill-jan-dup")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "bill_already_issued")

        # Order: cannot skip to March before February.
        st, _, body = h.bill("2026-03", request_no="bill-mar-gap")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "bill_order_gap")
        self.assertEqual(body["error"]["details"]["required_previous_month"],
                         "2026-02")

        # The current UTC month is not elapsed yet (dynamic scheme so the
        # order gate does not interfere).
        now_dt = datetime.now(timezone.utc)
        current_month = f"{now_dt.year:04d}-{now_dt.month:02d}"
        month_start = int(datetime(now_dt.year, now_dt.month, 1,
                                   tzinfo=timezone.utc).timestamp())
        h2 = WaterHarness()
        try:
            self.assertEqual(h2.register_network()[0], 201)
            st, _, body = h2.enable(default_scheme(start_at=month_start),
                                     request_no="scheme-current")
            self.assertEqual(st, 201, body)
            st, _, body = h2.bill(current_month, request_no="bill-current")
            self.assertEqual(st, 409)
            self.assertEqual(body["error"]["code"], "month_not_elapsed")
        finally:
            h2.stop()

    def test_clean_allocation_and_handover_split(self):
        h = self.h
        # Rebuild with a single sub-meter M-A on P-A; the handover moves
        # responsibility from team-a to team-b mid-month (team-b need not
        # own a meter itself).
        h.stop()
        h = WaterHarness()
        self.h = h
        self.assertEqual(h.register_network()[0], 201)
        scheme = default_scheme(subs=[
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
        ])
        self.assertEqual(h.enable(scheme, request_no="scheme-two")[0], 201)

        handover_at = T0 + 10 * DAY
        st, _, body = h.correct(
            readings=[
                {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 5000},
                {"meter_id": "M-A", "at": handover_at, "reading": 1000},
                {"meter_id": "M-A", "at": JAN_END, "reading": 4000},
            ],
            handovers=[
                {"meter_id": "M-A", "at": handover_at, "group_id": "team-b"},
            ],
            request_no="wc-handover-clean",
        )
        self.assertEqual(st, 201, body)

        st, _, body = h.bill("2026-01", request_no="bill-handover")
        self.assertEqual(st, 201, body)
        bill = body["bill"]
        amounts = {
            (p["party_type"], p["group_id"]): p["amount_fen"]
            for p in bill["parties"]
        }
        # team-a holds [T0, day10) -> exactly 1000 L; team-b holds
        # [day10, Feb1) -> 4000-1000 = 3000 L; garden residual 5000-4000=1000.
        self.assertEqual(amounts[("group", "team-a")], 1000)
        self.assertEqual(amounts[("group", "team-b")], 3000)
        self.assertEqual(amounts[("garden", None)], 1000)
        self.assertEqual(bill["master_fee_floor_fen"], 5000)
        self.assertEqual(bill["allocated_total_fen"], 5000)

        seg_groups = [(s["group_id"], s["start_at"], s["end_at"],
                       s["usage_liters"]["numerator"])
                      for s in bill["snapshot"]["segments"]]
        self.assertIn(("team-a", T0, handover_at, 1000), seg_groups)
        self.assertIn(("team-b", handover_at, JAN_END, 3000), seg_groups)
        # The bill snapshot records the exact handover version used (v1).
        ho_snap = bill["snapshot"]["handovers_used"]
        self.assertEqual(len(ho_snap), 1)
        self.assertEqual((ho_snap[0]["group_id"], ho_snap[0]["version"]),
                         ("team-b", 1))

        # Group-scoped bill view: team-a sees only its own line/segments.
        st, _, body_a = h.bill_get(token=TOK_A)
        self.assertEqual(st, 200, body_a)
        self.assertEqual(body_a["bill"]["my_line"]["amount_fen"], 1000)
        self.assertEqual(len(body_a["bill"]["my_segments"]), 1)
        self.assertNotIn("parties", body_a["bill"])
        # team-c has no line in this bill -> forbidden.
        st, _, _ = h.bill_get(token=TOK_C)
        self.assertEqual(st, 403)
        # team-b's settlement view carries its 3000.
        st, _, my_b = h.my(token=TOK_B)
        self.assertEqual(st, 200)
        self.assertEqual(my_b["bills"][0]["my_amount_fen"], 3000)

    def test_largest_remainder_and_tie_break_order(self):
        h = self.h
        # The class fixture enabled price=1; this rounding case needs p=3 and
        # a carefully tuned geometry, so use a fresh harness/scheme.
        h.stop()
        h = WaterHarness()
        self.h = h
        self.assertEqual(h.register_network()[0], 201)
        self.assertEqual(h.enable(default_scheme(price=3),
                                 request_no="scheme-round")[0], 201)
        # p=3 fen/L; geometry tuned so every party has exact fee x.5 fen
        # and the per-period dominance check still holds cell by cell.
        d30 = T0 + 30 * DAY
        d32 = T0 + 32 * DAY
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": d30, "reading": 700},
            {"meter_id": "M-TOTAL", "at": d32, "reading": 704},
            {"meter_id": "M-A", "at": d30, "reading": 100},
            {"meter_id": "M-A", "at": d32, "reading": 101},
            {"meter_id": "M-B", "at": d30, "reading": 200},
            {"meter_id": "M-B", "at": d32, "reading": 201},
            {"meter_id": "M-C", "at": d30, "reading": 300},
            {"meter_id": "M-C", "at": d32, "reading": 301},
        ], request_no="wc-rounding-setup")
        self.assertEqual(st, 201, body)

        st, _, body = h.bill("2026-01", request_no="bill-rounding")
        self.assertEqual(st, 201, body)
        by_group = {p["group_id"]: p for p in body["bill"]["parties"]
                    if p["party_type"] == "group"}
        garden = next(p for p in body["bill"]["parties"]
                      if p["party_type"] == "garden")
        # All four exact fees end in 1/2 fen; gap = 2 cents; tie order
        # team-a < team-b < team-c < garden -> the two extra cents go to
        # team-a and team-b only.
        self.assertEqual(by_group["team-a"]["base_fen"], 301)
        self.assertEqual(by_group["team-a"]["remainder_fen"],
                         {"numerator": 1, "denominator": 2})
        self.assertEqual((by_group["team-a"]["bonus_fen"],
                          by_group["team-a"]["amount_fen"]), (1, 302))
        self.assertEqual((by_group["team-b"]["bonus_fen"],
                          by_group["team-b"]["amount_fen"]), (1, 602))
        self.assertEqual((by_group["team-c"]["bonus_fen"],
                          by_group["team-c"]["amount_fen"]), (0, 901))
        self.assertEqual((garden["bonus_fen"], garden["amount_fen"]), (0, 301))
        total = sum(p["amount_fen"] for p in body["bill"]["parties"])
        self.assertEqual(total, 2106)
        self.assertEqual(body["bill"]["master_fee_floor_fen"], 2106)

    def test_per_period_sub_exceeds_master_rejects_even_with_monthly_surplus(self):
        h = self.h
        h.stop()
        h = WaterHarness()
        self.h = h
        self.assertEqual(h.register_network()[0], 201)
        scheme = default_scheme(subs=[
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
            {"meter_id": "M-B", "outlet_id": "P-B", "initial_reading": 0,
             "initial_group_id": "team-b"},
        ])
        self.assertEqual(h.enable(scheme, request_no="scheme-period")[0], 201)

        d10, d20 = T0 + 10 * DAY, T0 + 20 * DAY
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": d10, "reading": 800},
            {"meter_id": "M-TOTAL", "at": d20, "reading": 1000},
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 1200},
            {"meter_id": "M-A", "at": d10, "reading": 100},
            {"meter_id": "M-A", "at": d20, "reading": 700},
            {"meter_id": "M-A", "at": JAN_END, "reading": 700},
            {"meter_id": "M-B", "at": d10, "reading": 0},
            {"meter_id": "M-B", "at": d20, "reading": 300},
            {"meter_id": "M-B", "at": JAN_END, "reading": 300},
        ], request_no="wc-period-violation")
        self.assertEqual(st, 201, body)

        st, _, body = h.bill("2026-01", request_no="bill-period-violation")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "sub_meter_exceeds_master_in_period")
        details = body["error"]["details"]
        self.assertEqual((details["start_at"], details["end_at"]),
                         (d10, d20))
        self.assertEqual(details["master_usage_liters"],
                         {"numerator": 200, "denominator": 1})
        self.assertEqual(details["sub_total_usage_liters"],
                         {"numerator": 900, "denominator": 1})
        self.assertEqual(details["excess_liters"],
                         {"numerator": 700, "denominator": 1})
        # Monthly totals actually leave a 200 L garden surplus
        # (master 1200 - subs 1000), yet the bill is refused.
        st, _, bills = h.http.get("/api/water/bills")
        self.assertEqual(st, 200)
        self.assertEqual(bills["bills"], [])


class CorrectionAndPaymentTestCase(unittest.TestCase):
    def setUp(self):
        self.h = WaterHarness()
        self.assertEqual(self.h.register_network()[0], 201)
        self.assertEqual(self.h.enable(request_no="scheme-1")[0], 201)
        self.assertEqual(self.h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 10000},
            {"meter_id": "M-A", "at": JAN_END, "reading": 4000},
            {"meter_id": "M-B", "at": JAN_END, "reading": 3000},
            {"meter_id": "M-C", "at": JAN_END, "reading": 2000},
        ], request_no="read-jan-init")[0], 201)
        self.assertEqual(self.h.bill("2026-01", request_no="bill-jan-init")[0],
                         201)

    def tearDown(self):
        self.h.stop()

    def test_version_references_atomicity_and_replay(self):
        # Version mechanics are best exercised without an existing bill:
        # the post-bill recompute rule is covered separately.
        self.h.stop()
        h = WaterHarness()
        self.h = h
        self.assertEqual(h.register_network()[0], 201)
        self.assertEqual(h.enable(request_no="scheme-ver")[0], 201)
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 10000},
            {"meter_id": "M-A", "at": JAN_END, "reading": 4000},
            {"meter_id": "M-B", "at": JAN_END, "reading": 3000},
            {"meter_id": "M-C", "at": JAN_END, "reading": 2000},
        ], request_no="wc-base")
        self.assertEqual(st, 201, body)

        # A new reading at a fresh time is version 1.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-A", "at": T0 + 5 * DAY, "reading": 1200},
        ], request_no="wc-new-slot")
        self.assertEqual(st, 201, body)
        scheme = h.scheme_get()[2]
        ma = next(m for m in scheme["meters"] if m["meter_id"] == "M-A")
        slot = next(r for r in ma["current_readings"]
                    if r["at"] == T0 + 5 * DAY)
        self.assertEqual((slot["version"], slot["reading"]), (1, 1200))

        # Wrong expected version -> rejected and nothing changes.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 9999,
             "expected_version": 5},
        ], request_no="wc-bad-version")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "expected_version_mismatch")
        self.assertEqual(body["error"]["details"]["actual_version"], 1)
        scheme = h.scheme_get()[2]
        mt = next(m for m in scheme["meters"] if m["meter_id"] == "M-TOTAL")
        jan = next(r for r in mt["current_readings"] if r["at"] == JAN_END)
        self.assertEqual((jan["version"], jan["reading"]), (1, 10000))

        # Correcting an existing slot without any reference is refused.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-A", "at": JAN_END, "reading": 3999},
        ], request_no="wc-no-ref")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "correction_reference_required")

        # Whole-batch atomicity: one valid new slot + one bad reference.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-B", "at": T0 + 6 * DAY, "reading": 500},
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 1,
             "expected_version": 99},
        ], request_no="wc-atomic-fail")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "expected_version_mismatch")
        scheme = h.scheme_get()[2]
        mb = next(m for m in scheme["meters"] if m["meter_id"] == "M-B")
        self.assertFalse(
            any(r["at"] == T0 + 6 * DAY for r in mb["current_readings"]))

        # Duplicate target slot inside one request.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-A", "at": T0 + 7 * DAY, "reading": 1},
            {"meter_id": "M-A", "at": T0 + 7 * DAY, "reading": 2},
        ], request_no="wc-dup-in-request")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"],
                         "duplicate_reading_slot_in_request")

        # A correction that breaks cumulative monotonicity is rejected.
        # M-A already has 1200 L at T0+5d, so dropping the month-end value
        # from 4000 to 1000 makes the series decrease.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-A", "at": JAN_END, "reading": 1000,
             "expected_version": 1},
        ], request_no="wc-decrease")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "reading_cumulative_decreases")
        scheme = h.scheme_get()[2]
        ma = next(m for m in scheme["meters"] if m["meter_id"] == "M-A")
        jan_a = next(r for r in ma["current_readings"] if r["at"] == JAN_END)
        self.assertEqual((jan_a["version"], jan_a["reading"]), (1, 4000))

        # Valid correction with the current version appends version 2.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-A", "at": JAN_END, "reading": 3500,
             "expected_version": 1},
        ], request_no="wc-correct-a")
        self.assertEqual(st, 201, body)
        scheme = h.scheme_get()[2]
        ma = next(m for m in scheme["meters"] if m["meter_id"] == "M-A")
        jan_a = next(r for r in ma["current_readings"] if r["at"] == JAN_END)
        self.assertEqual((jan_a["version"], jan_a["reading"],
                          jan_a["kind"]), (2, 3500, "correct"))

        # Same request number + same content replays the original receipt
        # and does not create version 3.
        st, headers, body2 = h.http.post("/api/water/corrections", {
            "request_no": "wc-correct-a",
            "readings": [
                {"meter_id": "M-A", "at": JAN_END, "reading": 3500,
                 "expected_version": 1}],
        })
        self.assertEqual(st, 201)
        self.assertEqual(headers.get("x-idempotent-replay"), "true")
        scheme = h.scheme_get()[2]
        ma = next(m for m in scheme["meters"] if m["meter_id"] == "M-A")
        jan_a = next(r for r in ma["current_readings"] if r["at"] == JAN_END)
        self.assertEqual(jan_a["version"], 2)

    def test_correction_after_bill_emits_adjustment_and_credit_offsets_future(self):
        h = self.h
        # team-a pays its full original January charge (4000 fen).
        st, _, body = h.pay("team-a", 4000, request_no="pay-a-jan-full")
        self.assertEqual(st, 201, body)
        self.assertEqual(body["balance"]["balance_fen"], 0)
        # No arrears -> another payment is refused.
        st, _, body = h.pay("team-a", 1, request_no="pay-a-now-arrears")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "payment_exceeds_arrears")

        # Late correction: M-A January end reading 4000 -> 3000.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-A", "at": JAN_END, "reading": 3000,
             "expected_version": 1},
        ], request_no="wc-late-a-down")
        self.assertEqual(st, 201, body)
        # One adjustment document for WB-2026-01 with two non-zero lines
        # (team-a -1000, garden +1000); team-b/team-c unchanged.
        self.assertEqual(body["adjustment_count"], 1)
        adj_no = body["adjustments"][0]["adjustment_no"]
        # The adjustment document covers WB-2026-01 and carries signed deltas.
        st, _, adj_body = h.adjustment_get(adj_no)
        self.assertEqual(st, 200, adj_body)
        adj = adj_body["adjustment"]
        self.assertEqual(adj["bill_no"], "WB-2026-01")
        deltas = {(l["party_type"], l["group_id"]): l["delta_fen"]
                  for l in adj["lines"]}
        self.assertEqual(deltas[("group", "team-a")], -1000)
        self.assertEqual(deltas[("garden", None)], 1000)
        my_a = next(l for l in adj["lines"]
                    if l["group_id"] == "team-a")
        self.assertEqual((my_a["previous_net_fen"],
                          my_a["recomputed_amount_fen"]), (4000, 3000))
        # Recomputed snapshot references reading version 2 for M-A.
        used = {u["meter_id"]: u["records"]
                for u in adj["recomputed"]["readings_used"]}
        jan_a = next(r for r in used["M-A"] if r["at"] == JAN_END)
        self.assertEqual((jan_a["version"], jan_a["reading"]), (2, 3000))

        # Original bill stays immutable at 4000 for team-a with v1 snapshot.
        st, _, bill_body = h.bill_get()
        self.assertEqual(st, 200)
        self.assertEqual(h.party_amount(bill_body, "team-a")["amount_fen"],
                         4000)
        orig_used = {u["meter_id"]: u["records"]
                     for u in bill_body["bill"]["snapshot"]["readings_used"]}
        orig_a = next(r for r in orig_used["M-A"] if r["at"] == JAN_END)
        self.assertEqual((orig_a["version"], orig_a["reading"]), (1, 4000))

        # Balances after the adjustment: team-a has 1000 fen credit.
        st, _, bal = h.balances()
        a_bal = h.balance_of(bal, "team-a")
        self.assertEqual((a_bal["charged_fen"], a_bal["adjustment_net_fen"],
                          a_bal["paid_fen"], a_bal["balance_fen"]),
                         (4000, -1000, 4000, -1000))
        self.assertEqual(a_bal["credit_fen"], 1000)
        self.assertEqual(a_bal["arrears_fen"], 0)
        b_bal = h.balance_of(bal, "team-b")
        self.assertEqual(b_bal["balance_fen"], 3000)

        # Group self view sees original bill, adjustment and payment.
        st, _, my = h.my(token=TOK_A)
        self.assertEqual(st, 200)
        self.assertEqual(my["balance"]["credit_fen"], 1000)
        self.assertEqual([b["bill_no"] for b in my["bills"]], ["WB-2026-01"])
        self.assertEqual(my["bills"][0]["my_amount_fen"], 4000)
        self.assertEqual(my["adjustments"][0]["delta_fen"], -1000)
        self.assertEqual(len(my["payments"]), 1)
        pay_no = my["payments"][0]["payment_no"]
        st, _, pay_body = h.payment_get(pay_no, token=TOK_A)
        self.assertEqual(st, 200)
        self.assertEqual(pay_body["payment"]["amount_fen"], 4000)

        # February readings (at the March 1 boundary) and bill.
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": FEB_END, "reading": 13000},
            {"meter_id": "M-A", "at": FEB_END, "reading": 4600},
            {"meter_id": "M-B", "at": FEB_END, "reading": 3600},
            {"meter_id": "M-C", "at": FEB_END, "reading": 2400},
        ], request_no="read-feb")
        self.assertEqual(st, 201, body)
        st, _, body = h.bill("2026-02", request_no="bill-feb")
        self.assertEqual(st, 201, body)
        feb = body["bill"]
        self.assertEqual(h.party_amount(body, "team-a")["amount_fen"], 1600)
        self.assertEqual(h.party_amount(body, "team-b")["amount_fen"], 600)
        self.assertEqual(h.party_amount(body, "team-c")["amount_fen"], 400)
        self.assertEqual(next(p for p in feb["parties"]
                             if p["party_type"] == "garden")["amount_fen"], 400)

        # The 1000 credit offsets part of February: team-a now owes 600.
        st, _, bal = h.balances()
        a_bal = h.balance_of(bal, "team-a")
        self.assertEqual(a_bal["balance_fen"], 600)
        self.assertEqual(a_bal["arrears_fen"], 600)
        st, _, body = h.pay("team-a", 600, request_no="pay-a-feb-net")
        self.assertEqual(st, 201, body)
        self.assertEqual(body["balance"]["balance_fen"], 0)
        st, _, body = h.pay("team-a", 1, request_no="pay-a-over")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "payment_exceeds_arrears")

    def test_correction_breaking_a_billed_month_rejects_whole_batch(self):
        h = self.h
        st, _, adj_list = h.http.get("/api/water/adjustments")
        self.assertEqual(st, 200)
        self.assertEqual(adj_list["adjustments"], [])
        scheme = h.scheme_get()[2]
        mt = next(m for m in scheme["meters"] if m["meter_id"] == "M-TOTAL")
        jan_master = next(r for r in mt["current_readings"]
                          if r["at"] == JAN_END)
        self.assertEqual((jan_master["version"], jan_master["reading"]),
                         (1, 10000))

        # Lower the master January end reading below the sub total (9000).
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 8000,
             "expected_version": 1},
        ], request_no="wc-break-jan")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "correction_breaks_billed_month")
        self.assertEqual(body["error"]["details"]["month"], "2026-01")
        self.assertEqual(body["error"]["details"]["reason_code"],
                         "sub_meter_exceeds_master_in_period")

        # Whole batch rolled back: reading untouched, no adjustment, bill
        # still the original.
        scheme = h.scheme_get()[2]
        mt = next(m for m in scheme["meters"] if m["meter_id"] == "M-TOTAL")
        jan_master = next(r for r in mt["current_readings"]
                          if r["at"] == JAN_END)
        self.assertEqual((jan_master["version"], jan_master["reading"]),
                         (1, 10000))
        st, _, adj_list = h.http.get("/api/water/adjustments")
        self.assertEqual(adj_list["adjustments"], [])
        st, _, bill_body = h.bill_get()
        self.assertEqual(st, 200)
        self.assertEqual(h.party_amount(bill_body, "team-a")["amount_fen"],
                         4000)

        # The rejected verdict is itself an idempotent receipt: same request
        # number + same content replays the 409.
        st, headers, replay = h.http.post("/api/water/corrections", {
            "request_no": "wc-break-jan",
            "readings": [
                {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 8000,
                 "expected_version": 1}],
        })
        self.assertEqual(st, 409)
        self.assertEqual(headers.get("x-idempotent-replay"), "true")
        self.assertEqual(replay["error"]["code"],
                         "correction_breaks_billed_month")

    def test_handover_correction_after_bill_moves_responsibility(self):
        h = self.h
        h.stop()
        h = WaterHarness()
        self.h = h
        self.assertEqual(h.register_network()[0], 201)
        scheme = default_scheme(subs=[
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
        ])
        self.assertEqual(h.enable(scheme, request_no="scheme-ho")[0], 201)
        ho_at = T0 + 10 * DAY
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 5000},
            {"meter_id": "M-A", "at": ho_at, "reading": 1000},
            {"meter_id": "M-A", "at": JAN_END, "reading": 4000},
        ], handovers=[
            {"meter_id": "M-A", "at": ho_at, "group_id": "team-b"},
        ], request_no="wc-ho-v1")
        self.assertEqual(st, 201, body)
        st, _, body = h.bill("2026-01", request_no="bill-ho")
        self.assertEqual(st, 201, body)
        orig_ho = body["bill"]["snapshot"]["handovers_used"][0]
        self.assertEqual((orig_ho["group_id"], orig_ho["version"]),
                         ("team-b", 1))

        # Correct the handover to team-c, referencing current version 1.
        st, _, body = h.correct(handovers=[
            {"meter_id": "M-A", "at": ho_at, "group_id": "team-c",
             "expected_version": 1},
        ], request_no="wc-ho-correct")
        self.assertEqual(st, 201, body)
        self.assertEqual(len(body["adjustments"]), 1)
        adj_no = body["adjustments"][0]["adjustment_no"]
        st, _, adj = h.adjustment_get(adj_no)
        lines = {(l["group_id"]): l["delta_fen"]
                 for l in adj["adjustment"]["lines"]
                 if l["party_type"] == "group"}
        self.assertEqual(lines, {"team-b": -3000, "team-c": 3000})
        new_ho = adj["adjustment"]["recomputed"]["handovers_used"][0]
        self.assertEqual((new_ho["group_id"], new_ho["version"]),
                         ("team-c", 2))
        self.assertNotEqual(new_ho["record_id"], orig_ho["record_id"])

        st, _, bal = h.balances()
        by_g = {g["group_id"]: g for g in bal["groups"]}
        self.assertEqual(by_g["team-b"]["balance_fen"], 0)   # 3000 - 3000
        self.assertEqual(by_g["team-c"]["arrears_fen"], 3000)
        self.assertEqual(by_g["team-a"]["balance_fen"], 1000)


class GroupScopedAccessTestCase(unittest.TestCase):
    def setUp(self):
        self.h = WaterHarness()
        self.assertEqual(self.h.register_network()[0], 201)
        scheme = default_scheme(price=1, subs=[
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
            {"meter_id": "M-B", "outlet_id": "P-B", "initial_reading": 0,
             "initial_group_id": "team-b"},
        ])
        self.assertEqual(self.h.enable(scheme, request_no="scheme-scope")[0],
                         201)
        self.assertEqual(self.h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 3000},
            {"meter_id": "M-A", "at": JAN_END, "reading": 1000},
            {"meter_id": "M-B", "at": JAN_END, "reading": 1000},
        ], request_no="read-scope")[0], 201)
        self.assertEqual(self.h.bill("2026-01", request_no="bill-scope")[0],
                         201)
        self.assertEqual(self.h.pay("team-a", 1000,
                                    request_no="pay-scope-a")[0], 201)
        self.assertEqual(self.h.pay("team-b", 500,
                                   request_no="pay-scope-b")[0], 201)

    def tearDown(self):
        self.h.stop()

    def test_groups_see_only_their_own_data_and_writes_are_admin_only(self):
        h = self.h
        st, _, my_a = h.my(token=TOK_A)
        self.assertEqual(st, 200)
        self.assertEqual(my_a["group_id"], "team-a")
        self.assertEqual(my_a["balance"]["balance_fen"], 0)
        self.assertEqual(len(my_a["bills"]), 1)
        self.assertEqual(my_a["bills"][0]["my_amount_fen"], 1000)
        self.assertEqual(len(my_a["payments"]), 1)
        pay_a_no = my_a["payments"][0]["payment_no"]

        st, _, my_b = h.my(token=TOK_B)
        self.assertEqual(my_b["balance"]["balance_fen"], 500)  # 1000 - 500
        self.assertEqual(my_b["balance"]["arrears_fen"], 500)
        pay_b_no = my_b["payments"][0]["payment_no"]

        # List endpoints are scoped too.
        st, _, bills_a = h.http.get("/api/water/bills", token=TOK_A)
        self.assertEqual(st, 200)
        self.assertEqual([b["bill_no"] for b in bills_a["bills"]],
                         ["WB-2026-01"])
        st, _, pays_a = h.http.get("/api/water/payments", token=TOK_A)
        self.assertEqual([p["group_id"] for p in pays_a["payments"]],
                         ["team-a"])
        # A group cannot pass ?group_id= to read another group.
        st, _, pays = h.http.get("/api/water/payments?group_id=team-b",
                                 token=TOK_A)
        self.assertEqual([p["group_id"] for p in pays["payments"]],
                         ["team-a"])

        # Detail payment cross-access forbidden.
        st, _, _ = h.payment_get(pay_b_no, token=TOK_A)
        self.assertEqual(st, 403)
        st, _, body = h.payment_get(pay_a_no, token=TOK_A)
        self.assertEqual(st, 200)
        self.assertEqual(body["payment"]["group_id"], "team-a")

        # Admin-only views and writes for group identities.
        for path in ("/api/water/scheme", "/api/water/balances"):
            st, _, _ = h.http.get(path, token=TOK_A)
            self.assertEqual(st, 403, path)
        for path, body in (
            ("/api/water/scheme", default_scheme()),
            ("/api/water/corrections", {"request_no": rid("x")}),
            ("/api/water/bills", {"request_no": rid("x"), "month": "2026-01"}),
            ("/api/water/payments", {"request_no": rid("x"),
                                     "group_id": "team-a", "amount_fen": 1}),
        ):
            st, _, _ = h.http.post(path, body, token=TOK_A)
            self.assertEqual(st, 403, path)

        # Applicant identities and anonymous callers are excluded.
        st, _, _ = h.my(token=TOK_WANG)
        self.assertEqual(st, 403)
        st, _, _ = h.http.get("/api/water/bills", token=TOK_WANG)
        self.assertEqual(st, 403)
        st, _, _ = h.http.get("/api/water/scheme", token=TOK_WANG)
        self.assertEqual(st, 403)
        st, _, _ = h.http.get("/api/water/bills", token=None)  # no token -> 401
        self.assertEqual(st, 401)


class WaterConcurrencyTestCase(unittest.TestCase):
    def setUp(self):
        self.h = WaterHarness()
        self.assertEqual(self.h.register_network()[0], 201)
        # One sub-meter owned by team-a keeps the arrears math single-party.
        scheme = default_scheme(subs=[
            {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
             "initial_group_id": "team-a"},
        ])
        self.assertEqual(self.h.enable(scheme, request_no="scheme-conc")[0],
                         201)
        self.assertEqual(self.h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 2000},
            {"meter_id": "M-A", "at": JAN_END, "reading": 1000},
        ], request_no="read-conc")[0], 201)
        self.assertEqual(self.h.bill("2026-01", request_no="bill-conc-setup")[0],
                         201)

    def tearDown(self):
        self.h.stop()

    def test_concurrent_payments_linearize_against_arrears(self):
        h = self.h
        # team-a owes exactly 1000 fen on WB-2026-01.
        st, _, bal = h.balances()
        self.assertEqual(h.balance_of(bal, "team-a")["arrears_fen"], 1000)

        n = 8
        barrier = threading.Barrier(n)
        results: list[tuple[int, str]] = []
        lock = threading.Lock()

        def pay_once(idx: int):
            barrier.wait()
            st, _, body = h.pay("team-a", 150,
                                request_no=f"conc-pay-{uuid.uuid4().hex[:8]}-{idx}")
            with lock:
                results.append((st, body.get("error", {}).get("code", "ok")))

        threads = [threading.Thread(target=pay_once, args=(i,))
                   for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())

        accepted = [r for r in results if r[0] == 201]
        rejected = [r for r in results if r[0] == 409]
        # 6 * 150 = 900 <= 1000; the 7th would exceed the remaining 100.
        self.assertEqual(len(accepted), 6, results)
        self.assertEqual(len(rejected), 2, results)
        self.assertTrue(all(code == "payment_exceeds_arrears"
                            for _st, code in rejected))

        st, _, bal = h.balances()
        a = h.balance_of(bal, "team-a")
        self.assertEqual(a["paid_fen"], 900)
        self.assertEqual(a["balance_fen"], 100)
        self.assertEqual(a["arrears_fen"], 100)
        st, _, pays = h.http.get("/api/water/payments")
        self.assertEqual(len(pays["payments"]), 6)

    def test_concurrent_same_month_bill_has_one_winner(self):
        h = self.h
        # February coverage (January bill already exists).
        st, _, body = h.correct(readings=[
            {"meter_id": "M-TOTAL", "at": FEB_END, "reading": 4000},
            {"meter_id": "M-A", "at": FEB_END, "reading": 2000},
        ], request_no="read-feb-conc")
        self.assertEqual(st, 201, body)
        n = 3
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()

        def bill_once(idx):
            barrier.wait()
            st, _, b = h.bill("2026-02",
                              request_no=f"conc-bill-{uuid.uuid4().hex[:8]}-{idx}")
            with lock:
                results.append((st, b.get("error", {}).get("code", "ok")))

        threads = [threading.Thread(target=bill_once, args=(i,))
                   for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        winners = [r for r in results if r[0] == 201]
        dupes = [r for r in results if r[0] == 409]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(len(dupes), 2, results)
        self.assertTrue(all(code == "bill_already_issued"
                            for _st, code in dupes))
        st, _, bills = h.http.get("/api/water/bills")
        months = sorted(b["month"] for b in bills["bills"])
        self.assertEqual(months, ["2026-01", "2026-02"])

    def test_concurrent_correction_batches_both_take_effect(self):
        h = self.h
        n = 2
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()

        def correct_once(idx, at):
            barrier.wait()
            st, _, b = h.correct(readings=[
                {"meter_id": "M-A", "at": at, "reading": 100 + idx},
            ], request_no=f"conc-wc-{uuid.uuid4().hex[:8]}-{idx}")
            with lock:
                results.append(st)

        t1 = threading.Thread(target=correct_once, args=(0, T0 + 5 * DAY))
        t2 = threading.Thread(target=correct_once, args=(1, T0 + 6 * DAY))
        t1.start(); t2.start()
        t1.join(timeout=30); t2.join(timeout=30)
        self.assertEqual(sorted(results), [201, 201], results)
        scheme = h.scheme_get()[2]
        ma = next(m for m in scheme["meters"] if m["meter_id"] == "M-A")
        ats = {r["at"] for r in ma["current_readings"]}
        self.assertIn(T0 + 5 * DAY, ats)
        self.assertIn(T0 + 6 * DAY, ats)


class WaterRestartTestCase(unittest.TestCase):
    def test_water_state_continues_after_process_restart(self):
        tmpdir = tempfile.mkdtemp(prefix="garden-water-restart-")
        db_path = os.path.join(tmpdir, "garden.db")
        try:
            h1 = WaterHarness(db_path)
            try:
                self.assertEqual(h1.register_network(request_no="net-r")[0], 201)
                self.assertEqual(h1.enable(request_no="scheme-r")[0], 201)
                self.assertEqual(h1.correct(readings=[
                    {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 10000},
                    {"meter_id": "M-A", "at": JAN_END, "reading": 4000},
                    {"meter_id": "M-B", "at": JAN_END, "reading": 3000},
                    {"meter_id": "M-C", "at": JAN_END, "reading": 2000},
                ], request_no="read-r")[0], 201)
                self.assertEqual(h1.bill("2026-01", request_no="bill-r")[0], 201)
                st, _, body = h1.pay("team-a", 2000, request_no="pay-r-a")
                self.assertEqual(st, 201, body)
                self.assertEqual(body["balance"]["balance_fen"], 2000)
            finally:
                h1.stop()

            h2 = WaterHarness(db_path)
            try:
                st, _, scheme = h2.scheme_get()
                self.assertEqual(st, 200)
                self.assertEqual(len(scheme["meters"]), 4)
                st, _, bill = h2.bill_get()
                self.assertEqual(st, 200)
                self.assertEqual(h2.party_amount(bill, "team-a")["amount_fen"],
                                 4000)
                st, _, my = h2.my(token=TOK_A)
                self.assertEqual(my["balance"]["arrears_fen"], 2000)

                # Version reference from before restart still works.
                st, _, body = h2.correct(readings=[
                    {"meter_id": "M-A", "at": JAN_END, "reading": 3000,
                     "expected_version": 1},
                ], request_no="wc-r-after-restart")
                self.assertEqual(st, 201, body)
                self.assertEqual(body["adjustment_count"], 1)
                st, _, my = h2.my(token=TOK_A)
                # 4000 charged - 1000 adjustment - 2000 paid = 1000 owed.
                self.assertEqual(my["balance"]["arrears_fen"], 1000)
                st, _, body = h2.pay("team-a", 1000,
                                     request_no="pay-r-a-after")
                self.assertEqual(st, 201, body)
                self.assertEqual(body["balance"]["balance_fen"], 0)

                # Old request number replays from the persisted receipt.
                st, headers, replay = h2.http.post("/api/water/payments", {
                    "request_no": "pay-r-a", "group_id": "team-a",
                    "amount_fen": 2000})
                self.assertEqual(st, 201)
                self.assertEqual(headers.get("x-idempotent-replay"), "true")
                st, _, pays = h2.http.get("/api/water/payments", token=TOK_A)
                self.assertEqual(len(pays["payments"]), 2)

                # The acceptance ledger recorded water kinds.
                st, _, events = h2.http.get("/api/events?limit=100")
                kinds = {e["kind"] for e in events["events"]}
                self.assertIn("water.scheme_enable", kinds)
                self.assertIn("water.bill_issue", kinds)
                self.assertIn("water.payment", kinds)
                self.assertIn("water.correction_batch", kinds)
            finally:
                h2.stop()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
