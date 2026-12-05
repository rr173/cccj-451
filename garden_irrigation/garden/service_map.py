"""Map (garden + partition versions) operations for the service."""

from __future__ import annotations

from typing import Any

from . import geom
from .db import utc_now_iso
from .service_core import ApiError


def rect_dict(r: tuple[int, int, int, int]) -> dict[str, int]:
    return {"x1": r[0], "y1": r[1], "x2": r[2], "y2": r[3]}


class MapMixin:
    # ---------------------------------------------------------------- reads
    def garden_payload(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            g = self._garden_row(conn)
        return {
            "rect": rect_dict((g["x1"], g["y1"], g["x2"], g["y2"])),
            "area_mm2": (g["x2"] - g["x1"]) * (g["y2"] - g["y1"]),
            "created_at": g["created_at"],
        }

    def map_payload(self, seq: int | None = None) -> dict[str, Any]:
        with self._read_conn() as conn:
            return self._map_payload_conn(conn, seq)

    def _map_payload_conn(self, conn, seq: int | None = None) -> dict[str, Any]:
        if seq is None:
            seq = self._current_version_seq(conn)
        version = conn.execute(
            "SELECT * FROM map_versions WHERE seq = ?", (seq,)
        ).fetchone()
        if version is None:
            raise ApiError(404, "map_version_not_found", f"地图版本 {seq} 不存在")
        g = self._garden_row(conn)
        part_rows = conn.execute(
            """
            SELECT group_id, idx, x1, y1, x2, y2
            FROM partition_rects WHERE version_seq = ? ORDER BY idx
            """,
            (seq,),
        ).fetchall()
        change = conn.execute(
            "SELECT id FROM map_changes WHERE to_version = ?", (seq,)
        ).fetchone()
        change_payload = (
            self._change_payload_conn(conn, change["id"]) if change else None
        )
        return {
            "garden": {
                "rect": rect_dict((g["x1"], g["y1"], g["x2"], g["y2"])),
                "area_mm2": (g["x2"] - g["x1"]) * (g["y2"] - g["y1"]),
            },
            "version": {
                "seq": version["seq"],
                "accept_seq": version["accept_seq"],
                "request_no": version["request_no"],
                "actor_id": version["actor_id"],
                "note": version["note"],
                "created_at": version["created_at"],
            },
            "partitions": [
                {
                    "group_id": r["group_id"],
                    "idx": r["idx"],
                    "rect": rect_dict((r["x1"], r["y1"], r["x2"], r["y2"])),
                }
                for r in part_rows
            ],
            "change": change_payload,
        }

    def _change_payload_conn(self, conn, change_id: int) -> dict[str, Any]:
        change = conn.execute(
            "SELECT * FROM map_changes WHERE id = ?", (change_id,)
        ).fetchone()
        frag_rows = conn.execute(
            """
            SELECT * FROM change_fragments WHERE change_id = ? ORDER BY idx, id
            """,
            (change_id,),
        ).fetchall()
        return {
            "id": change["id"],
            "from_version": change["from_version"],
            "to_version": change["to_version"],
            "request_no": change["request_no"],
            "accept_seq": change["accept_seq"],
            "created_at": change["created_at"],
            "fragments": [
                {
                    "id": f["id"],
                    "idx": f["idx"],
                    "rect": rect_dict((f["x1"], f["y1"], f["x2"], f["y2"])),
                    "area_mm2": f["area_mm2"],
                    "old_group_id": f["old_group_id"],
                    "new_group_id": f["new_group_id"],
                }
                for f in frag_rows
            ],
        }

    def list_map_versions(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT v.seq, v.accept_seq, v.request_no, v.actor_id, v.note,
                       v.created_at,
                       (SELECT COUNT(*) FROM partition_rects p WHERE p.version_seq = v.seq) AS rect_count,
                       (SELECT COUNT(*) FROM change_fragments f
                          JOIN map_changes c ON c.id = f.change_id
                         WHERE c.to_version = v.seq) AS change_fragment_count
                FROM map_versions v ORDER BY v.seq DESC
                """
            ).fetchall()
        return {"versions": [dict(r) for r in rows]}

    # ------------------------------------------------------------- mutation
    def apply_map_update(self, conn, actor, request_no: str,
                         payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raw_parts = payload.get("partitions")
        if not isinstance(raw_parts, list) or len(raw_parts) == 0:
            raise ApiError(
                400,
                "invalid_partitions",
                "partitions 必须是非空数组；园方整份更新分区，需提交覆盖全园的全部矩形",
            )

        garden = self.garden_rect(conn)
        items: list[tuple[str, tuple[int, int, int, int]]] = []
        for i, raw in enumerate(raw_parts):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_partitions", f"partitions[{i}] 必须是对象")
            group_id = raw.get("group_id")
            if not isinstance(group_id, str) or not group_id:
                raise ApiError(
                    400, "invalid_partition_group",
                    f"partitions[{i}].group_id 必须是小组标识字符串",
                )
            group = conn.execute(
                "SELECT actor_id FROM actors WHERE actor_id = ? AND role = 'group'",
                (group_id,),
            ).fetchone()
            if group is None:
                raise ApiError(
                    400, "unknown_group",
                    f"分区 {i} 的管理小组 {group_id!r} 不存在或不是小组身份",
                )
            try:
                rect = geom.coerce_rect(raw.get("rect"), name=f"partitions[{i}].rect")
            except geom.GeometryError as exc:
                raise ApiError(400, "invalid_partition_rect", str(exc)) from exc
            items.append((group_id, rect))

        # Exact whole-map validation: every garden point has exactly one owner.
        try:
            geom.validate_exact_partition(garden, items)
        except geom.GeometryError as exc:
            raise ApiError(400, "partition_not_exact", str(exc)) from exc

        old_seq = self._current_version_seq(conn)
        old_items = self._current_partition(conn, old_seq)
        changes = geom.diff_partitions(old_items, items, garden)

        # Hard rule: a partition update that changes ANY manager inside an
        # in-progress (开工后未完工) order scope is rejected wholesale.
        blockers: list[dict[str, Any]] = []
        active_orders = conn.execute(
            "SELECT code FROM orders WHERE status = 'in_progress' ORDER BY code"
        ).fetchall()
        for order_row in active_orders:
            code = order_row["code"]
            scope_rows = conn.execute(
                "SELECT x1,y1,x2,y2 FROM order_rects WHERE order_code = ? ORDER BY idx",
                (code,),
            ).fetchall()
            scope = [(r["x1"], r["y1"], r["x2"], r["y2"]) for r in scope_rows]
            hit_rects: list[dict[str, Any]] = []
            for cf in changes:
                hits = geom.intersect_sets([cf.rect], scope)
                for h in hits:
                    hit_rects.append(rect_dict(h))
            if hit_rects:
                blockers.append(
                    {
                        "order_code": code,
                        "changed_intersect_rects": hit_rects,
                    }
                )
        if blockers:
            raise ApiError(
                409,
                "map_update_blocked_by_active_orders",
                "新分区会改变在施工单范围内任何一处的管理人；按规则整份更新被拒绝。"
                "请先办理完工，或把改动限制在施工单范围之外。",
                details={"blocking_orders": blockers},
            )

        event_seq = self._insert_event(
            conn, "map.update", actor["actor_id"], request_no,
            f"map-v{old_seq + 1}",
            {"from_version": old_seq, "to_version": old_seq + 1,
             "change_fragments": len(changes), "rectangles": len(items)},
        )
        new_seq = old_seq + 1
        now = utc_now_iso()
        note = payload.get("note")
        if note is not None and not isinstance(note, str):
            note = str(note)
        conn.execute(
            """
            INSERT INTO map_versions
                (seq, accept_seq, request_no, actor_id, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (new_seq, event_seq, request_no, actor["actor_id"], note, now),
        )
        for idx, (group_id, rect) in enumerate(items):
            conn.execute(
                """
                INSERT INTO partition_rects
                    (version_seq, idx, group_id, x1, y1, x2, y2)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (new_seq, idx, group_id, *rect),
            )

        change_cur = conn.execute(
            """
            INSERT INTO map_changes
                (from_version, to_version, request_no, accept_seq, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (old_seq, new_seq, request_no, event_seq, now),
        )
        change_id = int(change_cur.lastrowid)
        fragment_records: list[dict[str, Any]] = []
        for idx, cf in enumerate(changes):
            cur = conn.execute(
                """
                INSERT INTO change_fragments
                    (change_id, idx, x1, y1, x2, y2, old_group_id, new_group_id, area_mm2)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_id, idx, *cf.rect,
                    cf.old_group, cf.new_group, geom.area(cf.rect),
                ),
            )
            fragment_records.append(
                {
                    "id": int(cur.lastrowid),
                    "rect": cf.rect,
                    "old_group_id": cf.old_group,
                    "new_group_id": cf.new_group,
                }
            )

        # Apply consent invalidation ledger to every still-open order.  Only
        # the FIRST transfer away from a signing group kills a given piece;
        # subtract all previously invalidated geometry so a later transfer back
        # never creates a second invalidation for the same signature.
        invalidation_records: list[dict[str, Any]] = []
        open_orders = conn.execute(
            "SELECT code FROM orders WHERE status = 'open' ORDER BY code"
        ).fetchall()
        for order_row in open_orders:
            code = order_row["code"]
            consent_rows = conn.execute(
                "SELECT id, group_id FROM consents WHERE order_code = ? ORDER BY id",
                (code,),
            ).fetchall()
            for crow in consent_rows:
                consent_id = crow["id"]
                signed_rows = conn.execute(
                    "SELECT x1,y1,x2,y2 FROM consent_fragments "
                    "WHERE consent_id = ? ORDER BY idx",
                    (consent_id,),
                ).fetchall()
                signed_rects = [
                    (r["x1"], r["y1"], r["x2"], r["y2"]) for r in signed_rows
                ]
                dead_rows = conn.execute(
                    "SELECT x1,y1,x2,y2 FROM consent_invalidations "
                    "WHERE consent_id = ?",
                    (consent_id,),
                ).fetchall()
                dead_rects = [
                    (r["x1"], r["y1"], r["x2"], r["y2"]) for r in dead_rows
                ]
                inv_idx = len(dead_rects)
                for frec in fragment_records:
                    overlapped = geom.intersect_sets([frec["rect"]], signed_rects)
                    if not overlapped:
                        continue
                    newly = geom.subtract_sets(overlapped, dead_rects)
                    for piece in newly:
                        conn.execute(
                            """
                            INSERT INTO consent_invalidations
                                (consent_id, change_fragment_id, map_change_id, idx,
                                 x1, y1, x2, y2, area_mm2, lost_to_group,
                                 accept_seq, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                consent_id, frec["id"], change_id, inv_idx,
                                *piece, geom.area(piece),
                                frec["new_group_id"] or "__unknown__",
                                event_seq, now,
                            ),
                        )
                        inv_idx += 1
                        dead_rects.append(piece)
                        invalidation_records.append(
                            {
                                "consent_id": consent_id,
                                "order_code": code,
                                "change_fragment_id": frec["id"],
                                "map_version_seq": new_seq,
                                "rect": rect_dict(piece),
                                "area_mm2": geom.area(piece),
                                "old_group_id": frec["old_group_id"],
                                "lost_to_group": frec["new_group_id"],
                            }
                        )

        body = {
            "request_no": request_no,
            "accept_seq": event_seq,
            "map_version_seq": new_seq,
            "changed": len(changes) > 0,
            "change_fragment_count": len(fragment_records),
            "changes": [
                {
                    "change_fragment_id": f["id"],
                    "rect": rect_dict(f["rect"]),
                    "old_group_id": f["old_group_id"],
                    "new_group_id": f["new_group_id"],
                    "area_mm2": geom.area(f["rect"]),
                }
                for f in fragment_records
            ],
            "invalidations": invalidation_records,
            "map": self._map_payload_conn(conn, new_seq),
        }
        return 201, body
