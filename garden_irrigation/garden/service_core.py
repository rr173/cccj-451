"""Service layer core: identity, transaction serialization and request receipts.

All mutating operations go through :meth:`GardenServiceCore.mutate`, which runs
inside a single ``BEGIN IMMEDIATE`` SQLite transaction guarded by a process-wide
write lock.  That gives every accepted mutation one total acceptance order
(``events.seq``) and makes signing / boundary updates / starts linearizable.

Client-supplied ``request_no`` (请求号) is an idempotency key bound to the
acting identity and the canonical payload:

* same number + same identity + same content  -> original receipt replayed;
* same number + different content             -> 409 conflict;
* same number + another identity              -> 403 (request number reused).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from . import db as dbmod
from .db import connect, utc_now_iso


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": {"code": self.code, "message": self.message}}
        if self.details is not None:
            body["error"]["details"] = self.details
        return body


def canonical_hash(op: str, payload: dict[str, Any]) -> str:
    raw = json.dumps(
        {"op": op, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class GardenServiceCore:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._write_lock = threading.RLock()
        dbmod.init_db(self.db_path)

    # ------------------------------------------------------------------ conn
    def _conn(self):
        return connect(self.db_path)

    @contextmanager
    def _read_conn(self):
        conn = self._conn()
        try:
            yield conn
        finally:
            conn.close()

    # -------------------------------------------------------------- identity
    def get_actor_by_token(self, token: str):
        with self._read_conn() as conn:
            return conn.execute(
                "SELECT * FROM actors WHERE token = ?", (token,)
            ).fetchone()

    def get_actor(self, actor_id: str):
        with self._read_conn() as conn:
            return conn.execute(
                "SELECT * FROM actors WHERE actor_id = ?", (actor_id,)
            ).fetchone()

    def list_actors(self) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT actor_id, role, name, token, group_id FROM actors ORDER BY rowid"
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- primitives
    def _garden_row(self, conn) -> dict[str, int]:
        row = conn.execute("SELECT * FROM garden WHERE id = 1").fetchone()
        if row is None:  # pragma: no cover - schema seeds it
            raise ApiError(500, "garden_missing", "园地尚未登记")
        return dict(row)

    def garden_rect(self, conn) -> tuple[int, int, int, int]:
        g = self._garden_row(conn)
        return (g["x1"], g["y1"], g["x2"], g["y2"])

    def _current_version_seq(self, conn) -> int:
        row = conn.execute("SELECT MAX(seq) AS m FROM map_versions").fetchone()
        return int(row["m"])

    def _current_partition(self, conn, seq: int | None = None):
        if seq is None:
            seq = self._current_version_seq(conn)
        rows = conn.execute(
            """
            SELECT group_id, x1, y1, x2, y2
            FROM partition_rects WHERE version_seq = ? ORDER BY idx
            """,
            (seq,),
        ).fetchall()
        return [
            (r["group_id"], (r["x1"], r["y1"], r["x2"], r["y2"])) for r in rows
        ]

    def _insert_event(self, conn, kind: str, actor_id: str | None,
                      request_no: str | None, target: str | None,
                      detail: dict[str, Any] | None) -> int:
        cur = conn.execute(
            """
            INSERT INTO events (kind, actor_id, request_no, target, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                kind,
                actor_id,
                request_no,
                target,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                utc_now_iso(),
            ),
        )
        return int(cur.lastrowid)

    # ------------------------------------------------------- idempotent mutate
    def mutate(
        self,
        *,
        request_no: Any,
        actor,
        op: str,
        payload: dict[str, Any],
        handler: Callable[[Any, dict[str, Any]], tuple[int, dict[str, Any]]],
    ) -> tuple[int, dict[str, Any], bool]:
        """Run one authenticated, idempotent mutation.

        Returns ``(http_status, response_body, replayed)``.  Domain
        :class:`ApiError` raised by ``handler`` becomes a stored receipt so
        that retries of the same request number replay the original verdict.
        """
        if not isinstance(request_no, str) or not request_no.strip():
            raise ApiError(
                400,
                "missing_request_no",
                "每个写请求都必须在 JSON 中提供非空 request_no（客户端生成的请求号）",
            )
        request_no = request_no.strip()
        if len(request_no) > 128:
            raise ApiError(400, "request_no_too_long", "request_no 最长 128 字符")
        payload_hash = canonical_hash(op, payload)

        with self._write_lock:
            conn = self._conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                receipt = conn.execute(
                    "SELECT * FROM request_receipts WHERE request_no = ?",
                    (request_no,),
                ).fetchone()
                if receipt is not None:
                    if receipt["actor_id"] != actor["actor_id"]:
                        raise ApiError(
                            403,
                            "request_no_actor_mismatch",
                            "该请求号已由另一个模拟身份使用；冒用请求号被拒绝",
                        )
                    if receipt["op"] != op or receipt["payload_hash"] != payload_hash:
                        raise ApiError(
                            409,
                            "request_no_payload_mismatch",
                            "同一请求号携带了不同内容；换内容重试被拒绝，请使用新的请求号",
                        )
                    conn.execute("COMMIT")
                    return (
                        int(receipt["http_status"]),
                        json.loads(receipt["response_json"]),
                        True,
                    )

                # Savepoint isolates a failed business operation so partial
                # domain writes cannot survive into the stored rejection receipt.
                conn.execute("SAVEPOINT op")
                try:
                    status, body = handler(conn, payload)
                except ApiError as exc:
                    conn.execute("ROLLBACK TO SAVEPOINT op")
                    status, body = exc.status, exc.to_dict()
                else:
                    conn.execute("RELEASE SAVEPOINT op")

                conn.execute(
                    """
                    INSERT INTO request_receipts
                        (request_no, actor_id, op, payload_hash, http_status,
                         response_json, accept_seq, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        request_no,
                        actor["actor_id"],
                        op,
                        payload_hash,
                        status,
                        json.dumps(body, ensure_ascii=False, sort_keys=True),
                        body.get("accept_seq") if isinstance(body, dict) else None,
                        utc_now_iso(),
                    ),
                )
                conn.execute("COMMIT")
                return status, body, False
            except ApiError:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------- read API
    def list_events(self, limit: int = 200) -> dict[str, Any]:
        limit = max(1, min(int(limit), 1000))
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT seq, kind, actor_id, request_no, target, detail, created_at "
                "FROM events ORDER BY seq DESC LIMIT ?",
                (limit,),
            ).fetchall()
        events = []
        for r in rows:
            item = dict(r)
            try:
                item["detail"] = json.loads(r["detail"] or "{}")
            except json.JSONDecodeError:
                pass
            events.append(item)
        return {"events": events}

    def health(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            db_ok = conn.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
            order_count = conn.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"]
            version_count = conn.execute(
                "SELECT COUNT(*) AS n FROM map_versions"
            ).fetchone()["n"]
            network_registered = conn.execute(
                "SELECT 1 AS n FROM network_meta WHERE id = 1"
            ).fetchone() is not None
            valve_count = conn.execute(
                "SELECT COUNT(*) AS n FROM network_valves"
            ).fetchone()["n"]
            pending_count = conn.execute(
                "SELECT COUNT(*) AS n FROM valve_commands WHERE status = 'pending'"
            ).fetchone()["n"]
            active_lockout_count = conn.execute(
                "SELECT COUNT(*) AS n FROM lockouts WHERE released_at IS NULL"
            ).fetchone()["n"]
            part_category_count = conn.execute(
                "SELECT COUNT(*) AS n FROM part_categories"
            ).fetchone()["n"]
            part_batch_count = conn.execute(
                "SELECT COUNT(*) AS n FROM part_batches"
            ).fetchone()["n"]
            recalled_batch_count = conn.execute(
                "SELECT COUNT(*) AS n FROM part_batches WHERE recalled = 1"
            ).fetchone()["n"]
            installed_part_count = conn.execute(
                "SELECT COUNT(*) AS n FROM installed_parts WHERE status = 'installed'"
            ).fetchone()["n"]
            water_scheme_enabled = conn.execute(
                "SELECT 1 AS n FROM water_scheme WHERE id = 1"
            ).fetchone() is not None
            water_bill_count = conn.execute(
                "SELECT COUNT(*) AS n FROM water_bills"
            ).fetchone()["n"]
            water_adjustment_count = conn.execute(
                "SELECT COUNT(*) AS n FROM water_adjustments"
            ).fetchone()["n"]
            water_payment_count = conn.execute(
                "SELECT COUNT(*) AS n FROM water_payments"
            ).fetchone()["n"]
        return {
            "ok": True,
            "service": "garden-irrigation",
            "sqlite": sqlite3.sqlite_version,
            "db": self.db_path,
            "orders": order_count,
            "map_versions": version_count,
            "network_registered": network_registered,
            "valves": valve_count,
            "pending_commands": pending_count,
            "active_lockouts": active_lockout_count,
            "part_categories": part_category_count,
            "part_batches": part_batch_count,
            "recalled_batches": recalled_batch_count,
            "installed_parts": installed_part_count,
            "water_scheme_enabled": water_scheme_enabled,
            "water_bills": water_bill_count,
            "water_adjustments": water_adjustment_count,
            "water_payments": water_payment_count,
            "time": utc_now_iso(),
        }
