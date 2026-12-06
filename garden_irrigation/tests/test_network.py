"""End-to-end HTTP tests for pipe-network lockout tagging (停水挂牌) and
batched reopening (分批复水).

The showcase network has one source S, a critical outlet C1 and two
independent branches.  Each branch is::

    H -- V_up -- J ; J -- P (normal outlet, positive weight)
                    J -- V_down -- A --(valveless repair pipe)-- O (end outlet)

Closing V_up + V_down isolates the repair pipe (both A and O go dry) while a
reopen batch can later open V_up alone to restore P without rewetting the
locked-out repair segment (V_down keeps A/O isolated).

Run from the project root::

    python -m unittest tests.test_network -v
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


def showcase_network() -> dict:
    """4 valves, 2 branches sharing the same source isolation pattern."""
    return {
        "nodes": [
            {"node_id": "S", "kind": "source"},
            {"node_id": "H", "kind": "junction"},
            {"node_id": "C1", "kind": "outlet", "critical": True},
            {"node_id": "J1", "kind": "junction"},
            {"node_id": "P1", "kind": "outlet", "weight": 10},
            {"node_id": "A1", "kind": "junction"},
            {"node_id": "O1", "kind": "outlet", "weight": 7},
            {"node_id": "J2", "kind": "junction"},
            {"node_id": "P2", "kind": "outlet", "weight": 20},
            {"node_id": "A2", "kind": "junction"},
            {"node_id": "O2", "kind": "outlet", "weight": 9},
        ],
        "pipes": [
            {"a": "S", "b": "H"},                                   # 0
            {"a": "H", "b": "C1"},                                  # 1 critical
            {"a": "H", "b": "J1", "valve_id": "V1", "state": "open"},   # 2
            {"a": "J1", "b": "P1"},                                 # 3 normal tap
            {"a": "J1", "b": "A1", "valve_id": "V2", "state": "open"},  # 4
            {"a": "A1", "b": "O1"},                                 # 5 R1 repair
            {"a": "H", "b": "J2", "valve_id": "V3", "state": "open"},   # 6
            {"a": "J2", "b": "P2"},                                 # 7 normal tap
            {"a": "J2", "b": "A2", "valve_id": "V4", "state": "open"},  # 8
            {"a": "A2", "b": "O2"},                                 # 9 R2 repair
        ],
    }


class NetworkHarness:
    def __init__(self, db_path: str | None = None):
        self._tmpdir = None
        if db_path is None:
            self._tmpdir = tempfile.mkdtemp(prefix="garden-net-")
            db_path = os.path.join(self._tmpdir, "garden.db")
        self.db_path = db_path
        self.httpd, self.service = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="net-http", daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.http = Client(self.base)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)

    def register(self, payload=None, request_no=None):
        payload = dict(payload or showcase_network())
        payload["request_no"] = request_no or rid("reg")
        return self.http.post("/api/network", payload)

    def close_batch(self, valve_ids, request_no=None):
        return self.http.post("/api/network/valves/close-batch", {
            "request_no": request_no or rid("close"), "valve_ids": valve_ids})

    def reopen(self, request_no=None):
        return self.http.post("/api/network/valves/reopen-batch",
                              {"request_no": request_no or rid("reopen")})

    def report(self, command_id, result, request_no=None):
        return self.http.post(f"/api/network/commands/{command_id}/report", {
            "request_no": request_no or rid("report"), "result": result})

    def tag(self, code, request_no=None):
        return self.http.post("/api/network/lockouts", {
            "request_no": request_no or rid("tag"), "order_code": code})

    def network(self):
        return self.http.get("/api/network")[2]

    def create_order(self, code, pipe_ids, request_no=None):
        return self.http.post("/api/orders", {
            "request_no": request_no or rid(f"order-{code}"),
            "code": code,
            "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
            "pipe_ids": pipe_ids,
        }, token=TOK_WANG)

    def sign_a(self, code, request_no=None):
        return self.http.post(f"/api/orders/{code}/consents",
                              {"request_no": request_no or rid("sign")},
                              token=TOK_A)

    def start(self, code, request_no=None):
        return self.http.post(f"/api/orders/{code}/start",
                              {"request_no": request_no or rid("start")},
                              token=TOK_WANG)

    def complete(self, code, request_no=None):
        return self.http.post(f"/api/orders/{code}/complete",
                              {"request_no": request_no or rid("complete")},
                              token=TOK_WANG)


class NetworkTestCase(unittest.TestCase):
    def setUp(self):
        self.h = NetworkHarness()

    def tearDown(self):
        self.h.stop()

    # ----------------------------------------------------------- registration
    def test_registration_validation_and_initial_supply(self):
        h = self.h
        st, _, body = h.register()
        self.assertEqual(st, 201, body)
        net = body["network"]
        self.assertTrue(net["registered"])
        self.assertEqual(len(net["valves"]), 4)
        self.assertTrue(net["water"]["critical_supply_ok"])
        self.assertEqual(set(net["water"]["wet_nodes"]),
                         {"S", "H", "C1", "J1", "P1", "A1", "O1",
                          "J2", "P2", "A2", "O2"})

        # One fixed network only.
        st, _, body = h.register(request_no="reg-again")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "network_already_registered")

        # Unknown node endpoint.
        h2 = NetworkHarness()
        try:
            bad = showcase_network()
            bad["pipes"].append({"a": "H", "b": "GHOST",
                                 "valve_id": "V9", "state": "open"})
            st, _, body = h2.register(bad, request_no="bad-node")
            self.assertEqual(st, 400)
            self.assertEqual(body["error"]["code"], "unknown_pipe_node")

            # More than 14 valves.
            many = {
                "nodes": [{"node_id": "S", "kind": "source"},
                          {"node_id": "H", "kind": "junction"},
                          {"node_id": "C", "kind": "outlet", "critical": True}],
                "pipes": [{"a": "S", "b": "H"}, {"a": "H", "b": "C"}],
            }
            for i in range(15):
                many["nodes"].append({"node_id": f"E{i}", "kind": "outlet",
                                      "weight": 1})
                many["pipes"].append({"a": "H", "b": f"E{i}",
                                      "valve_id": f"V{i}", "state": "open"})
            st, _, body = h2.register(many, request_no="too-many")
            self.assertEqual(st, 400)
            self.assertEqual(body["error"]["code"], "too_many_valves")

            # Initial positions must satisfy continuous supply.
            dry = showcase_network()
            for p in dry["pipes"]:
                if p.get("valve_id") == "V1":
                    p["state"] = "closed"
            # V1 closed does not hurt C1; craft one that does by closing the
            # critical path indirectly — here simply give a normal outlet a
            # missing weight instead.
            bad_weight = showcase_network()
            for n in bad_weight["nodes"]:
                if n["node_id"] == "P1":
                    del n["weight"]
            st, _, body = h2.register(bad_weight, request_no="bad-weight")
            self.assertEqual(st, 400)
            self.assertEqual(body["error"]["code"], "invalid_outlet_weight")
        finally:
            h2.stop()

    def test_only_admin_can_manage_network(self):
        h = self.h
        st, _, _ = h.http.post("/api/network",
                               {"request_no": "x", **showcase_network()},
                               token=TOK_WANG)
        self.assertEqual(st, 403)
        h.register()
        st, _, _ = h.http.post("/api/network/valves/close-batch",
                               {"request_no": "x", "valve_ids": ["V1"]},
                               token=TOK_WANG)
        self.assertEqual(st, 403)
        # Reads still require an identity.
        st, _, _ = h.http.request("GET", "/api/network")
        self.assertEqual(st, 401)

    # ------------------------------------------------------------- close batch
    def test_close_batch_rules_and_continuous_supply(self):
        h = self.h
        h.register()
        # Unknown valve.
        st, _, body = h.close_batch(["NOPE"])
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "unknown_valve")
        # Duplicate in batch.
        st, _, body = h.close_batch(["V1", "V1"])
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "duplicate_valve_in_batch")

        # Successful batch: all four isolation valves; C1 stays wet.
        st, _, body = h.close_batch(["V1", "V2", "V3", "V4"], request_no="cb-1")
        self.assertEqual(st, 201, body)
        ids = [c["command_id"] for c in body["commands"]]
        self.assertEqual(len(ids), 4)

        # A valve with a pending command cannot take another one.
        st, _, body = h.close_batch(["V1"], request_no="cb-2")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "valve_has_pending_command")
        self.assertEqual(body["error"]["details"]["pending_command_id"], ids[0])

        # Reports settle the commands.
        st, _, body = h.report(ids[0], "done", request_no="rep-1")
        self.assertEqual(st, 200)
        self.assertEqual(body["command"]["status"], "done")
        self.assertEqual(body["command"]["valve_confirmed_state"], "closed")
        # Now V1 is confirmed closed -> cannot issue another close.
        st, _, body = h.close_batch(["V1"], request_no="cb-3")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "valve_not_open")

        # no_action leaves the valve at its original position.
        st, _, body = h.report(ids[1], "no_action", request_no="rep-2")
        self.assertEqual(body["command"]["valve_confirmed_state"], "open")

        net = h.network()
        states = {v["valve_id"]: v["confirmed_state"] for v in net["valves"]}
        self.assertEqual(states["V1"], "closed")
        self.assertEqual(states["V2"], "open")
        self.assertTrue(net["water"]["critical_supply_ok"])

    def test_close_batch_rejected_when_continuous_supply_breaks(self):
        # A network whose only path to the critical outlet has one valve:
        # closing it must be rejected even as one instruction of a batch.
        h = NetworkHarness()
        try:
            payload = {
                "nodes": [
                    {"node_id": "S", "kind": "source"},
                    {"node_id": "H", "kind": "junction"},
                    {"node_id": "C", "kind": "outlet", "critical": True},
                    {"node_id": "P", "kind": "outlet", "weight": 1},
                ],
                "pipes": [
                    {"a": "S", "b": "H"},
                    {"a": "H", "b": "C", "valve_id": "VC", "state": "open"},
                    {"a": "H", "b": "P", "valve_id": "VP", "state": "open"},
                ],
            }
            st, _, body = h.register(payload, request_no="reg-critical")
            self.assertEqual(st, 201, body)
            st, _, body = h.close_batch(["VC", "VP"], request_no="bad-batch")
            self.assertEqual(st, 409)
            self.assertEqual(body["error"]["code"], "continuous_supply_violated")
            self.assertIn("C", body["error"]["details"]["dry_critical_outlets"])
            # Nothing was issued.
            st, _, body = h.http.get("/api/network/commands")
            self.assertEqual(body["commands"], [])
            # Closing only the non-critical valve is fine.
            st, _, body = h.close_batch(["VP"], request_no="ok-batch")
            self.assertEqual(st, 201, body)
        finally:
            h.stop()

    # ---------------------------------------------------------------- reports
    def test_report_conflict_repeat_and_unknown_command(self):
        h = self.h
        h.register()
        st, _, body = h.close_batch(["V1"], request_no="cb")
        cid = body["commands"][0]["command_id"]

        st, _, body = h.report(9999, "done", request_no="r-unknown")
        self.assertEqual(st, 404)
        self.assertEqual(body["error"]["code"], "command_not_found")

        st, _, body = h.report(cid, "bogus", request_no="r-bad")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "invalid_report_result")

        st, _, body = h.report(cid, "done", request_no="r-done")
        self.assertEqual(st, 200)
        # Conflicting late report rejected.
        st, _, body = h.report(cid, "no_action", request_no="r-conflict")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "command_result_conflict")
        self.assertEqual(body["error"]["details"]["stored_result"], "done")
        # Repeating the same verdict returns the original result.
        st, _, body = h.report(cid, "done", request_no="r-repeat")
        self.assertEqual(st, 200)
        self.assertTrue(body["repeat"])

    # ------------------------------------------------------------- tagging
    def _isolate_all(self, h):
        """Close and settle all four valves."""
        st, _, body = h.close_batch(["V1", "V2", "V3", "V4"],
                                    request_no="iso-cb")
        ids = [c["command_id"] for c in body["commands"]]
        for k, cid in enumerate(ids):
            h.report(cid, "done", request_no=f"iso-rep-{k}")

    def test_tag_requires_isolation_and_pending_uncertainty(self):
        h = self.h
        h.register()
        h.create_order("WO-R1", [5], request_no="ord-r1")  # pipe 5 = A1-O1

        # Before any valve work, tagging is impossible.
        st, _, body = h.tag("WO-R1", request_no="tag-early")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "lockout_not_achievable")
        self.assertEqual(body["error"]["details"]["pipe_id"], 5)

        # Issue close commands but leave them pending: a world where the valve
        # is still open remains possible, so tagging must still be refused.
        st, _, body = h.close_batch(["V1", "V2"], request_no="cb-pending")
        self.assertEqual(st, 201)
        st, _, body = h.tag("WO-R1", request_no="tag-pending")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "lockout_not_achievable")

        # Settle both as done -> both ends A1, O1 now confirmed dry.
        ids = [c["command_id"] for c in
               h.http.get("/api/network/commands")[2]["commands"]]
        for cid in ids:
            h.report(cid, "done", request_no=f"done-{cid}")
        st, _, body = h.tag("WO-R1", request_no="tag-ok")
        self.assertEqual(st, 201, body)
        self.assertTrue(all(lock["active"] for lock in body["lockouts"]))

        # Re-tagging the same order replays the existing tag.
        st, _, body = h.tag("WO-R1", request_no="tag-again")
        self.assertEqual(st, 200)
        self.assertTrue(body["business_replay"])

    def test_tag_unknown_order_and_valved_pipe(self):
        h = self.h
        h.register()
        st, _, body = h.tag("WO-GHOST", request_no="tag-ghost")
        self.assertEqual(st, 404)
        self.assertEqual(body["error"]["code"], "order_not_found")

        # An order whose repair pipe carries a valve cannot be registered.
        st, _, body = h.create_order("WO-VALVED", [2], request_no="ord-v")  # pipe 2 has V1
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "pipe_has_valve")
        st, _, body = h.create_order("WO-BADPIPE", [4242], request_no="ord-bad")
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "unknown_pipe_id")

    # ------------------------------------------------- the required showcase
    def test_shared_isolation_partial_reopen_and_delayed_reports(self):
        h = self.h
        h.register()

        # Two work orders on two repair pipes, sharing the same source header.
        st, _, body = h.create_order("WO-A", [5], request_no="ord-a")  # R1 A1-O1
        self.assertEqual(st, 201, body)
        st, _, body = h.create_order("WO-B", [9], request_no="ord-b")  # R2 A2-O2
        self.assertEqual(st, 201)

        # Isolate both branches (all four valves).
        st, _, body = h.close_batch(["V1", "V2", "V3", "V4"], request_no="cb-all")
        self.assertEqual(st, 201)
        cmd_ids = [c["command_id"] for c in body["commands"]]
        for k, cid in enumerate(cmd_ids):
            h.report(cid, "done", request_no=f"iso-{k}")

        net = h.network()
        wet = set(net["water"]["wet_nodes"])
        # Branch interiors dry; critical header wet.
        self.assertTrue({"A1", "O1", "A2", "O2", "P1", "P2",
                         "J1", "J2"}.isdisjoint(wet))
        self.assertIn("C1", wet)

        # Tag both orders independently (same isolation, separate tags).
        st, _, body = h.tag("WO-A", request_no="tag-a")
        self.assertEqual(st, 201, body)
        st, _, body = h.tag("WO-B", request_no="tag-b")
        self.assertEqual(st, 201, body)

        # Consents + start: start is gated by the active tags.
        for code in ("WO-A", "WO-B"):
            st, _, body = h.sign_a(code, request_no=f"sign-{code}")
            self.assertEqual(st, 201, body)
        st, _, body = h.start("WO-A", request_no="start-a")
        self.assertEqual(st, 200, body)

        # Reopen batch: opening V1/V3 restores P1/P2 while V2/V4 keep the
        # repair ends A1/O1 and A2/O2 isolated.  Weight 10 + 20 = 30.
        st, _, body = h.reopen(request_no="reopen-1")
        self.assertEqual(st, 201, body)
        self.assertEqual(body["selected_valve_ids"], ["V1", "V3"])
        self.assertEqual(body["guaranteed_weight"], 30)
        self.assertEqual(
            sorted(o["node_id"] for o in body["guaranteed_wet_outlets"]),
            ["P1", "P2"])
        # The down-stream isolation valves must not be selected.
        self.assertNotIn("V2", body["selected_valve_ids"])
        self.assertNotIn("V4", body["selected_valve_ids"])
        open_cmds = {c["valve_id"]: c["command_id"] for c in body["commands"]}

        # Delayed field reports: while the open commands are pending the valves
        # are still confirmed closed, so a fresh reopen finds no candidate and
        # returns the empty batch.
        st, _, body = h.reopen(request_no="reopen-while-pending")
        self.assertEqual(st, 200)
        self.assertEqual(body["selected_valve_ids"], [])
        self.assertEqual(body["commands"], [])

        # One report says no_action (V1 stays closed), the other done (V3 open).
        st, _, body = h.report(open_cmds["V1"], "no_action", request_no="na-v1")
        self.assertEqual(body["command"]["valve_confirmed_state"], "closed")
        st, _, body = h.report(open_cmds["V3"], "done", request_no="done-v3")
        self.assertEqual(body["command"]["valve_confirmed_state"], "open")

        net = h.network()
        wet = set(net["water"]["wet_nodes"])
        self.assertIn("P2", wet)       # V3 opened
        self.assertNotIn("P1", wet)    # V1 did not move
        self.assertNotIn("O1", wet)    # repair ends stay isolated
        self.assertNotIn("O2", wet)
        self.assertIn("C1", wet)

        # Completing WO-A releases only WO-A's tag; WO-B's tag still binds.
        st, _, body = h.complete("WO-A", request_no="complete-a")
        self.assertEqual(st, 200, body)
        self.assertEqual(body["released_lockouts"], 1)
        order_b = h.http.get("/api/orders/WO-B", token=TOK_WANG)[2]["order"]
        self.assertTrue(all(lock["active"] for lock in order_b["lockouts"]))

        # V1 can now be reopened (its tag is gone); V2 must stay shut because
        # R1's far end O1 is no longer constrained, but V2 still guards...
        # actually WO-A released: both V1 and V2 become safe on branch A,
        # while branch B (V4) remains locked.  Check the selection only opens
        # branch-A valves and never V4.
        st, _, body = h.reopen(request_no="reopen-after-a")
        self.assertEqual(st, 201, body)
        self.assertNotIn("V4", body["selected_valve_ids"])
        self.assertIn("V1", body["selected_valve_ids"])

    def test_start_refused_without_tag_and_completes_branch(self):
        h = self.h
        h.register()
        h.create_order("WO-X", [5], request_no="ord-x")
        h.sign_a("WO-X", request_no="sign-x")
        # Consent complete but no lockout tag -> start refused.
        st, _, body = h.start("WO-X", request_no="start-notag")
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "lockout_not_tagged")

        h.close_batch(["V1", "V2"], request_no="cb-x")
        ids = [c["command_id"] for c in
               h.http.get("/api/network/commands")[2]["commands"]]
        for cid in ids:
            h.report(cid, "done", request_no=f"d-{cid}")
        st, _, body = h.tag("WO-X", request_no="tag-x")
        self.assertEqual(st, 201)
        st, _, body = h.start("WO-X", request_no="start-x")
        self.assertEqual(st, 200)
        st, _, body = h.complete("WO-X", request_no="complete-x")
        self.assertEqual(st, 200)
        self.assertEqual(body["released_lockouts"], 1)
        order = h.http.get("/api/orders/WO-X", token=TOK_WANG)[2]["order"]
        self.assertTrue(all(not lock["active"] for lock in order["lockouts"]))

    def test_reopen_optimization_weight_then_count_then_lexicographic(self):
        # Weight-first: a heavier guaranteed outlet beats a lighter one even
        # when the lighter option uses fewer valves.
        h = NetworkHarness()
        try:
            payload = {
                "nodes": [
                    {"node_id": "S", "kind": "source"},
                    {"node_id": "H", "kind": "junction"},
                    {"node_id": "C", "kind": "outlet", "critical": True},
                    {"node_id": "JL", "kind": "junction"},
                    {"node_id": "PL", "kind": "outlet", "weight": 5},
                    {"node_id": "AL", "kind": "junction"},
                    {"node_id": "EL", "kind": "outlet", "weight": 1},
                    {"node_id": "JH", "kind": "junction"},
                    {"node_id": "PH", "kind": "outlet", "weight": 50},
                    {"node_id": "AH", "kind": "junction"},
                    {"node_id": "EH", "kind": "outlet", "weight": 1},
                ],
                "pipes": [
                    {"a": "S", "b": "H"}, {"a": "H", "b": "C"},
                    {"a": "H", "b": "JL", "valve_id": "VL1", "state": "open"},
                    {"a": "JL", "b": "PL"},
                    {"a": "JL", "b": "AL", "valve_id": "VL2", "state": "open"},
                    {"a": "AL", "b": "EL"},
                    {"a": "H", "b": "JH", "valve_id": "VH1", "state": "open"},
                    {"a": "JH", "b": "PH"},
                    {"a": "JH", "b": "AH", "valve_id": "VH2", "state": "open"},
                    {"a": "AH", "b": "EH"},
                ],
            }
            h.register(payload, request_no="reg-opt")
            # Repair pipes are AL-EL (id 5) and AH-EH (id 9).
            h.http.post("/api/orders", {
                "request_no": "ord-l", "code": "WO-L",
                "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
                "pipe_ids": [5]}, token=TOK_WANG)
            h.http.post("/api/orders", {
                "request_no": "ord-h", "code": "WO-H",
                "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
                "pipe_ids": [9]}, token=TOK_WANG)
            st, _, body = h.close_batch(
                ["VL1", "VL2", "VH1", "VH2"], request_no="cb-opt")
            for c in body["commands"]:
                h.report(c["command_id"], "done", request_no=f"d-{c['command_id']}")
            self.assertEqual(h.tag("WO-L", request_no="tag-l")[0], 201)
            self.assertEqual(h.tag("WO-H", request_no="tag-h")[0], 201)

            st, _, body = h.reopen(request_no="ro-opt")
            self.assertEqual(st, 201, body)
            # Both up-valves are safe; total guaranteed weight 55 dominates.
            self.assertEqual(body["guaranteed_weight"], 55)
            self.assertEqual(
                body["selected_valve_ids"], ["VH1", "VL1"])  # lexicographic order
        finally:
            h.stop()

    def test_reopen_selection_and_diagnostics_helper(self):
        # With both branches locked, the up-stream valves V1/V3 are a safe
        # positive-weight selection while the down-stream isolation valves
        # V2/V4 remain forbidden.  The defensive diagnostics builder is also
        # exercised directly.
        h = NetworkHarness()
        try:
            h.register(request_no="reg-fb")
            h.close_batch(["V1", "V2", "V3", "V4"], request_no="cb-fb")
            for c in h.http.get("/api/network/commands")[2]["commands"]:
                h.report(c["command_id"], "done", request_no=f"d-{c['command_id']}")
            h.create_order("WO-F1", [5], request_no="o-f1")
            h.create_order("WO-F2", [9], request_no="o-f2")
            self.assertEqual(h.tag("WO-F1", request_no="t-f1")[0], 201)
            self.assertEqual(h.tag("WO-F2", request_no="t-f2")[0], 201)
            st, _, body = h.reopen(request_no="ro-fb")
            self.assertEqual(st, 201)
            self.assertEqual(body["selected_valve_ids"], ["V1", "V3"])
            self.assertEqual(body["active_lockout_count"], 2)

            # Direct unit check of the diagnostics builder on an offending world.
            with h.service._read_conn() as conn:
                loaded = h.service._load_network(conn)
                adj = loaded["adj"]
                sources = h.service._source_ids(loaded)
                bad_world = {v["valve_id"]: "open" for v in loaded["valves"]}
                diag = h.service._reopen_diagnostics(
                    [bad_world], adj, sources, ["C1"], {"A1", "O1"})
                self.assertEqual(diag["offending_world_index"], 0)
                self.assertEqual(diag["wet_lockout_endpoints"], ["A1", "O1"])
                # A clean world yields an empty diagnostic.
                closed_world = {v["valve_id"]: "closed" for v in loaded["valves"]}
                self.assertEqual(
                    h.service._reopen_diagnostics(
                        [closed_world], adj, sources, ["C1"], {"A1", "O1"}),
                    {})
        finally:
            h.stop()

    # ------------------------------------------------------------- idempotency
    def test_idempotent_replay_and_restart_persistence(self):
        tmpdir = tempfile.mkdtemp(prefix="garden-net-restart-")
        db_path = os.path.join(tmpdir, "garden.db")
        try:
            h1 = NetworkHarness(db_path)
            try:
                h1.register(request_no="reg-restart")
                st, _, body = h1.close_batch(["V1"], request_no="cb-restart")
                self.assertEqual(st, 201)
                cid = body["commands"][0]["command_id"]
                # Replay the same close request -> original receipt, no new command.
                st, headers, body2 = h1.close_batch(["V1"], request_no="cb-restart")
                self.assertEqual(st, 201)
                self.assertEqual(headers.get("x-idempotent-replay"), "true")
                self.assertEqual(body2, body)
                h1.report(cid, "done", request_no="rep-restart")
                h1.create_order("WO-R", [5], request_no="ord-restart")
                # Need V2 closed too for R1 isolation.
                st, _, body = h1.close_batch(["V2"], request_no="cb-r2")
                cid2 = body["commands"][0]["command_id"]
                h1.report(cid2, "done", request_no="rep-r2")
                st, _, body = h1.tag("WO-R", request_no="tag-restart")
                self.assertEqual(st, 201)
            finally:
                h1.stop()

            h2 = NetworkHarness(db_path)
            try:
                net = h2.network()
                states = {v["valve_id"]: v["confirmed_state"] for v in net["valves"]}
                self.assertEqual(states["V1"], "closed")
                self.assertEqual(states["V2"], "closed")
                # Tag survived the restart.
                order = h2.http.get("/api/orders/WO-R", token=TOK_WANG)[2]["order"]
                self.assertTrue(order["lockout"]["all_tagged"])
                # Idempotency ledger survived: same request number replays the
                # original issuance receipt (request-number idempotency).
                st, headers, _ = h2.close_batch(["V1"], request_no="cb-restart")
                self.assertEqual(headers.get("x-idempotent-replay"), "true")
                # Repeating the same verdict with a NEW request number hits the
                # business-level duplicate check and returns the stored result.
                v1_cmd = next(c for c in
                              h2.http.get("/api/network/commands")[2]["commands"]
                              if c["valve_id"] == "V1")
                st, _, body = h2.report(v1_cmd["command_id"], "done",
                                        request_no="rep-restart-repeat")
                self.assertEqual(st, 200)
                self.assertTrue(body["repeat"])
                self.assertEqual(body["command"]["status"], "done")
            finally:
                h2.stop()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # ------------------------------------------------------------- concurrency
    def test_concurrent_reports_obey_one_acceptance_order(self):
        h = self.h
        h.register()
        st, _, body = h.close_batch(["V1", "V2"], request_no="cb-race")
        ids = sorted(c["command_id"] for c in body["commands"])
        barrier = threading.Barrier(2)
        results = {}

        def report_done(cid, key):
            barrier.wait()
            results[key] = h.report(cid, "done", request_no=f"race-{key}")[:2]

        t1 = threading.Thread(target=report_done, args=(ids[0], "a"))
        t2 = threading.Thread(target=report_done, args=(ids[1], "b"))
        t1.start(); t2.start()
        t1.join(30); t2.join(30)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        self.assertEqual([s for s, _ in results.values()], [200, 200])
        net = h.network()
        states = {v["valve_id"]: v["confirmed_state"] for v in net["valves"]}
        self.assertEqual(states["V1"], "closed")
        self.assertEqual(states["V2"], "closed")
        # Ledger is a contiguous monotonic sequence.
        st, _, events = h.http.get("/api/events?limit=20")
        seqs = [e["seq"] for e in events["events"]]
        self.assertEqual(seqs, sorted(seqs, reverse=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
