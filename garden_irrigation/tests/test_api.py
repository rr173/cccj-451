"""End-to-end HTTP/API tests for the garden irrigation backend.

Run from the project root::

    python -m unittest discover -s tests -v

The suite spins the real stdlib HTTP server on an ephemeral port with a
temporary SQLite file per test (except the explicit restart test, which
reuses one file across two server generations).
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
TOK_C = "tok-team-c-0004"
TOK_WANG = "tok-wang-0005"
TOK_LI = "tok-li-0006"

GARDEN = (0, 0, 120_000, 80_000)


def rid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class HttpClient:
    def __init__(self, base: str):
        self.base = base

    def request(self, method: str, path: str, body=None, token=None,
                actor_id=None):
        headers: dict[str, str] = {}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if actor_id:
            headers["X-Actor-Id"] = actor_id
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return (
                    resp.status,
                    {k.lower(): v for k, v in resp.headers.items()},
                    json.loads(raw.decode("utf-8") or "{}"),
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                payload = {"_raw": raw.decode("utf-8", "replace")}
            return (
                exc.code,
                {k.lower(): v for k, v in exc.headers.items()},
                payload,
            )

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body, **kw):
        return self.request("POST", path, body=body, **kw)


class Harness:
    """One running server backed by one SQLite file."""

    def __init__(self, db_path: str | None = None):
        self._tmpdir: str | None = None
        if db_path is None:
            self._tmpdir = tempfile.mkdtemp(prefix="garden-test-")
            db_path = os.path.join(self._tmpdir, "garden.db")
        self.db_path = db_path
        self.httpd, self.service = create_server(db_path, "127.0.0.1", 0)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, name="garden-http", daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.http = HttpClient(self.base)

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)

    # -- convenience flows -------------------------------------------------
    def set_vertical_split(self, boundary: int, request_no: str | None = None,
                           groups=("team-a", "team-b")):
        body = {
            "request_no": request_no or rid("map-split"),
            "partitions": [
                {"group_id": groups[0],
                 "rect": {"x1": 0, "y1": 0, "x2": boundary, "y2": 80_000}},
                {"group_id": groups[1],
                 "rect": {"x1": boundary, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        return self.http.post("/api/map/updates", body, token=TOK_ADMIN)

    def create_order(self, code: str, rects, token: str = TOK_WANG,
                     request_no: str | None = None):
        body = {
            "request_no": request_no or rid(f"create-{code}"),
            "code": code,
            "rects": [
                {"x1": r[0], "y1": r[1], "x2": r[2], "y2": r[3]} for r in rects
            ],
        }
        return self.http.post("/api/orders", body, token=token)

    def sign(self, code: str, group_token: str, request_no: str | None = None,
             note: str | None = None):
        body = {"request_no": request_no or rid(f"sign-{code}-{group_token}")}
        if note:
            body["note"] = note
        return self.http.post(
            f"/api/orders/{code}/consents", body, token=group_token
        )

    def start(self, code: str, token: str = TOK_WANG,
              request_no: str | None = None):
        return self.http.post(
            f"/api/orders/{code}/start",
            {"request_no": request_no or rid("start")},
            token=token,
        )

    def complete(self, code: str, token: str = TOK_WANG,
                 request_no: str | None = None):
        return self.http.post(
            f"/api/orders/{code}/complete",
            {"request_no": request_no or rid("complete")},
            token=token,
        )

    def order(self, code: str, token: str = TOK_WANG):
        return self.http.get(f"/api/orders/{code}", token=token)


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.stop()

    # ------------------------------------------------------------- basics
    def test_health_actors_and_authentication(self):
        status, _, body = self.h.http.get("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        status, _, body = self.h.http.get("/api/actors")
        self.assertEqual(status, 200)
        ids = {a["actor_id"] for a in body["actors"]}
        self.assertEqual(
            ids,
            {"admin", "team-a", "team-b", "team-c", "applicant-wang",
             "applicant-li"},
        )

        status, _, _ = self.h.http.get("/api/orders")
        self.assertEqual(status, 401)
        status, _, _ = self.h.http.get("/api/orders", token="tok-bogus")
        self.assertEqual(status, 401)

        status, _, body = self.h.http.get("/api/me", token=TOK_WANG)
        self.assertEqual(status, 200)
        self.assertEqual(body["actor"]["role"], "applicant")

        # Simulated identity header fallback.
        status, _, body = self.h.http.get("/api/me", actor_id="team-a")
        self.assertEqual(status, 200)
        self.assertEqual(body["actor"]["actor_id"], "team-a")

    def test_map_partition_validation_rules(self):
        status, _, body = self.h.set_vertical_split(60_000, request_no="map-ok-1")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["map_version_seq"], 2)

        # Positive-area overlap -> rejected.
        overlap = {
            "request_no": "map-overlap-1",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": 0, "y1": 0, "x2": 70_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 60_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, _, body = self.h.http.post(
            "/api/map/updates", overlap, token=TOK_ADMIN
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "partition_not_exact")

        # Gap -> rejected.
        gap = {
            "request_no": "map-gap-1",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": 0, "y1": 0, "x2": 40_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 60_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, _, body = self.h.http.post(
            "/api/map/updates", gap, token=TOK_ADMIN
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "partition_not_exact")

        # Outside fixed garden -> rejected.
        outside = {
            "request_no": "map-outside-1",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": -100, "y1": 0, "x2": 60_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 60_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, _, body = self.h.http.post(
            "/api/map/updates", outside, token=TOK_ADMIN
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "partition_not_exact")

        # Unknown group -> rejected.
        bad_group = {
            "request_no": "map-badgroup-1",
            "partitions": [
                {"group_id": "team-ghost",
                 "rect": {"x1": 0, "y1": 0, "x2": 60_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 60_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, _, body = self.h.http.post(
            "/api/map/updates", bad_group, token=TOK_ADMIN
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "unknown_group")

        # Rejected updates did not create versions.
        status, _, body = self.h.http.get("/api/map/versions", token=TOK_ADMIN)
        seqs = [v["seq"] for v in body["versions"]]
        self.assertEqual(seqs, [2, 1])

    def test_order_idempotency_codes_and_permissions(self):
        self.h.set_vertical_split(60_000, request_no="map-for-idem")
        code = "WO-IDEM"
        rect = [(20_000, 20_000, 80_000, 60_000)]
        create_body = {
            "request_no": "req-create-fixed-1",
            "code": code,
            "rects": [{"x1": 20_000, "y1": 20_000, "x2": 80_000, "y2": 60_000}],
        }
        status, headers, body = self.h.http.post(
            "/api/orders", create_body, token=TOK_WANG
        )
        self.assertEqual(status, 201, body)
        first = json.dumps(body, sort_keys=True)

        # Same request number + same content -> original receipt.
        status, headers2, body2 = self.h.http.post(
            "/api/orders", create_body, token=TOK_WANG
        )
        self.assertEqual(status, 201)
        self.assertEqual(headers2.get("x-idempotent-replay"), "true")
        self.assertEqual(json.dumps(body2, sort_keys=True), first)

        # Same request number + changed content -> conflict.
        changed = dict(create_body)
        changed["rects"] = [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}]
        status, _, body = self.h.http.post(
            "/api/orders", changed, token=TOK_WANG
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "request_no_payload_mismatch")

        # Same request number used by another applicant -> rejected as misuse.
        status, _, body = self.h.http.post(
            "/api/orders", create_body, token=TOK_LI
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "request_no_actor_mismatch")

        # Business number reuse: same code+content with a new request number
        # is a safe replay; same code with different scope is a conflict.
        status, _, body = self.h.create_order(
            code, rect, token=TOK_WANG, request_no="req-create-newkey-1"
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["business_replay"])
        status, _, body = self.h.create_order(
            code, [(1, 1, 2, 2)], token=TOK_WANG, request_no="req-create-newkey-2"
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "order_code_conflict")

        # Validation errors.
        status, _, body = self.h.create_order(
            "BAD CODE!", rect, request_no="req-bad-code"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_order_code")
        status, _, body = self.h.create_order(
            "WO-BADRECT", [(10, 10, 10, 20)], request_no="req-bad-rect"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_rect")
        status, _, body = self.h.create_order(
            "WO-OUTSIDE", [(0, 0, 200_000, 10)], request_no="req-outside"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "rect_outside_garden")

        # Role boundaries.
        status, _, _ = self.h.http.post(
            "/api/map/updates",
            {"request_no": "x", "partitions": []}, token=TOK_A,
        )
        self.assertEqual(status, 403)
        status, _, _ = self.h.http.post(
            "/api/orders",
            {"request_no": "x", "code": "WO-X", "rects": [
                {"x1": 0, "y1": 0, "x2": 1, "y2": 1}]},
            token=TOK_A,
        )
        self.assertEqual(status, 403)
        status, _, _ = self.h.sign(code, TOK_WANG, request_no="x-sign-role")
        self.assertEqual(status, 403)

        # Another applicant cannot start wang's order.
        status, _, body = self.h.start(code, token=TOK_LI, request_no="req-li-start")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"]["code"], "not_order_owner")

    # --------------------------------------------- the required showcase
    def test_partial_consent_survives_boundary_change_and_return(self):
        h = self.h
        code = "WO-SHOWCASE"
        w = (20_000, 20_000, 80_000, 80_000)  # 60m x 60m central square
        w_area = 60_000 * 60_000               # 3.6e9 mm^2

        # v2: simple A|B split exactly at x=60000 (the W crosses the edge).
        status, _, body = h.set_vertical_split(60_000, request_no="show-map-v2")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["map_version_seq"], 2)

        status, _, body = h.create_order(code, [w], request_no="show-create")
        self.assertEqual(status, 201, body)
        detail = body["order"]
        self.assertEqual(detail["scope"]["area_mm2"], w_area)
        cov = detail["coverage"]
        self.assertFalse(cov["consent_complete"])
        self.assertEqual(cov["missing_area_mm2"], w_area)
        missing_groups = {g["group_id"]: g["area_mm2"]
                          for g in cov["missing_groups"]}
        self.assertEqual(missing_groups, {"team-a": 2_400_000_000,
                                          "team-b": 1_200_000_000})

        # Both groups sign the area they manage inside W at v2.
        status, _, body = h.sign(code, TOK_A, request_no="show-sign-a1")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["consent"]["signed_area_mm2"], 2_400_000_000)
        status, _, body = h.sign(code, TOK_B, request_no="show-sign-b1")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["consent"]["signed_area_mm2"], 1_200_000_000)

        status, _, body = h.order(code)
        self.assertEqual(status, 200)
        self.assertTrue(body["order"]["coverage"]["consent_complete"])

        # v3: boundary moves 60000 -> 50000.  Strip [50000,60000) changes
        # A -> B.  Inside W that strip is 10000 x 60000 = 6e8 mm^2 of A's
        # consent and is invalidated; A's western part stays valid.
        status, _, body = h.set_vertical_split(50_000, request_no="show-map-v3")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["map_version_seq"], 3)
        inv = [i for i in body["invalidations"]
               if i["order_code"] == code and i["consent_id"] == 1]
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0]["area_mm2"], 600_000_000)
        self.assertEqual(inv[0]["old_group_id"], "team-a")
        self.assertEqual(inv[0]["lost_to_group"], "team-b")
        self.assertEqual(inv[0]["map_version_seq"], 3)
        self.assertEqual(inv[0]["rect"],
                         {"x1": 50_000, "y1": 20_000, "x2": 60_000, "y2": 80_000})

        status, _, body = h.order(code)
        order = body["order"]
        cov = order["coverage"]
        self.assertFalse(cov["consent_complete"])
        self.assertEqual(cov["missing_area_mm2"], 600_000_000)
        mg = cov["missing_groups"]
        self.assertEqual(len(mg), 1)
        self.assertEqual(mg[0]["group_id"], "team-b")
        self.assertEqual(mg[0]["area_mm2"], 600_000_000)
        self.assertEqual(mg[0]["rects"],
                         [{"x1": 50_000, "y1": 20_000, "x2": 60_000,
                           "y2": 80_000}])

        consent_a1 = order["consents"][0]
        self.assertEqual(consent_a1["group_id"], "team-a")
        self.assertEqual(consent_a1["signed_area_mm2"], 2_400_000_000)
        self.assertEqual(consent_a1["valid_area_mm2"], 1_800_000_000)
        self.assertEqual(
            consent_a1["valid_rects"],
            [{"x1": 20_000, "y1": 20_000, "x2": 50_000, "y2": 80_000}],
        )
        self.assertEqual(len(consent_a1["invalidations"]), 1)

        # B re-signs at v3 to cover its newly enlarged current area in W.
        status, _, body = h.sign(code, TOK_B, request_no="show-sign-b2")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["consent"]["signed_area_mm2"], 1_800_000_000)
        status, _, body = h.order(code)
        self.assertTrue(body["order"]["coverage"]["consent_complete"])

        # v4: boundary moves BACK to 60000; strip returns to A.  The original
        # A signature's strip stays dead (never revived by the return), while
        # B's second signature loses that same strip to A for the first time.
        status, _, body = h.set_vertical_split(60_000, request_no="show-map-v4")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["map_version_seq"], 4)
        a1_invs = [i for i in body["invalidations"] if i["consent_id"] == 1]
        b2_invs = [i for i in body["invalidations"] if i["consent_id"] == 3]
        self.assertEqual(a1_invs, [])  # already-dead geometry is not re-killed
        self.assertEqual(len(b2_invs), 1)
        self.assertEqual(b2_invs[0]["area_mm2"], 600_000_000)
        self.assertEqual(b2_invs[0]["old_group_id"], "team-b")
        self.assertEqual(b2_invs[0]["lost_to_group"], "team-a")
        self.assertEqual(b2_invs[0]["map_version_seq"], 4)

        status, _, body = h.order(code)
        order = body["order"]
        cov = order["coverage"]
        self.assertEqual(cov["missing_area_mm2"], 600_000_000)
        self.assertEqual(cov["missing_groups"][0]["group_id"], "team-a")
        a1 = next(c for c in order["consents"] if c["id"] == 1)
        self.assertEqual(a1["valid_area_mm2"], 1_800_000_000)
        self.assertEqual(len(a1["invalidations"]), 1)  # still only the v3 loss
        b2 = next(c for c in order["consents"] if c["id"] == 3)
        self.assertEqual(b2["valid_area_mm2"], 1_200_000_000)

        # A re-signs at v4; the new signature covers the returned strip anew.
        status, _, body = h.sign(code, TOK_A, request_no="show-sign-a2")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["consent"]["signed_area_mm2"], 2_400_000_000)
        status, _, body = h.order(code)
        self.assertTrue(body["order"]["coverage"]["consent_complete"])

        # Applicant confirms start.
        status, _, body = h.start(code, request_no="show-start")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["order"]["status"], "in_progress")
        self.assertEqual(body["order"]["started_map_version"], 4)

        # A boundary change touching W while in progress is rejected wholesale.
        blocked = {
            "request_no": "show-blocked-v5",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": 0, "y1": 0, "x2": 55_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 55_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, headers, body = h.http.post(
            "/api/map/updates", blocked, token=TOK_ADMIN
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"],
                         "map_update_blocked_by_active_orders")
        codes = {b["order_code"] for b in
                 body["error"]["details"]["blocking_orders"]}
        self.assertIn(code, codes)
        # Retrying the same request number replays the original rejection.
        status, headers2, body2 = h.http.post(
            "/api/map/updates", blocked, token=TOK_ADMIN
        )
        self.assertEqual(status, 409)
        self.assertEqual(headers2.get("x-idempotent-replay"), "true")
        self.assertEqual(body2, body)
        status, _, map_body = h.http.get("/api/map", token=TOK_ADMIN)
        self.assertEqual(map_body["version"]["seq"], 4)

        # Adjustment entirely outside W (bottom-right strip reassigned to C,
        # y in [0,10000) while W starts at y=20000) is still allowed.
        elsewhere = {
            "request_no": "show-map-v5-elsewhere",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": 0, "y1": 0, "x2": 60_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 60_000, "y1": 10_000, "x2": 120_000,
                          "y2": 80_000}},
                {"group_id": "team-c",
                 "rect": {"x1": 60_000, "y1": 0, "x2": 120_000,
                          "y2": 10_000}},
            ],
        }
        status, _, body = h.http.post(
            "/api/map/updates", elsewhere, token=TOK_ADMIN
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["map_version_seq"], 5)

        # Completion lifts the restriction.
        status, _, body = h.complete(code, request_no="show-complete")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["order"]["status"], "completed")

        # A later map change through W is now accepted.
        status, _, body = h.set_vertical_split(50_000, request_no="show-map-v6")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["map_version_seq"], 6)

        # Completed order keeps the scope, managers-at-start and signatures.
        status, _, body = h.order(code)
        frozen = body["order"]
        self.assertEqual(frozen["status"], "completed")
        self.assertIsNotNone(frozen["start_snapshot"])
        self.assertEqual(frozen["start_snapshot"]["map_version_seq"], 4)
        self.assertEqual(
            [m["group_id"] for m in
             frozen["start_snapshot"]["managers_at_start"]],
            ["team-a", "team-b"],
        )
        self.assertEqual(len(frozen["consents"]), 4)
        self.assertEqual(
            sum(len(c["invalidations"]) for c in frozen["consents"]), 2
        )
        self.assertTrue(frozen["coverage"]["consent_complete"])

        # The global acceptance ledger is a monotonic total order.
        status, _, events = h.http.get("/api/events?limit=100", token=TOK_WANG)
        seqs = [e["seq"] for e in events["events"]]
        self.assertEqual(seqs, sorted(seqs, reverse=True))
        kinds = {e["kind"] for e in events["events"]}
        self.assertIn("map.update", kinds)
        self.assertIn("consent.sign", kinds)
        self.assertIn("order.start", kinds)
        self.assertIn("order.complete", kinds)

    # --------------------------------------- deterministic encounter order
    def test_boundary_change_then_start_is_refused_and_resign_fixes(self):
        h = self.h
        code = "WO-ENCOUNTER-B"
        w = (20_000, 20_000, 80_000, 60_000)
        self.assertEqual(h.set_vertical_split(50_000, "enc-b-map-v2")[0], 201)
        self.assertEqual(h.create_order(code, [w], request_no="enc-b-create")[0], 201)
        self.assertEqual(h.sign(code, TOK_A, "enc-b-sign-a")[0], 201)
        self.assertEqual(h.sign(code, TOK_B, "enc-b-sign-b")[0], 201)

        # Boundary wins the acceptance order: move to 40000, invalidating
        # A's strip [40000,50000) inside W (4e8 mm^2, now managed by B).
        move = {
            "request_no": "enc-b-map-move",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": 0, "y1": 0, "x2": 40_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 40_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, _, body = h.http.post("/api/map/updates", move, token=TOK_ADMIN)
        self.assertEqual(status, 201, body)

        start_req = {"request_no": "enc-b-start-1"}
        status, headers, body = h.http.post(
            f"/api/orders/{code}/start", start_req, token=TOK_WANG
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "consent_incomplete")
        missing = body["error"]["details"]["coverage"]["missing_groups"]
        self.assertEqual(missing[0]["group_id"], "team-b")
        self.assertEqual(missing[0]["area_mm2"], 400_000_000)

        # Same start request retried -> original refusal receipt.
        status, headers2, body2 = h.http.post(
            f"/api/orders/{code}/start", start_req, token=TOK_WANG
        )
        self.assertEqual(status, 409)
        self.assertEqual(headers2.get("x-idempotent-replay"), "true")
        self.assertEqual(body2, body)

        # B re-signs for the new strip; then a fresh start request succeeds.
        self.assertEqual(h.sign(code, TOK_B, "enc-b-resign-b")[0], 201)
        status, _, body = h.start(code, request_no="enc-b-start-2")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["order"]["status"], "in_progress")

    def test_start_then_boundary_change_is_blocked(self):
        h = self.h
        code = "WO-ENCOUNTER-S"
        w = (20_000, 20_000, 80_000, 60_000)
        self.assertEqual(h.set_vertical_split(50_000, "enc-s-map-v2")[0], 201)
        self.assertEqual(h.create_order(code, [w], request_no="enc-s-create")[0], 201)
        self.assertEqual(h.sign(code, TOK_A, "enc-s-sign-a")[0], 201)
        self.assertEqual(h.sign(code, TOK_B, "enc-s-sign-b")[0], 201)

        status, _, body = h.start(code, request_no="enc-s-start")
        self.assertEqual(status, 200, body)

        move = {
            "request_no": "enc-s-map-move",
            "partitions": [
                {"group_id": "team-a",
                 "rect": {"x1": 0, "y1": 0, "x2": 40_000, "y2": 80_000}},
                {"group_id": "team-b",
                 "rect": {"x1": 40_000, "y1": 0, "x2": 120_000, "y2": 80_000}},
            ],
        }
        status, _, body = h.http.post("/api/map/updates", move, token=TOK_ADMIN)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"],
                         "map_update_blocked_by_active_orders")
        status, _, map_body = h.http.get("/api/map", token=TOK_ADMIN)
        self.assertEqual(map_body["version"]["seq"], 2)

    # --------------------------------------- true concurrency / ordering
    def test_concurrent_start_and_map_update_obey_one_acceptance_order(self):
        for round_no in range(4):
            with self.subTest(round=round_no):
                h = Harness()
                try:
                    code = f"WO-RACE-{round_no}"
                    self.assertEqual(
                        h.set_vertical_split(50_000, f"race{round_no}-map-v2")[0], 201
                    )
                    self.assertEqual(
                        h.create_order(
                            code, [(20_000, 20_000, 80_000, 60_000)],
                            request_no=f"race{round_no}-create")[0], 201
                    )
                    self.assertEqual(
                        h.sign(code, TOK_A, f"race{round_no}-sign-a")[0], 201
                    )
                    self.assertEqual(
                        h.sign(code, TOK_B, f"race{round_no}-sign-b")[0], 201
                    )
                    move = {
                        "request_no": f"race{round_no}-map-move",
                        "partitions": [
                            {"group_id": "team-a",
                             "rect": {"x1": 0, "y1": 0, "x2": 40_000,
                                      "y2": 80_000}},
                            {"group_id": "team-b",
                             "rect": {"x1": 40_000, "y1": 0, "x2": 120_000,
                                      "y2": 80_000}},
                        ],
                    }
                    barrier = threading.Barrier(2)
                    results: dict[str, tuple[int, dict]] = {}

                    def do_start():
                        barrier.wait()
                        r = h.start(code, TOK_WANG, f"race{round_no}-start")
                        results["start"] = (r[0], r[2])

                    def do_map():
                        barrier.wait()
                        r = h.http.post(
                            "/api/map/updates", move, token=TOK_ADMIN
                        )
                        results["map"] = (r[0], r[2])

                    t1 = threading.Thread(target=do_start)
                    t2 = threading.Thread(target=do_map)
                    t1.start()
                    t2.start()
                    t1.join(timeout=30)
                    t2.join(timeout=30)
                    self.assertFalse(t1.is_alive())
                    self.assertFalse(t2.is_alive())
                    self.assertIn("start", results)
                    self.assertIn("map", results)

                    s_status, s_body = results["start"]
                    m_status, m_body = results["map"]
                    start_won = s_status == 200 and m_status == 409
                    boundary_won = (
                        m_status == 201
                        and s_status == 409
                        and s_body["error"]["code"] == "consent_incomplete"
                    )
                    self.assertTrue(
                        start_won or boundary_won,
                        f"round {round_no} incoherent outcome: "
                        f"start={s_status} {s_body.get('error', {}).get('code')}, "
                        f"map={m_status} {m_body.get('error', {}).get('code')}",
                    )

                    status, _, order_body = h.order(code)
                    order = order_body["order"]
                    status, _, map_body = h.http.get("/api/map", token=TOK_ADMIN)
                    if start_won:
                        self.assertEqual(order["status"], "in_progress")
                        self.assertEqual(
                            map_body["version"]["seq"], 2,
                            "blocked update must not advance the map version",
                        )
                        self.assertEqual(
                            m_body["error"]["code"],
                            "map_update_blocked_by_active_orders",
                        )
                    else:
                        self.assertEqual(order["status"], "open")
                        self.assertEqual(map_body["version"]["seq"], 3)
                        self.assertTrue(
                            order["coverage"]["missing_area_mm2"] > 0
                        )
                finally:
                    h.stop()

    # ------------------------------------------------------------- restart
    def test_state_survives_process_restart(self):
        tmpdir = tempfile.mkdtemp(prefix="garden-restart-")
        db_path = os.path.join(tmpdir, "garden.db")
        try:
            h1 = Harness(db_path)
            try:
                self.assertEqual(
                    h1.set_vertical_split(60_000, "restart-map")[0], 201
                )
                self.assertEqual(
                    h1.create_order(
                        "WO-RESTART", [(10_000, 10_000, 90_000, 70_000)],
                        request_no="restart-create")[0], 201
                )
                status, _, body = h1.sign(
                    "WO-RESTART", TOK_A, "restart-sign-a"
                )
                self.assertEqual(status, 201, body)
            finally:
                h1.stop()

            # A brand-new server process/instance on the same SQLite file.
            h2 = Harness(db_path)
            try:
                status, _, body = h2.order("WO-RESTART")
                self.assertEqual(status, 200, body)
                order = body["order"]
                self.assertEqual(order["status"], "open")
                self.assertEqual(len(order["consents"]), 1)
                self.assertEqual(order["consents"][0]["group_id"], "team-a")
                self.assertEqual(order["scope"]["area_mm2"], 80_000 * 60_000)

                self.assertEqual(
                    h2.sign("WO-RESTART", TOK_B, "restart-sign-b")[0], 201
                )
                self.assertEqual(h2.start("WO-RESTART", request_no="restart-start")[0], 200)
                self.assertEqual(
                    h2.complete("WO-RESTART", request_no="restart-complete")[0], 200
                )

                # Idempotency ledger also survives: old request replays.
                status, headers, body = h2.http.post(
                    "/api/orders",
                    {"request_no": "restart-create", "code": "WO-RESTART",
                     "rects": [{"x1": 10_000, "y1": 10_000,
                                "x2": 90_000, "y2": 70_000}]},
                    token=TOK_WANG,
                )
                self.assertEqual(status, 201)
                self.assertEqual(headers.get("x-idempotent-replay"), "true")

                status, _, events = h2.http.get(
                    "/api/events?limit=50", token=TOK_WANG
                )
                self.assertEqual(status, 200, events)
                kinds = [e["kind"] for e in events["events"]]
                self.assertIn("order.create", kinds)
                self.assertIn("order.complete", kinds)
            finally:
                h2.stop()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
