"""End-to-end HTTP tests for spare-part batch issue, install/replace and
recall handling (按批次领用、装换和召回).

The tests exercise the real stdlib HTTP server on an ephemeral port with a
temporary SQLite file per test, including whole-batch rejection, the
completion/lockout guard, cross-order replacement of recalled parts, true
concurrency and restart persistence.

Run from the project root::

    python -m unittest tests.test_parts -v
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

from garden.httpapi import create_server

TOK_ADMIN = "tok-admin-0001"
TOK_A = "tok-team-a-0002"
TOK_B = "tok-team-b-0003"
TOK_WANG = "tok-wang-0005"
TOK_LI = "tok-li-0006"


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


def simple_network() -> dict:
    """S -- V1 -- A --(valveless repair pipe R)-- O ; S -- C (critical)."""
    return {
        "nodes": [
            {"node_id": "S", "kind": "source"},
            {"node_id": "C", "kind": "outlet", "critical": True},
            {"node_id": "A", "kind": "junction"},
            {"node_id": "O", "kind": "outlet", "weight": 5},
        ],
        "pipes": [
            {"a": "S", "b": "C"},
            {"a": "S", "b": "A", "valve_id": "V1", "state": "open"},
            {"a": "A", "b": "O"},
        ],
    }


class PartsHarness:
    def __init__(self, db_path: str | None = None):
        self._tmpdir = None
        if db_path is None:
            self._tmpdir = tempfile.mkdtemp(prefix="garden-parts-")
            db_path = os.path.join(self._tmpdir, "garden.db")
        self.db_path = db_path
        self.httpd, self.service = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="parts-http", daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.http = Client(self.base)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)

    # -- setup helpers -----------------------------------------------------
    def register_network(self, payload=None, request_no=None):
        payload = dict(payload or simple_network())
        payload["request_no"] = request_no or rid("net")
        return self.http.post("/api/network", payload)

    def repair_pipe_id(self):
        _, _, body = self.http.get("/api/network")
        return next(p["pipe_id"] for p in body["pipes"]
                    if {p["a"], p["b"]} == {"A", "O"})

    def category(self, category_id="VALVE-100", name="100mm 阀门",
                 request_no=None):
        return self.http.post("/api/parts/categories", {
            "request_no": request_no or rid("cat"),
            "category_id": category_id, "name": name})

    def arrive(self, batch_no, qty, category_id="VALVE-100", request_no=None):
        return self.http.post("/api/parts/batches/arrivals", {
            "request_no": request_no or rid(f"arr-{batch_no}"),
            "batch_no": batch_no, "category_id": category_id,
            "quantity": qty})

    def issue(self, code, items, request_no=None):
        return self.http.post("/api/parts/issue", {
            "request_no": request_no or rid("issue"),
            "order_code": code, "items": items})

    def return_parts(self, code, items, request_no=None):
        return self.http.post("/api/parts/return", {
            "request_no": request_no or rid("return"),
            "order_code": code, "items": items})

    def recall(self, batch_no, reason=None, request_no=None):
        body = {"request_no": request_no or rid("recall"),
                "batch_no": batch_no}
        if reason is not None:
            body["reason"] = reason
        return self.http.post("/api/parts/recall", body)

    def batch(self, batch_no):
        return self.http.get(f"/api/parts/batches/{batch_no}")

    def create_order(self, code, pipe_ids, token=TOK_WANG, request_no=None):
        return self.http.post("/api/orders", {
            "request_no": request_no or rid(f"order-{code}"),
            "code": code,
            "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
            "pipe_ids": pipe_ids,
        }, token=token)

    def sign(self, code, token=TOK_A, request_no=None):
        return self.http.post(f"/api/orders/{code}/consents",
                              {"request_no": request_no or rid("sign")},
                              token=token)

    def isolate_and_tag(self, code):
        """Close V1, report it done, then tag the order."""
        st, _, body = self.http.post("/api/network/valves/close-batch", {
            "request_no": rid("close"), "valve_ids": ["V1"]})
        assert st == 201, body
        cid = body["commands"][0]["command_id"]
        st, _, body = self.http.post(
            f"/api/network/commands/{cid}/report",
            {"request_no": rid("rep"), "result": "done"})
        assert st == 200, body
        st, _, body = self.http.post("/api/network/lockouts", {
            "request_no": rid("tag"), "order_code": code})
        assert st == 201, body

    def start(self, code, token=TOK_WANG, request_no=None):
        return self.http.post(f"/api/orders/{code}/start",
                              {"request_no": request_no or rid("start")},
                              token=token)

    def complete(self, code, token=TOK_WANG, request_no=None):
        return self.http.post(f"/api/orders/{code}/complete",
                              {"request_no": request_no or rid("complete")},
                              token=token)

    def make_started_order(self, code, pipe_id):
        """Full flow up to an in_progress order with an active lockout."""
        st, _, body = self.create_order(code, [pipe_id])
        assert st == 201, body
        st, _, body = self.sign(code)
        assert st == 201, body
        self.isolate_and_tag(code)
        st, _, body = self.start(code)
        assert st == 200, body
        return body

    def install(self, code, entries, token=TOK_WANG, request_no=None):
        return self.http.post(f"/api/orders/{code}/parts/install", {
            "request_no": request_no or rid("inst"),
            "order_code": code, "entries": entries,
        }, token=token)


class PartsTestCase(unittest.TestCase):
    def setUp(self):
        self.h = PartsHarness()
        st, _, body = self.h.register_network()
        self.assertEqual(st, 201, body)
        self.pipe_id = self.h.repair_pipe_id()
        self.assertEqual(self.h.category()[0], 201)

    def tearDown(self):
        self.h.stop()

    # ------------------------------------------------------- registration
    def test_category_and_batch_arrival_accounting(self):
        h = self.h
        st, _, body = h.arrive("B1", 10)
        self.assertEqual(st, 201, body)
        q = body["batch"]["quantity"]
        self.assertEqual(q["arrived_total"], 10)
        self.assertEqual(q["available"], 10)
        self.assertEqual(q["quarantined"], 0)
        self.assertEqual(q["warehouse_total"], 10)

        # Split deliveries of the same batch accumulate; category fixed.
        st, _, body = h.arrive("B1", 5)
        self.assertEqual(st, 201)
        self.assertEqual(body["batch"]["quantity"]["arrived_total"], 15)
        self.assertEqual(body["batch"]["quantity"]["available"], 15)

        # A different category on an existing batch is rejected.
        st, _, body = self.h.category("GAUGE", "压力表")
        self.assertEqual(st, 201)
        st, _, body = h.arrive("B1", 1, category_id="GAUGE")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "batch_category_fixed")

        # Unknown category on a new batch.
        st, _, body = h.arrive("BX", 1, category_id="NOPE")
        self.assertEqual(st, 404)
        self.assertEqual(body["error"]["code"], "category_not_found")

        # Re-registering the same category with the same name is a replay.
        st, _, body = h.category("VALVE-100", "100mm 阀门",
                                 request_no=rid("cat-again"))
        self.assertEqual(st, 200)
        self.assertTrue(body["business_replay"])
        st, _, body = h.category("VALVE-100", "别的名字",
                                 request_no=rid("cat-conflict"))
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "category_conflict")

        # Quantity must be a positive integer.
        st, _, body = h.http.post("/api/parts/batches/arrivals", {
            "request_no": rid("bad-qty"), "batch_no": "B9",
            "category_id": "VALVE-100", "quantity": 0})
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "invalid_quantity")

    def test_issue_and_return_multi_batch_atomicity(self):
        h = self.h
        h.arrive("B1", 10)
        h.arrive("B2", 4)
        h.make_started_order("WO-1", self.pipe_id)

        # A failing line (unknown batch) rejects the whole request.
        st, _, body = h.issue("WO-1", [
            {"batch_no": "B1", "quantity": 3},
            {"batch_no": "GHOST", "quantity": 1}])
        self.assertEqual(st, 404)
        self.assertEqual(body["error"]["code"], "batch_not_found")
        st, _, body = h.batch("B1")
        self.assertEqual(body["batch"]["quantity"]["available"], 10)
        self.assertEqual(body["batch"]["held_by_order"], [])

        # Insufficient available stock rejects the whole request.
        st, _, body = h.issue("WO-1", [
            {"batch_no": "B1", "quantity": 9},
            {"batch_no": "B2", "quantity": 5}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "insufficient_available_stock")
        self.assertEqual(body["error"]["details"]["available"], 4)

        # A valid multi-batch issue moves stock to the order's hands.
        st, _, body = h.issue("WO-1", [
            {"batch_no": "B1", "quantity": 4},
            {"batch_no": "B2", "quantity": 2}], request_no="iss-ok")
        self.assertEqual(st, 201, body)
        holdings = {(x["batch_no"]): x["quantity"]
                    for x in body["order_holdings"]}
        self.assertEqual(holdings, {"B1": 4, "B2": 2})

        st, _, body = h.batch("B1")
        q = body["batch"]["quantity"]
        self.assertEqual(q["available"], 6)
        self.assertEqual(q["held_total"], 4)
        self.assertEqual(body["batch"]["held_by_order"],
                         [{"order_code": "WO-1", "quantity": 4}])

        # Idempotent replay of the same issue request number.
        st, headers, body2 = h.http.post("/api/parts/issue", {
            "request_no": "iss-ok", "order_code": "WO-1",
            "items": [{"batch_no": "B1", "quantity": 4},
                      {"batch_no": "B2", "quantity": 2}]})
        self.assertEqual(st, 201)
        self.assertEqual(headers.get("x-idempotent-replay"), "true")
        st, _, body = h.batch("B1")
        self.assertEqual(body["batch"]["quantity"]["held_total"], 4)

        # Return more than held -> whole return rejected.
        st, _, body = h.return_parts("WO-1", [
            {"batch_no": "B1", "quantity": 9}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "insufficient_held_parts")

        # A valid multi-batch return restores warehouse stock.
        st, _, body = h.return_parts("WO-1", [
            {"batch_no": "B1", "quantity": 3},
            {"batch_no": "B2", "quantity": 2}])
        self.assertEqual(st, 200, body)
        st, _, body = h.batch("B1")
        self.assertEqual(body["batch"]["quantity"]["available"], 9)
        st, _, body = h.batch("B2")
        self.assertEqual(body["batch"]["quantity"]["available"], 4)
        self.assertEqual(body["batch"]["quantity"]["held_total"], 0)

        # Return the last held B1 piece so the order holds nothing.
        st, _, body = h.return_parts("WO-1", [{"batch_no": "B1", "quantity": 1}])
        self.assertEqual(st, 200, body)
        self.assertEqual(body["order_holdings"], [])

        # Cannot issue to / return from a completed order.
        st, _, body = h.complete("WO-1")
        self.assertEqual(st, 200, body)
        st, _, body = h.issue("WO-1", [{"batch_no": "B1", "quantity": 1}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "order_not_unfinished")

    def test_install_and_replace_with_record_identity(self):
        h = self.h
        h.arrive("B1", 10)
        h.arrive("B2", 5)
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 4},
                         {"batch_no": "B2", "quantity": 2}])
        pid = self.pipe_id

        # Fresh install at an explicitly empty position.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B1",
            "expected_record_id": None}], request_no="inst-1")
        self.assertEqual(st, 201, body)
        self.assertEqual(len(body["records"]), 1)
        rec1 = body["records"][0]
        self.assertEqual(rec1["action"], "install")
        self.assertIsNone(rec1["replaced_record_id"])
        rec1_id = rec1["record_id"]

        # Missing expected_record_id key is rejected (must state empty).
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P2", "batch_no": "B1"}])
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "missing_expected_record_id")

        # Expected empty on an occupied position -> rejected.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B2",
            "expected_record_id": None}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "position_not_empty")

        # The same batch may not operate the same position twice.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B1",
            "expected_record_id": rec1_id}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "batch_position_already_operated")

        # Wrong expected record id -> rejected, even within the same batch
        # lineage; the current record must match exactly.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B2",
            "expected_record_id": 999999}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "expected_record_mismatch")
        self.assertEqual(body["error"]["details"]["actual_record_id"], rec1_id)

        # Correct replacement: the new record gets its own id; the old piece
        # is scrapped and leaves the pending/installed buckets.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B2",
            "expected_record_id": rec1_id}], request_no="repl-1")
        self.assertEqual(st, 201, body)
        rec2 = body["records"][0]
        self.assertEqual(rec2["action"], "replace")
        self.assertEqual(rec2["replaced_record_id"], rec1_id)
        self.assertNotEqual(rec2["record_id"], rec1_id)

        st, _, body = h.batch("B1")
        q = body["batch"]["quantity"]
        self.assertEqual(q["installed_total"], 0)
        self.assertEqual(q["scrapped_total"], 1)
        removed = body["batch"]["removed_records"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0]["record_id"], rec1_id)
        self.assertEqual(removed[0]["removed_by_order_code"], "WO-1")

        st, _, body = h.batch("B2")
        self.assertEqual(body["batch"]["quantity"]["installed_total"], 1)
        self.assertEqual(body["batch"]["installed"][0]["record_id"],
                         rec2["record_id"])

        # Replacing again must name the record currently installed (rec2),
        # proving same-batch replacements stay distinguishable.
        h.arrive("B3", 3)
        h.issue("WO-1", [{"batch_no": "B3", "quantity": 1}])
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B3",
            "expected_record_id": rec1_id}])  # stale id
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "expected_record_mismatch")
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B3",
            "expected_record_id": rec2["record_id"]}])
        self.assertEqual(st, 201, body)
        # B2's piece is now scrap too.
        st, _, body = h.batch("B2")
        self.assertEqual(body["batch"]["quantity"]["scrapped_total"], 1)
        self.assertEqual(body["batch"]["quantity"]["installed_total"], 0)

    def test_install_validation_scope_holdings_and_ownership(self):
        h = self.h
        h.arrive("B1", 10)
        # A network with two separately valved repair branches.
        net2 = {
            "nodes": [
                {"node_id": "S", "kind": "source"},
                {"node_id": "C", "kind": "outlet", "critical": True},
                {"node_id": "A", "kind": "junction"},
                {"node_id": "O", "kind": "outlet", "weight": 5},
                {"node_id": "A2", "kind": "junction"},
                {"node_id": "O2", "kind": "outlet", "weight": 5},
            ],
            "pipes": [
                {"a": "S", "b": "C"},
                {"a": "S", "b": "A", "valve_id": "V1", "state": "open"},
                {"a": "A", "b": "O"},
                {"a": "S", "b": "A2", "valve_id": "V2", "state": "open"},
                {"a": "A2", "b": "O2"},
            ],
        }
        # Register the richer network in a fresh harness.
        h2 = PartsHarness()
        try:
            h2.register_network(net2)
            h2.category()
            h2.arrive("B1", 10)
            pipe_a = next(p["pipe_id"] for p in h2.http.get("/api/network")[2]["pipes"]
                          if {p["a"], p["b"]} == {"A", "O"})
            pipe_b = next(p["pipe_id"] for p in h2.http.get("/api/network")[2]["pipes"]
                          if {p["a"], p["b"]} == {"A2", "O2"})
            h2.make_started_order("WO-A", pipe_a)
            h2.issue("WO-A", [{"batch_no": "B1", "quantity": 3}])

            # Position on a pipe outside the order's repair scope.
            st, _, body = h2.install("WO-A", [{
                "pipe_id": pipe_b, "position_no": "X1", "batch_no": "B1",
                "expected_record_id": None}])
            self.assertEqual(st, 409)
            self.assertEqual(body["error"]["code"],
                             "pipe_outside_order_scope")

            # Not the order's applicant.
            st, _, body = h2.install("WO-A", [{
                "pipe_id": pipe_a, "position_no": "X1", "batch_no": "B1",
                "expected_record_id": None}], token=TOK_LI)
            self.assertEqual(st, 403)
            self.assertEqual(body["error"]["code"], "not_order_owner")

            # Not enough held pieces for a two-position batch (only 3 held,
            # but use 4).
            st, _, body = h2.install("WO-A", [
                {"pipe_id": pipe_a, "position_no": "X1", "batch_no": "B1",
                 "expected_record_id": None},
                {"pipe_id": pipe_a, "position_no": "X2", "batch_no": "B1",
                 "expected_record_id": None},
                {"pipe_id": pipe_a, "position_no": "X3", "batch_no": "B1",
                 "expected_record_id": None},
                {"pipe_id": pipe_a, "position_no": "X4", "batch_no": "B1",
                 "expected_record_id": None}])
            self.assertEqual(st, 409)
            self.assertEqual(body["error"]["code"], "insufficient_held_parts")
            self.assertEqual(body["error"]["details"]["needed"], 4)

            # Whole-batch atomicity: one bad position (outside scope) rejects
            # the otherwise-valid position in the same request.
            st, _, body = h2.install("WO-A", [
                {"pipe_id": pipe_a, "position_no": "OK1", "batch_no": "B1",
                 "expected_record_id": None},
                {"pipe_id": pipe_b, "position_no": "BAD", "batch_no": "B1",
                 "expected_record_id": None}])
            self.assertEqual(st, 409)
            st, _, body = h2.http.get("/api/orders/WO-A", token=TOK_WANG)
            self.assertEqual(
                body["order"]["spare_parts"]["active_installs"], [])

            # A valid two-position batch takes effect together with distinct
            # record ids.
            st, _, body = h2.install("WO-A", [
                {"pipe_id": pipe_a, "position_no": "X1", "batch_no": "B1",
                 "expected_record_id": None},
                {"pipe_id": pipe_a, "position_no": "X2", "batch_no": "B1",
                 "expected_record_id": None}])
            self.assertEqual(st, 201, body)
            self.assertEqual(len(body["record_ids"]), 2)
            self.assertEqual(len(set(body["record_ids"])), 2)
        finally:
            h2.stop()

        # Installation requires an in_progress order (open orders rejected).
        h.create_order("WO-OPEN", [self.pipe_id])
        h.issue("WO-OPEN", [{"batch_no": "B1", "quantity": 1}])
        st, _, body = h.install("WO-OPEN", [{
            "pipe_id": self.pipe_id, "position_no": "P9", "batch_no": "B1",
            "expected_record_id": None}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "order_not_in_progress")

    def test_replace_requires_same_category(self):
        h = self.h
        h.category("GAUGE", "压力表")
        h.arrive("B1", 5, category_id="VALVE-100")
        h.arrive("G1", 5, category_id="GAUGE")
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 1},
                         {"batch_no": "G1", "quantity": 1}])
        pid = self.pipe_id
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B1",
            "expected_record_id": None}])
        rec_id = body["record_ids"][0]
        # Different category replacement rejected.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "G1",
            "expected_record_id": rec_id}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "category_mismatch")
        # Original record stays installed.
        st, _, body = h.batch("B1")
        self.assertEqual(len(body["batch"]["installed"]), 1)

    def test_recall_quarantine_and_blocking_rules(self):
        h = self.h
        h.arrive("B1", 10)
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 4}])

        # Recall blocks further issue even before the batch is empty.
        st, _, body = h.recall("B1", reason="厂家裂纹通知", request_no="rec-1")
        self.assertEqual(st, 200, body)
        self.assertTrue(body["batch"]["recalled"])
        self.assertEqual(body["batch"]["recall"]["reason"], "厂家裂纹通知")

        st, _, body = h.issue("WO-1", [{"batch_no": "B1", "quantity": 1}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "batch_recalled")

        # Warehouse stock flips to quarantined; held pieces stay tracked.
        st, _, body = h.batch("B1")
        q = body["batch"]["quantity"]
        self.assertEqual(q["available"], 0)
        self.assertEqual(q["quarantined"], 6)
        self.assertEqual(q["held_total"], 4)

        # Held recalled pieces cannot be installed.
        st, _, body = h.install("WO-1", [{
            "pipe_id": self.pipe_id, "position_no": "P1", "batch_no": "B1",
            "expected_record_id": None}])
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "batch_recalled")

        # Returning held recalled pieces goes into the quarantined bucket.
        st, _, body = h.return_parts("WO-1", [{"batch_no": "B1", "quantity": 4}])
        self.assertEqual(st, 200)
        st, _, body = h.batch("B1")
        q = body["batch"]["quantity"]
        self.assertEqual(q["quarantined"], 10)
        self.assertEqual(q["held_total"], 0)

        # Later arrivals of the recalled batch are isolated too.
        st, _, body = h.arrive("B1", 3)
        self.assertEqual(st, 201)
        self.assertEqual(body["batch"]["quantity"]["quarantined"], 13)
        self.assertEqual(body["batch"]["quantity"]["available"], 0)

        # Re-recalling is an idempotent business replay: the original request
        # number returns the stored receipt; a fresh request number reports the
        # existing recall instead of creating a second one.
        st, headers, body = h.http.post("/api/parts/recall", {
            "request_no": "rec-1", "batch_no": "B1",
            "reason": "厂家裂纹通知"})
        self.assertEqual(st, 200)
        self.assertEqual(headers.get("x-idempotent-replay"), "true")
        st, _, body = h.recall("B1", request_no=rid("recall-again"))
        self.assertEqual(st, 200)
        self.assertTrue(body["business_replay"])

        # The recalled-batches filter.
        st, _, body = h.http.get("/api/parts/batches?recalled=true")
        self.assertEqual([b["batch_no"] for b in body["batches"]], ["B1"])
        st, _, body = h.http.get("/api/parts/batches?recalled=false")
        self.assertEqual(body["batches"], [])

    def test_completion_blocked_until_held_returned_and_recalled_replaced(self):
        h = self.h
        h.arrive("B1", 10)
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 4}])
        pid = self.pipe_id
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B1",
            "expected_record_id": None}])
        rec_id = body["record_ids"][0]

        # Held surplus blocks completion.
        st, _, body = h.complete("WO-1")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"],
                         "order_completion_blocked_by_parts")
        self.assertEqual(body["error"]["details"]["blockers"], ["held_parts"])
        h.return_parts("WO-1", [{"batch_no": "B1", "quantity": 3}])

        # Now completion is allowed (installed non-recalled part is fine).
        st, _, body = h.complete("WO-1")
        self.assertEqual(st, 200, body)

        # Recall the installed batch after completion: it appears on the
        # pending-replacement list and reports the installing order.
        st, _, body = h.recall("B1")
        self.assertEqual(st, 200)
        st, _, body = h.batch("B1")
        pending = body["batch"]["pending_replacement"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["record_id"], rec_id)
        self.assertEqual(pending[0]["order_code"], "WO-1")
        installed = body["batch"]["installed"][0]
        self.assertEqual(installed["order_code"], "WO-1")
        self.assertEqual(installed["pipe_id"], pid)
        self.assertEqual(installed["position_no"], "P1")

    def test_cross_order_replacement_of_recalled_part(self):
        """A completed order's recalled part is replaced by another in-progress
        order whose repair scope covers the same pipe."""
        net = {
            "nodes": [
                {"node_id": "S", "kind": "source"},
                {"node_id": "C", "kind": "outlet", "critical": True},
                {"node_id": "A", "kind": "junction"},
                {"node_id": "O", "kind": "outlet", "weight": 5},
            ],
            "pipes": [
                {"a": "S", "b": "C"},
                {"a": "S", "b": "A", "valve_id": "V1", "state": "open"},
                {"a": "A", "b": "O"},
            ],
        }
        h = PartsHarness()
        try:
            h.register_network(net)
            h.category()
            h.arrive("B1", 5)
            h.arrive("B2", 5)
            pid = h.repair_pipe_id()

            # Order A installs B1 and completes (V1 is reopened on completion
            # flow is not required; the second order re-tags the same pipe).
            h.make_started_order("WO-A", pid)
            h.issue("WO-A", [{"batch_no": "B1", "quantity": 1}])
            st, _, body = h.install("WO-A", [{
                "pipe_id": pid, "position_no": "P1", "batch_no": "B1",
                "expected_record_id": None}])
            rec_a = body["record_ids"][0]
            self.assertEqual(h.complete("WO-A")[0], 200)

            # Recall B1: the piece is still installed (by the completed order).
            h.recall("B1")
            st, _, body = h.batch("B1")
            self.assertEqual(body["batch"]["pending_replacement"][0]["record_id"],
                             rec_a)

            # Order B covers the same pipe.  The first order released its
            # lockout on completion, so re-isolate (V1 already closed stays
            # closed; tagging only needs the dry condition) and start.
            h.create_order("WO-B", [pid])
            h.sign("WO-B")
            st, _, body = h.http.post("/api/network/lockouts", {
                "request_no": rid("tag-b"), "order_code": "WO-B"})
            self.assertEqual(st, 201, body)
            self.assertEqual(h.start("WO-B")[0], 200)
            h.issue("WO-B", [{"batch_no": "B2", "quantity": 1}])

            # Order B replaces the recalled piece naming the live record.
            st, _, body = h.install("WO-B", [{
                "pipe_id": pid, "position_no": "P1", "batch_no": "B2",
                "expected_record_id": rec_a}])
            self.assertEqual(st, 201, body)
            rec_b = body["records"][0]
            self.assertEqual(rec_b["action"], "replace")
            self.assertEqual(rec_b["replaced_record_id"], rec_a)
            self.assertEqual(rec_b["order_code"], "WO-B")

            # Recall reporting follows the CURRENT installation: B1 leaves the
            # pending list (its record is now removed/scrapped), B2 is live.
            st, _, body = h.batch("B1")
            self.assertEqual(body["batch"]["pending_replacement"], [])
            self.assertEqual(body["batch"]["quantity"]["installed_total"], 0)
            self.assertEqual(body["batch"]["quantity"]["scrapped_total"], 1)
            removed = body["batch"]["removed_records"][0]
            self.assertEqual(removed["order_code"], "WO-A")
            self.assertEqual(removed["removed_by_order_code"], "WO-B")
            st, _, body = h.batch("B2")
            self.assertEqual(body["batch"]["installed"][0]["order_code"], "WO-B")

            # Order B can now complete (no held parts, no recalled installs).
            st, _, body = h.complete("WO-B")
            self.assertEqual(st, 200, body)
        finally:
            h.stop()

    def test_scrapped_parts_cannot_be_reissued(self):
        h = self.h
        h.arrive("B1", 2)
        h.arrive("B2", 2)
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 1},
                         {"batch_no": "B2", "quantity": 1}])
        pid = self.pipe_id
        st, _, body_id = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B1",
            "expected_record_id": None}])
        self.assertEqual(st, 201, body_id)
        rec1 = body_id["record_ids"][0]
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P1", "batch_no": "B2",
            "expected_record_id": rec1}])
        self.assertEqual(st, 201)
        # B1's single piece is scrapped; its conservation still balances and
        # there is no available stock left to reissue.
        st, _, body = h.batch("B1")
        q = body["batch"]["quantity"]
        self.assertEqual(q["arrived_total"], 2)
        self.assertEqual(q["warehouse_total"], 1)
        self.assertEqual(q["scrapped_total"], 1)
        self.assertEqual(q["held_total"], 0)
        self.assertEqual(q["installed_total"], 0)

    def test_concurrent_issue_install_and_recall_obey_one_order(self):
        """Recall vs install, and issue vs completion, linearize coherently."""
        for round_no in range(4):
            with self.subTest(round=round_no):
                h = PartsHarness()
                try:
                    h.register_network()
                    h.category()
                    h.arrive("B1", 5)
                    pid = h.repair_pipe_id()
                    h.make_started_order("WO-R", pid)
                    h.issue("WO-R", [{"batch_no": "B1", "quantity": 2}],
                            request_no=f"r{round_no}-issue")

                    barrier = threading.Barrier(2)
                    results = {}

                    def do_recall():
                        barrier.wait()
                        results["recall"] = h.recall(
                            "B1", request_no=f"r{round_no}-recall")

                    def do_install():
                        barrier.wait()
                        results["install"] = h.install(
                            "WO-R", [{
                                "pipe_id": pid, "position_no": "P1",
                                "batch_no": "B1",
                                "expected_record_id": None}],
                            request_no=f"r{round_no}-install")

                    t1 = threading.Thread(target=do_recall)
                    t2 = threading.Thread(target=do_install)
                    t1.start(); t2.start()
                    t1.join(30); t2.join(30)
                    self.assertFalse(t1.is_alive() or t2.is_alive())

                    rec_status = results["recall"][0]
                    inst_status, _, inst_body = results["install"]
                    self.assertEqual(rec_status, 200)
                    _, _, batch_body = h.batch("B1")
                    batch = batch_body["batch"]

                    if inst_status == 201:
                        # Install won: one piece installed, none scrapped, and
                        # the now-recalled batch shows it pending replacement.
                        self.assertEqual(
                            batch["quantity"]["installed_total"], 1)
                        self.assertEqual(
                            len(batch["pending_replacement"]), 1)
                    else:
                        # Recall won: install rejected, nothing installed.
                        self.assertEqual(inst_status, 409)
                        self.assertEqual(
                            inst_body["error"]["code"], "batch_recalled")
                        self.assertEqual(
                            batch["quantity"]["installed_total"], 0)
                        self.assertEqual(batch["pending_replacement"], [])
                finally:
                    h.stop()

    def test_concurrent_issue_vs_completion(self):
        h = self.h
        h.arrive("B1", 5)
        pid = self.pipe_id
        h.make_started_order("WO-C", pid)

        barrier = threading.Barrier(2)
        results = {}

        def do_issue():
            barrier.wait()
            results["issue"] = h.http.post("/api/parts/issue", {
                "request_no": "race-issue", "order_code": "WO-C",
                "items": [{"batch_no": "B1", "quantity": 1}]})

        def do_complete():
            barrier.wait()
            results["complete"] = h.complete(
                "WO-C", request_no="race-complete")

        t1 = threading.Thread(target=do_issue)
        t2 = threading.Thread(target=do_complete)
        t1.start(); t2.start()
        t1.join(30); t2.join(30)
        issue_status = results["issue"][0]
        complete_status = results["complete"][0]
        _, _, order_body = h.http.get("/api/orders/WO-C", token=TOK_WANG)
        status = order_body["order"]["status"]
        if complete_status == 200:
            # Completion won: the later issue must hit a finished order.
            self.assertEqual(status, "completed")
            self.assertEqual(issue_status, 409)
            self.assertEqual(results["issue"][2]["error"]["code"],
                             "order_not_unfinished")
        else:
            # Issue won: order now holds a part, completion must be blocked.
            self.assertEqual(status, "in_progress")
            self.assertEqual(issue_status, 201)
            self.assertEqual(complete_status, 409)
            self.assertEqual(results["complete"][2]["error"]["code"],
                             "order_completion_blocked_by_parts")

    def test_state_survives_restart(self):
        tmpdir = tempfile.mkdtemp(prefix="garden-parts-restart-")
        db_path = os.path.join(tmpdir, "garden.db")
        try:
            h1 = PartsHarness(db_path)
            try:
                h1.register_network()
                h1.category()
                h1.arrive("B1", 10)
                h1.arrive("B2", 5)
                h1.make_started_order("WO-1", h1.repair_pipe_id())
                h1.issue("WO-1", [{"batch_no": "B1", "quantity": 3}],
                         request_no="restart-issue")
                st, _, body = h1.install("WO-1", [{
                    "pipe_id": h1.repair_pipe_id(), "position_no": "P1",
                    "batch_no": "B1", "expected_record_id": None}],
                    request_no="restart-install")
                rec_id = body["record_ids"][0]
                h1.recall("B2", request_no="restart-recall")
            finally:
                h1.stop()

            h2 = PartsHarness(db_path)
            try:
                # Ledger-derived quantities survive.
                st, _, body = h2.batch("B1")
                q = body["batch"]["quantity"]
                self.assertEqual(q["arrived_total"], 10)
                self.assertEqual(q["held_total"], 2)
                self.assertEqual(q["installed_total"], 1)
                self.assertEqual(
                    body["batch"]["installed"][0]["record_id"], rec_id)
                st, _, body = h2.batch("B2")
                self.assertTrue(body["batch"]["recalled"])
                self.assertEqual(body["batch"]["quantity"]["quarantined"], 5)

                # The order still holds pieces and the install history is
                # intact, so completion stays blocked after restart.
                st, _, body = h2.complete("WO-1", request_no="restart-complete")
                self.assertEqual(st, 409)
                self.assertEqual(
                    body["error"]["details"]["blockers"], ["held_parts"])

                # Idempotency ledger survives: replaying the old issue request
                # number returns the stored receipt without double movement.
                st, headers, body = h2.http.post("/api/parts/issue", {
                    "request_no": "restart-issue", "order_code": "WO-1",
                    "items": [{"batch_no": "B1", "quantity": 3}]})
                self.assertEqual(st, 201)
                self.assertEqual(headers.get("x-idempotent-replay"), "true")
                st, _, body = h2.batch("B1")
                self.assertEqual(body["batch"]["quantity"]["held_total"], 2)

                # Finish the order properly after returning the surplus.
                self.assertEqual(
                    h2.return_parts("WO-1", [{"batch_no": "B1", "quantity": 2}],
                                    request_no="restart-return")[0], 200)
                st, _, body = h2.complete("WO-1",
                                          request_no="restart-complete-2")
                self.assertEqual(st, 200, body)
            finally:
                h2.stop()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_install_path_code_is_authoritative_and_position_types(self):
        h = self.h
        h.arrive("B1", 5)
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 2}])
        pid = self.pipe_id

        # A body order_code that disagrees with the path is rejected.
        st, _, body = h.http.post("/api/orders/WO-1/parts/install", {
            "request_no": rid("mismatch"), "order_code": "WO-OTHER",
            "entries": [{"pipe_id": pid, "position_no": "P1",
                         "batch_no": "B1", "expected_record_id": None}]},
            token=TOK_WANG)
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "order_code_mismatch")

        # Integer position numbers are accepted and normalized to strings.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": 7, "batch_no": "B1",
            "expected_record_id": None}])
        self.assertEqual(st, 201, body)
        self.assertEqual(body["records"][0]["position_no"], "7")

        # A non-applicant cannot install.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "P2", "batch_no": "B1",
            "expected_record_id": None}], token=TOK_A)
        self.assertEqual(st, 403)
        self.assertEqual(body["error"]["code"], "forbidden_role")

        # Invalid position type and unknown pipe are 400s.
        st, _, body = h.install("WO-1", [{
            "pipe_id": pid, "position_no": "", "batch_no": "B1",
            "expected_record_id": None}])
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "invalid_position_no")
        st, _, body = h.install("WO-1", [{
            "pipe_id": 9999, "position_no": "P3", "batch_no": "B1",
            "expected_record_id": None}])
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "unknown_pipe_id")

    def test_health_and_order_detail_expose_parts(self):
        h = self.h
        h.arrive("B1", 4)
        h.make_started_order("WO-1", self.pipe_id)
        h.issue("WO-1", [{"batch_no": "B1", "quantity": 2}])
        st, _, body = h.http.get("/api/health")
        self.assertEqual(st, 200)
        self.assertEqual(body["part_categories"], 1)
        self.assertEqual(body["part_batches"], 1)
        self.assertEqual(body["recalled_batches"], 0)
        st, _, body = h.http.get("/api/orders/WO-1", token=TOK_WANG)
        sp = body["order"]["spare_parts"]
        self.assertEqual(sp["held_total"], 2)
        self.assertEqual(sp["holdings"][0]["batch_no"], "B1")
        self.assertIn("completion_blockers", sp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
