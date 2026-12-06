"""Work-order operations: submit, group consent, applicant start/complete."""

from __future__ import annotations

import json
import re
from typing import Any

from . import geom
from .coverage import analyze, build_consent_views, consent_payload
from .db import utc_now_iso
from .service_core import ApiError
from .service_map import rect_dict

CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_RECTS_PER_ORDER = 200


def coerce_rect(raw: Any, name: str) -> tuple[int, int, int, int]:
    """Accept ``[x1,y1,x2,y2]`` or ``{"x1":..,"y1":..,"x2":..,"y2":..}``."""
    try:
        if isinstance(raw, dict):
            return geom.check_rect(
                [raw.get("x1"), raw.get("y1"), raw.get("x2"), raw.get("y2")],
                name=name,
            )
        return geom.check_rect(raw, name=name)
    except geom.GeometryError as exc:
        raise ApiError(400, "invalid_rect", str(exc)) from exc


def _parse_timeline(raw_rows) -> list[dict[str, Any]]:
    out = []
    for r in raw_rows:
        item = dict(r)
        try:
            item["detail"] = json.loads(r["detail"] or "{}")
        except (json.JSONDecodeError, TypeError):
            pass
        out.append(item)
    return out


class OrderMixin:
    # ------------------------------------------------------------- reads
    def get_order(self, code: str) -> dict[str, Any]:
        with self._read_conn() as conn:
            return self._order_detail_conn(conn, code)

    def list_orders(self, status: str | None = None,
                    applicant_id: str | None = None) -> dict[str, Any]:
        sql = "SELECT code FROM orders WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if applicant_id:
            sql += " AND applicant_id = ?"
            params.append(applicant_id)
        sql += " ORDER BY accept_seq DESC, code"
        with self._read_conn() as conn:
            codes = [r["code"] for r in conn.execute(sql, params).fetchall()]
            orders = [self._order_detail_conn(conn, code) for code in codes]
        return {"orders": orders}

    def _order_detail_conn(self, conn, code: str) -> dict[str, Any]:
        order = conn.execute(
            "SELECT * FROM orders WHERE code = ?", (code,)
        ).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")

        rect_rows = conn.execute(
            "SELECT x1,y1,x2,y2 FROM order_rects WHERE order_code = ? ORDER BY idx",
            (code,),
        ).fetchall()
        scope = [(r["x1"], r["y1"], r["x2"], r["y2"]) for r in rect_rows]

        current_seq = self._current_version_seq(conn)
        current_partition = self._current_partition(conn, current_seq)

        consent_rows = conn.execute(
            "SELECT * FROM consents WHERE order_code = ? ORDER BY id", (code,)
        ).fetchall()
        consent_ids = [r["id"] for r in consent_rows]
        fragment_rows: list[Any] = []
        invalidation_rows: list[Any] = []
        if consent_ids:
            placeholders = ",".join("?" for _ in consent_ids)
            fragment_rows = conn.execute(
                f"SELECT * FROM consent_fragments WHERE consent_id IN ({placeholders}) "
                "ORDER BY consent_id, idx",
                consent_ids,
            ).fetchall()
            invalidation_rows = conn.execute(
                f"""
                SELECT ci.*, cf.old_group_id AS old_group_id,
                       cf.new_group_id AS new_group_id,
                       mc.to_version AS map_version_seq
                FROM consent_invalidations ci
                JOIN change_fragments cf ON cf.id = ci.change_fragment_id
                JOIN map_changes mc ON mc.id = ci.map_change_id
                WHERE ci.consent_id IN ({placeholders})
                ORDER BY ci.id
                """,
                consent_ids,
            ).fetchall()

        views = build_consent_views(consent_rows, fragment_rows, invalidation_rows)
        report = analyze(scope, current_partition, views)

        timeline_rows = conn.execute(
            "SELECT seq, kind, actor_id, request_no, target, detail, created_at "
            "FROM events WHERE target = ? ORDER BY seq",
            (code,),
        ).fetchall()
        snapshot = None
        if order["start_snapshot"]:
            try:
                snapshot = json.loads(order["start_snapshot"])
            except json.JSONDecodeError:  # pragma: no cover
                snapshot = None

        repair_pipes: list[dict[str, Any]] = []
        lockouts: list[dict[str, Any]] = []
        parts_section: dict[str, Any] | None = None
        if conn.execute("SELECT 1 FROM network_meta WHERE id = 1").fetchone():
            pipe_rows = conn.execute(
                """
                SELECT op.pipe_id, p.node_a, p.node_b, p.valve_id
                  FROM order_pipes op
                  JOIN network_pipes p ON p.pipe_id = op.pipe_id
                 WHERE op.order_code = ? ORDER BY op.pipe_id
                """,
                (code,),
            ).fetchall()
            repair_pipes = [
                {"pipe_id": r["pipe_id"], "a": r["node_a"], "b": r["node_b"],
                 "valve_id": r["valve_id"]}
                for r in pipe_rows
            ]
            lockout_rows = conn.execute(
                "SELECT * FROM lockouts WHERE order_code = ? ORDER BY id", (code,)
            ).fetchall()
            lockouts = [
                {
                    "lockout_id": r["id"],
                    "pipe_id": r["pipe_id"],
                    "active": r["released_at"] is None,
                    "tagged_at": r["created_at"],
                    "tag_accept_seq": r["accept_seq"],
                    "released_at": r["released_at"],
                    "released_accept_seq": r["released_accept_seq"],
                }
                for r in lockout_rows
            ]
            # Spare-part holdings/installations only exist once the fixed
            # network (and hence installable pipe positions) is registered.
            parts_section = self.order_parts_section(conn, code)

        return {
            "code": order["code"],
            "applicant_id": order["applicant_id"],
            "status": order["status"],
            "request_no": order["request_no"],
            "accept_seq": order["accept_seq"],
            "created_at": order["created_at"],
            "started_at": order["started_at"],
            "started_accept_seq": order["started_accept_seq"],
            "started_map_version": order["started_map_version"],
            "completed_at": order["completed_at"],
            "completed_accept_seq": order["completed_accept_seq"],
            "start_snapshot": snapshot,
            "repair_pipes": repair_pipes,
            "lockouts": lockouts,
            "spare_parts": parts_section,
            "lockout": {
                "required": bool(repair_pipes),
                "active_count": sum(1 for lock in lockouts if lock["active"]),
                "all_tagged": bool(repair_pipes) and all(
                    any(lock["pipe_id"] == rp["pipe_id"] and lock["active"]
                        for lock in lockouts)
                    for rp in repair_pipes
                ),
            },
            "scope": {
                "rects": [rect_dict(r) for r in scope],
                "union_rects": [rect_dict(r) for r in report.scope_union_rects],
                "area_mm2": report.scope_area,
            },
            "coverage": {
                "area_mm2": report.scope_area,
                "covered_area_mm2": report.covered_area,
                "missing_area_mm2": report.missing_area,
                "consent_complete": report.complete,
                "current_map_version": current_seq,
                "missing_groups": report.missing_groups_payload(),
            },
            "consents": [consent_payload(v) for v in views],
            "timeline": _parse_timeline(timeline_rows),
        }

    # ------------------------------------------------------------- create
    def apply_create_order(self, conn, actor, request_no: str,
                           payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        code = payload.get("code")
        if not isinstance(code, str) or not CODE_RE.match(code):
            raise ApiError(
                400, "invalid_order_code",
                "工单编号 code 必须是 1-64 位字母、数字、点、下划线或连字符，且以字母或数字开头",
            )
        raw_rects = payload.get("rects")
        if not isinstance(raw_rects, list) or not raw_rects:
            raise ApiError(400, "invalid_rects", "rects 必须是包含一个或多个矩形的非空数组")
        if len(raw_rects) > MAX_RECTS_PER_ORDER:
            raise ApiError(400, "too_many_rects", f"每个工单最多 {MAX_RECTS_PER_ORDER} 个矩形")

        garden = self.garden_rect(conn)
        rects: list[tuple[int, int, int, int]] = []
        for i, raw in enumerate(raw_rects):
            rect = coerce_rect(raw, f"rects[{i}]")
            if not geom.within(rect, garden):
                raise ApiError(
                    400, "rect_outside_garden",
                    f"rects[{i}] {rect_dict(rect)} 不在固定园地 {rect_dict(garden)} 内",
                )
            rects.append(rect)

        existing = conn.execute(
            "SELECT * FROM orders WHERE code = ?", (code,)
        ).fetchone()
        if existing is not None:
            if existing["applicant_id"] != actor["actor_id"]:
                raise ApiError(
                    409, "order_code_taken",
                    f"工单编号 {code} 已由申请人 {existing['applicant_id']} 提交",
                )
            existing_rect_rows = conn.execute(
                "SELECT x1,y1,x2,y2 FROM order_rects WHERE order_code = ? ORDER BY idx",
                (code,),
            ).fetchall()
            existing_rects = [
                (r["x1"], r["y1"], r["x2"], r["y2"]) for r in existing_rect_rows
            ]
            if existing_rects != rects:
                raise ApiError(
                    409, "order_code_conflict",
                    f"工单编号 {code} 已存在但作业矩形内容不同；换内容请使用新编号",
                )
            detail = self._order_detail_conn(conn, code)
            return 200, {
                "request_no": request_no,
                "accept_seq": existing["accept_seq"],
                "business_replay": True,
                "order": detail,
            }

        # Optional water-outage repair scope: valveless pipe ids that must be
        # isolated for the repair.  Orders without pipe_ids keep the old rules.
        repair_pipe_ids = self._validate_repair_pipes(conn, payload.get("pipe_ids"))

        event_seq = self._insert_event(
            conn, "order.create", actor["actor_id"], request_no, code,
            {"rectangle_count": len(rects), "union_area_mm2": geom.union_area(rects),
             "repair_pipe_ids": repair_pipe_ids},
        )
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO orders
                (code, applicant_id, status, request_no, accept_seq, created_at)
            VALUES (?, ?, 'open', ?, ?, ?)
            """,
            (code, actor["actor_id"], request_no, event_seq, now),
        )
        for idx, rect in enumerate(rects):
            conn.execute(
                """
                INSERT INTO order_rects (order_code, idx, x1, y1, x2, y2)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (code, idx, *rect),
            )
        for pid in repair_pipe_ids:
            conn.execute(
                "INSERT INTO order_pipes (order_code, pipe_id) VALUES (?, ?)",
                (code, pid),
            )
        detail = self._order_detail_conn(conn, code)
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "order": detail,
        }

    def _validate_repair_pipes(self, conn, raw_pipe_ids) -> list[int]:
        if raw_pipe_ids is None:
            return []
        if not isinstance(raw_pipe_ids, list) or not raw_pipe_ids:
            raise ApiError(
                400, "invalid_pipe_ids",
                "pipe_ids 必须是非空数组（须停水检修的无阀管段编号），或省略",
            )
        if conn.execute("SELECT 1 FROM network_meta WHERE id = 1").fetchone() is None:
            raise ApiError(
                409, "network_not_registered",
                "工单引用检修管段前，园方必须先登记固定管网",
            )
        ids: list[int] = []
        for raw in raw_pipe_ids:
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ApiError(400, "invalid_pipe_id", "pipe_ids 元素必须是整数管段编号")
            ids.append(raw)
        if len(ids) != len(set(ids)):
            raise ApiError(400, "duplicate_pipe_id", "同一工单内检修管段不得重复")
        for pid in ids:
            row = conn.execute(
                "SELECT * FROM network_pipes WHERE pipe_id = ?", (pid,)
            ).fetchone()
            if row is None:
                raise ApiError(400, "unknown_pipe_id", f"管段 #{pid} 不存在于已登记管网")
            if row["valve_id"] is not None:
                raise ApiError(
                    400, "pipe_has_valve",
                    f"管段 #{pid}（{row['node_a']} <-> {row['node_b']}）由阀门 "
                    f"{row['valve_id']} 控制；只有无阀管段才能登记为停水检修管段",
                    details={"pipe_id": pid, "valve_id": row["valve_id"]},
                )
        return sorted(ids)

    # ------------------------------------------------------------- consent
    def apply_sign_consent(self, conn, actor, request_no: str, code: str,
                           payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        order = conn.execute("SELECT * FROM orders WHERE code = ?", (code,)).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")
        if order["status"] != "open":
            raise ApiError(
                409, "order_not_open_for_consent",
                f"工单当前状态为 {order['status']}，只有待开工(open)工单可以签字",
                details={"status": order["status"]},
            )

        group_id = actor["group_id"] or actor["actor_id"]
        current_seq = self._current_version_seq(conn)
        partition = self._current_partition(conn, current_seq)
        scope_rows = conn.execute(
            "SELECT x1,y1,x2,y2 FROM order_rects WHERE order_code = ? ORDER BY idx",
            (code,),
        ).fetchall()
        scope = [(r["x1"], r["y1"], r["x2"], r["y2"]) for r in scope_rows]
        group_rects = [r for gid, r in partition if gid == group_id]

        covered = geom.intersect_sets(scope, group_rects)
        if not covered:
            raise ApiError(
                400, "nothing_to_consent",
                f"小组 {group_id} 当前管理的区域与工单 {code} 的作业范围没有交集，"
                "本次签字不产生同意面积",
                details={
                    "group_id": group_id,
                    "scope_area_mm2": geom.union_area(scope),
                    "group_managed_in_scope_area_mm2": 0,
                },
            )

        note = payload.get("note")
        if note is not None and not isinstance(note, str):
            note = str(note)
        covered_area = geom.total_area(covered)
        event_seq = self._insert_event(
            conn, "consent.sign", actor["actor_id"], request_no, code,
            {"group_id": group_id, "map_version": current_seq,
             "consented_area_mm2": covered_area, "fragments": len(covered)},
        )
        cur = conn.execute(
            """
            INSERT INTO consents
                (order_code, group_id, sign_map_version, request_no, accept_seq,
                 created_at, area_mm2, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (code, group_id, current_seq, request_no, event_seq,
             utc_now_iso(), covered_area, note),
        )
        consent_id = int(cur.lastrowid)
        for idx, rect in enumerate(covered):
            conn.execute(
                """
                INSERT INTO consent_fragments
                    (consent_id, idx, x1, y1, x2, y2, area_mm2)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (consent_id, idx, *rect, geom.area(rect)),
            )

        detail = self._order_detail_conn(conn, code)
        new_consent = next(
            c for c in detail["consents"] if c["id"] == consent_id
        )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "consent": new_consent,
            "coverage": detail["coverage"],
            "order": detail,
        }

    # ------------------------------------------------------------- start
    def apply_start(self, conn, actor, request_no: str,
                    code: str) -> tuple[int, dict[str, Any]]:
        order = conn.execute("SELECT * FROM orders WHERE code = ?", (code,)).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")
        if order["applicant_id"] != actor["actor_id"]:
            raise ApiError(
                403, "not_order_owner",
                f"只有工单申请人 {order['applicant_id']} 本人可以确认开工",
            )
        if order["status"] != "open":
            raise ApiError(
                409, "order_status_conflict",
                f"工单当前状态为 {order['status']}，不能重复开工",
                details={"status": order["status"]},
            )

        detail = self._order_detail_conn(conn, code)
        coverage = detail["coverage"]
        if not coverage["consent_complete"]:
            raise ApiError(
                409, "consent_incomplete",
                "作业范围内每一处都必须有现时有效的同意，申请人才可确认开工；"
                "当前仍有缺同意面积",
                details={"coverage": coverage},
            )

        # Water-outage orders additionally require an active lockout tag for
        # every registered repair pipe at the moment of start.
        if detail["repair_pipes"] and not detail["lockout"]["all_tagged"]:
            raise ApiError(
                409, "lockout_not_tagged",
                "须停水检修的工单开工时必须已经挂牌；以下检修管段尚无有效挂牌："
                + ", ".join(
                    str(rp["pipe_id"]) for rp in detail["repair_pipes"]
                    if not any(lock["pipe_id"] == rp["pipe_id"] and lock["active"]
                               for lock in detail["lockouts"])
                ),
                details={"lockout": detail["lockout"],
                         "repair_pipes": detail["repair_pipes"]},
            )

        current_seq = self._current_version_seq(conn)
        garden = self.garden_rect(conn)
        managers = self._current_partition(conn, current_seq)
        snapshot = {
            "frozen_at": utc_now_iso(),
            "map_version_seq": current_seq,
            "garden_rect": rect_dict(garden),
            "scope_rects": detail["scope"]["rects"],
            "scope_union_rects": detail["scope"]["union_rects"],
            "coverage_at_start": coverage,
            "managers_at_start": [
                {"group_id": gid, "rect": rect_dict(r)} for gid, r in managers
            ],
            "recognized_consents_at_start": [
                {
                    "consent_id": c["id"],
                    "group_id": c["group_id"],
                    "signed_map_version": c["signed_map_version"],
                    "accept_seq": c["accept_seq"],
                    "fragments": c["fragments"],
                    "valid_rects": c["valid_rects"],
                    "valid_area_mm2": c["valid_area_mm2"],
                }
                for c in detail["consents"]
                if c["valid_area_mm2"] > 0
            ],
        }
        event_seq = self._insert_event(
            conn, "order.start", actor["actor_id"], request_no, code,
            {"map_version": current_seq, "scope_area_mm2": coverage["area_mm2"]},
        )
        conn.execute(
            """
            UPDATE orders
               SET status = 'in_progress', started_at = ?,
                   started_accept_seq = ?, started_map_version = ?,
                   start_snapshot = ?
             WHERE code = ?
            """,
            (utc_now_iso(), event_seq, current_seq,
             json.dumps(snapshot, ensure_ascii=False, sort_keys=True), code),
        )
        detail = self._order_detail_conn(conn, code)
        return 200, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "order": detail,
        }

    # ------------------------------------------------------------- complete
    def apply_complete(self, conn, actor, request_no: str,
                       code: str) -> tuple[int, dict[str, Any]]:
        order = conn.execute("SELECT * FROM orders WHERE code = ?", (code,)).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")
        if order["applicant_id"] != actor["actor_id"]:
            raise ApiError(
                403, "not_order_owner",
                f"只有工单申请人 {order['applicant_id']} 本人可以办理完工",
            )
        if order["status"] != "in_progress":
            raise ApiError(
                409, "order_status_conflict",
                f"工单当前状态为 {order['status']}，只有施工中(in_progress)工单可以完工",
                details={"status": order["status"]},
            )

        # Spare-part completion guard: an order still holding pieces, or whose
        # own recalled pieces are still installed somewhere, cannot finish and
        # release its lockout tags.  Return the surplus and replace the
        # recalled pieces first.
        blockers = self.completion_blockers(conn, code)
        if blockers["blockers"]:
            raise ApiError(
                409, "order_completion_blocked_by_parts",
                "工单仍有手持备件或其安装的召回件仍在位，不能办理完工和解除挂牌；"
                "请先现场退清余料并换下仍在位的召回件",
                details=blockers,
            )

        event_seq = self._insert_event(
            conn, "order.complete", actor["actor_id"], request_no, code,
            {"started_accept_seq": order["started_accept_seq"]},
        )
        conn.execute(
            "UPDATE orders SET status = 'completed', completed_at = ?, "
            "completed_accept_seq = ? WHERE code = ?",
            (utc_now_iso(), event_seq, code),
        )
        # Completion is the sole event that releases this order's lockout
        # constraints.  Two orders sharing a pipe keep independent rows, so
        # releasing one order never touches the other order's tag.
        released = conn.execute(
            "UPDATE lockouts SET released_at = ?, released_accept_seq = ? "
            "WHERE order_code = ? AND released_at IS NULL",
            (utc_now_iso(), event_seq, code),
        ).rowcount
        if released:
            self._insert_event(
                conn, "lockout.release", actor["actor_id"], request_no, code,
                {"released_lockouts": released},
            )
        detail = self._order_detail_conn(conn, code)
        return 200, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "released_lockouts": released,
            "order": detail,
        }
