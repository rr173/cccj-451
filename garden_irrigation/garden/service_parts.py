"""Spare-part batch operations: arrivals, issue/return to work orders,
install/replace at pipe positions, recalls and the completion guard.

All quantities are positive integer pieces.  Stock is an append-only signed
ledger (``part_stock_ledger``) with four buckets whose signed changes always
sum to zero; the available/quarantined split of warehouse stock is derived at
read time from the batch's current recall flag, so later arrivals and returns
of a recalled batch are automatically isolated without extra bookkeeping.

Every mutation runs through the same serialized idempotent machinery as the
map/network operations: one process write lock plus one ``BEGIN IMMEDIATE``
transaction gives a total acceptance order (``events.seq``), and all state
survives a restart from the SQLite file.
"""

from __future__ import annotations

from typing import Any

from .db import utc_now_iso
from .service_core import ApiError

MAX_LINE_ITEMS = 500
MAX_TEXT_LEN = 128


def _positive_int(raw: Any, name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ApiError(400, "invalid_quantity", f"{name} 必须是正整数件")
    return raw


def _text(raw: Any, name: str, *, required: bool = True) -> str | None:
    if raw is None:
        if required:
            raise ApiError(400, "invalid_field", f"{name} 不能为空")
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError(400, "invalid_field", f"{name} 必须是非空字符串")
    value = raw.strip()
    if len(value) > MAX_TEXT_LEN:
        raise ApiError(400, "field_too_long", f"{name} 最长 {MAX_TEXT_LEN} 字符")
    return value


def _position_no(raw: Any, name: str) -> str:
    # 安装位编号接受正整数或非空字符串，统一以字符串持久化、识别位置。
    if isinstance(raw, bool) or raw is None:
        raise ApiError(400, "invalid_position_no", f"{name} 必须是整数或非空字符串")
    if isinstance(raw, int):
        if raw <= 0:
            raise ApiError(400, "invalid_position_no", f"{name} 必须是正整数")
        return str(raw)
    if isinstance(raw, str) and raw.strip():
        value = raw.strip()
        if len(value) > MAX_TEXT_LEN:
            raise ApiError(400, "field_too_long", f"{name} 最长 {MAX_TEXT_LEN} 字符")
        return value
    raise ApiError(400, "invalid_position_no", f"{name} 必须是整数或非空字符串")


class PartsMixin:
    # ----------------------------------------------------------- stock math
    def _stock_totals(self, conn, batch_no: str) -> dict[str, int]:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(warehouse_change), 0) AS warehouse,
                   COALESCE(SUM(held_change), 0)      AS held,
                   COALESCE(SUM(installed_change), 0) AS installed,
                   COALESCE(SUM(scrapped_change), 0)  AS scrapped,
                   COALESCE(SUM(warehouse_change + held_change
                                + installed_change + scrapped_change), 0) AS chk
              FROM part_stock_ledger WHERE batch_no = ?
            """,
            (batch_no,),
        ).fetchone()
        return {
            "warehouse": int(row["warehouse"]),
            "held": int(row["held"]),
            "installed": int(row["installed"]),
            "scrapped": int(row["scrapped"]),
            "check": int(row["chk"]),
        }

    def _arrived_total(self, conn, batch_no: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(warehouse_change), 0) AS n "
            "FROM part_stock_ledger WHERE batch_no = ? AND movement_type = 'arrival'",
            (batch_no,),
        ).fetchone()
        return int(row["n"])

    def _batch_row(self, conn, batch_no: str):
        row = conn.execute(
            "SELECT * FROM part_batches WHERE batch_no = ?", (batch_no,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "batch_not_found", f"批号 {batch_no!r} 不存在")
        return row

    def _category_row(self, conn, category_id: str):
        row = conn.execute(
            "SELECT * FROM part_categories WHERE category_id = ?", (category_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "category_not_found", f"备件品类 {category_id!r} 不存在")
        return row

    def _require_network_for_parts(self, conn) -> None:
        if conn.execute("SELECT 1 FROM network_meta WHERE id = 1").fetchone() is None:
            raise ApiError(
                409, "network_not_registered",
                "备件安装位按管段和编号识别；办理备件业务前园方必须先登记固定管网",
            )

    def _append_ledger(self, conn, *, batch_no: str, movement_type: str,
                       warehouse_change: int, held_change: int,
                       installed_change: int, scrapped_change: int,
                       order_code: str | None, request_no: str,
                       accept_seq: int, note: str | None = None) -> None:
        conn.execute(
            """
            INSERT INTO part_stock_ledger
                (batch_no, movement_type, warehouse_change, held_change,
                 installed_change, scrapped_change, order_code, request_no,
                 accept_seq, created_at, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_no, movement_type, warehouse_change, held_change,
             installed_change, scrapped_change, order_code, request_no,
             accept_seq, utc_now_iso(), note),
        )

    # ------------------------------------------------------- category create
    def apply_create_category(self, conn, actor, request_no: str,
                              payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        category_id = _text(payload.get("category_id"), "category_id")
        name = _text(payload.get("name"), "name")
        existing = conn.execute(
            "SELECT * FROM part_categories WHERE category_id = ?", (category_id,)
        ).fetchone()
        if existing is not None:
            if existing["name"] == name:
                return 200, {
                    "request_no": request_no,
                    "business_replay": True,
                    "message": f"备件品类 {category_id} 已登记，重复登记取回原登记",
                    "category": self._category_payload(conn, category_id),
                }
            raise ApiError(
                409, "category_conflict",
                f"品类编号 {category_id} 已登记为 {existing['name']!r}，"
                "不能以不同名称重复登记",
            )
        event_seq = self._insert_event(
            conn, "part.category_create", actor["actor_id"], request_no,
            f"category:{category_id}", {"name": name},
        )
        conn.execute(
            """
            INSERT INTO part_categories
                (category_id, name, request_no, accept_seq, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (category_id, name, request_no, event_seq, utc_now_iso()),
        )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "category": self._category_payload(conn, category_id),
        }

    # ------------------------------------------------------------- arrivals
    def apply_batch_arrival(self, conn, actor, request_no: str,
                            payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        batch_no = _text(payload.get("batch_no"), "batch_no")
        qty = _positive_int(payload.get("quantity"), "quantity")
        existing = conn.execute(
            "SELECT * FROM part_batches WHERE batch_no = ?", (batch_no,)
        ).fetchone()
        if existing is None:
            # First arrival registers the batch and fixes its category.
            category_id = _text(payload.get("category_id"), "category_id")
            self._category_row(conn, category_id)
            event_seq = self._insert_event(
                conn, "part.batch_arrival", actor["actor_id"], request_no,
                f"batch:{batch_no}",
                {"category_id": category_id, "quantity": qty, "first_arrival": True},
            )
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO part_batches
                    (batch_no, category_id, request_no, accept_seq, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (batch_no, category_id, request_no, event_seq, now),
            )
            self._append_ledger(
                conn, batch_no=batch_no, movement_type="arrival",
                warehouse_change=qty, held_change=0, installed_change=0,
                scrapped_change=0, order_code=None, request_no=request_no,
                accept_seq=event_seq, note="首次到货登记批号",
            )
        else:
            # Same batch may arrive in several deliveries; the category is
            # fixed.  A later arrival of an already-recalled batch goes
            # straight into quarantined warehouse stock (same ledger bucket;
            # the recall flag decides availability).
            if payload.get("category_id") is not None:
                category_id = _text(payload.get("category_id"), "category_id")
                if category_id != existing["category_id"]:
                    raise ApiError(
                        409, "batch_category_fixed",
                        f"批号 {batch_no} 的品类已固定为 {existing['category_id']}，"
                        f"不能改成 {category_id}",
                    )
            event_seq = self._insert_event(
                conn, "part.batch_arrival", actor["actor_id"], request_no,
                f"batch:{batch_no}",
                {"category_id": existing["category_id"], "quantity": qty,
                 "first_arrival": False, "recalled": bool(existing["recalled"])},
            )
            self._append_ledger(
                conn, batch_no=batch_no, movement_type="arrival",
                warehouse_change=qty, held_change=0, installed_change=0,
                scrapped_change=0, order_code=None, request_no=request_no,
                accept_seq=event_seq,
                note=("召回后到货，计入隔离在库" if existing["recalled"]
                      else "分次到货"),
            )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "batch": self.batch_payload(batch_no, conn=conn),
        }

    # --------------------------------------------------------------- issue
    def _parse_line_items(self, conn, payload: str, field: str):
        raw_items = payload.get(field)
        if not isinstance(raw_items, list) or not raw_items:
            raise ApiError(400, "invalid_line_items", f"{field} 必须是非空数组")
        if len(raw_items) > MAX_LINE_ITEMS:
            raise ApiError(400, "too_many_line_items",
                           f"一次最多 {MAX_LINE_ITEMS} 个批次条目")
        items = []
        seen: set[str] = set()
        for i, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_line_items",
                               f"{field}[{i}] 必须是对象")
            batch_no = _text(raw.get("batch_no"), f"{field}[{i}].batch_no")
            qty = _positive_int(raw.get("quantity"), f"{field}[{i}].quantity")
            if batch_no in seen:
                raise ApiError(400, "duplicate_batch_in_request",
                               f"同一请求中批号 {batch_no} 重复；请合并数量")
            seen.add(batch_no)
            items.append({"batch_no": batch_no, "quantity": qty, "index": i})
        return items

    def _unfinished_order(self, conn, code: str):
        order = conn.execute(
            "SELECT * FROM orders WHERE code = ?", (code,)
        ).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")
        if order["status"] not in ("open", "in_progress"):
            raise ApiError(
                409, "order_not_unfinished",
                f"工单 {code} 当前状态为 {order['status']}；"
                "只能向尚未完工(open/in_progress)的工单发料或退料",
                details={"status": order["status"]},
            )
        return order

    def apply_issue_parts(self, conn, actor, request_no: str,
                          payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        code = _text(payload.get("order_code"), "order_code")
        self._unfinished_order(conn, code)
        items = self._parse_line_items(conn, payload, "items")

        # Whole-request validation before any write: every line must hold.
        planned: list[dict[str, Any]] = []
        for item in items:
            batch = self._batch_row(conn, item["batch_no"])
            if batch["recalled"]:
                raise ApiError(
                    409, "batch_recalled",
                    f"批号 {item['batch_no']} 已发布召回，不能再发料",
                    details={"batch_no": item["batch_no"]},
                )
            totals = self._stock_totals(conn, item["batch_no"])
            # Non-recalled batch: every warehouse piece is available stock.
            available = totals["warehouse"]
            if available < item["quantity"]:
                raise ApiError(
                    409, "insufficient_available_stock",
                    f"批号 {item['batch_no']} 可用在库仅 {available} 件，"
                    f"不足本次发料 {item['quantity']} 件；整次发料拒绝",
                    details={"batch_no": item["batch_no"],
                             "available": available,
                             "requested": item["quantity"]},
                )
            planned.append({"batch_no": item["batch_no"],
                            "quantity": item["quantity"],
                            "category_id": batch["category_id"]})

        event_seq = self._insert_event(
            conn, "part.issue", actor["actor_id"], request_no, code,
            {"items": [{"batch_no": p["batch_no"], "quantity": p["quantity"]}
                       for p in planned]},
        )
        for plan in planned:
            self._append_ledger(
                conn, batch_no=plan["batch_no"], movement_type="issue",
                warehouse_change=-plan["quantity"], held_change=plan["quantity"],
                installed_change=0, scrapped_change=0, order_code=code,
                request_no=request_no, accept_seq=event_seq,
            )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "order_code": code,
            "issued": planned,
            "order_holdings": self._order_holdings(conn, code),
        }

    # -------------------------------------------------------------- returns
    def apply_return_parts(self, conn, actor, request_no: str,
                           payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        code = _text(payload.get("order_code"), "order_code")
        self._unfinished_order(conn, code)
        items = self._parse_line_items(conn, payload, "items")

        planned: list[dict[str, Any]] = []
        for item in items:
            self._batch_row(conn, item["batch_no"])  # 404 if unknown
            held = self._order_held_quantity(conn, code, item["batch_no"])
            if held < item["quantity"]:
                raise ApiError(
                    409, "insufficient_held_parts",
                    f"工单 {code} 手上批号 {item['batch_no']} 仅 {held} 件，"
                    f"不足本次退料 {item['quantity']} 件；整次退料拒绝",
                    details={"order_code": code,
                             "batch_no": item["batch_no"],
                             "held": held, "requested": item["quantity"]},
                )
            planned.append({"batch_no": item["batch_no"],
                            "quantity": item["quantity"]})

        event_seq = self._insert_event(
            conn, "part.return", actor["actor_id"], request_no, code,
            {"items": [{"batch_no": p["batch_no"], "quantity": p["quantity"]}
                       for p in planned]},
        )
        for plan in planned:
            # Returns go back to that batch's warehouse bucket and are then
            # handled according to its current recall status (recalled ->
            # quarantined) purely via the batch flag.
            batch = self._batch_row(conn, plan["batch_no"])
            self._append_ledger(
                conn, batch_no=plan["batch_no"], movement_type="return",
                warehouse_change=plan["quantity"], held_change=-plan["quantity"],
                installed_change=0, scrapped_change=0, order_code=code,
                request_no=request_no, accept_seq=event_seq,
                note=("退回召回批，计入隔离在库" if batch["recalled"]
                      else "余料退回在库"),
            )
        return 200, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "order_code": code,
            "returned": planned,
            "order_holdings": self._order_holdings(conn, code),
        }

    def _order_held_quantity(self, conn, code: str, batch_no: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(SUM(held_change), 0) AS n FROM part_stock_ledger "
            "WHERE order_code = ? AND batch_no = ?",
            (code, batch_no),
        ).fetchone()
        return int(row["n"])

    # --------------------------------------------------------------- recall
    def apply_recall_batch(self, conn, actor, request_no: str,
                           payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        batch_no = _text(payload.get("batch_no"), "batch_no")
        reason = payload.get("reason")
        if reason is not None:
            if not isinstance(reason, str):
                raise ApiError(400, "invalid_field", "reason 必须是字符串")
            reason = reason.strip() or None
        batch = self._batch_row(conn, batch_no)
        if batch["recalled"]:
            return 200, {
                "request_no": request_no,
                "business_replay": True,
                "message": f"批号 {batch_no} 已处于召回状态，重复发布取回原召回",
                "batch": self.batch_payload(batch_no, conn=conn),
            }
        event_seq = self._insert_event(
            conn, "part.recall", actor["actor_id"], request_no,
            f"batch:{batch_no}",
            {"category_id": batch["category_id"], "reason": reason},
        )
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE part_batches
               SET recalled = 1, recall_request_no = ?, recall_accept_seq = ?,
                   recall_created_at = ?, recall_reason = ?
             WHERE batch_no = ?
            """,
            (request_no, event_seq, now, reason, batch_no),
        )
        return 200, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "batch": self.batch_payload(batch_no, conn=conn),
        }

    # ------------------------------------------------------------- installs
    def apply_install_parts(self, conn, actor, request_no: str,
                            payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        code = _text(payload.get("order_code"), "order_code")
        order = conn.execute(
            "SELECT * FROM orders WHERE code = ?", (code,)
        ).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")
        if order["applicant_id"] != actor["actor_id"]:
            raise ApiError(
                403, "not_order_owner",
                f"只有工单申请人 {order['applicant_id']} 本人可以登记安装/换件",
            )
        if order["status"] != "in_progress":
            raise ApiError(
                409, "order_not_in_progress",
                f"工单 {code} 当前状态为 {order['status']}；"
                "只有施工中(in_progress)工单可以登记安装/换件",
                details={"status": order["status"]},
            )
        self._require_network_for_parts(conn)

        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list) or not raw_entries:
            raise ApiError(400, "invalid_entries", "entries 必须是非空数组")
        if len(raw_entries) > MAX_LINE_ITEMS:
            raise ApiError(400, "too_many_entries",
                           f"一次最多登记 {MAX_LINE_ITEMS} 个安装位")

        repair_pipe_ids = {
            r["pipe_id"] for r in conn.execute(
                "SELECT pipe_id FROM order_pipes WHERE order_code = ?", (code,)
            ).fetchall()
        }
        if not repair_pipe_ids:
            raise ApiError(
                409, "order_has_no_repair_pipes",
                f"工单 {code} 没有登记检修管段；安装位按管段和编号识别，"
                "请先在工单上登记检修管段",
            )
        pipe_rows = conn.execute(
            "SELECT pipe_id, node_a, node_b, valve_id FROM network_pipes"
        ).fetchall()
        pipe_by_id = {r["pipe_id"]: r for r in pipe_rows}

        # Normalize and validate the whole batch first; any failure rejects
        # everything (no partial install).
        parsed: list[dict[str, Any]] = []
        seen_positions: set[tuple[int, str]] = set()
        seen_batches: dict[str, int] = {}
        for i, raw in enumerate(raw_entries):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_entries", f"entries[{i}] 必须是对象")
            if "expected_record_id" not in raw:
                raise ApiError(
                    400, "missing_expected_record_id",
                    f"entries[{i}] 必须给出 expected_record_id；空位明确写 null",
                )
            pipe_id = raw.get("pipe_id")
            if isinstance(pipe_id, bool) or not isinstance(pipe_id, int):
                raise ApiError(400, "invalid_pipe_id",
                               f"entries[{i}].pipe_id 必须是整数管段编号")
            if pipe_id not in pipe_by_id:
                raise ApiError(400, "unknown_pipe_id",
                               f"entries[{i}] 管段 #{pipe_id} 不存在于已登记管网")
            if pipe_id not in repair_pipe_ids:
                raise ApiError(
                    409, "pipe_outside_order_scope",
                    f"管段 #{pipe_id} 不在工单 {code} 的检修管段范围内；"
                    "整批安装拒绝",
                    details={"order_code": code, "pipe_id": pipe_id,
                             "repair_pipe_ids": sorted(repair_pipe_ids)},
                )
            position_no = _position_no(raw.get("position_no"),
                                       f"entries[{i}].position_no")
            pos_key = (pipe_id, position_no)
            if pos_key in seen_positions:
                raise ApiError(400, "duplicate_position_in_request",
                               f"同一请求中安装位 (#{pipe_id}, {position_no}) 重复")
            seen_positions.add(pos_key)

            batch_no = _text(raw.get("batch_no"), f"entries[{i}].batch_no")
            batch = self._batch_row(conn, batch_no)
            if batch["recalled"]:
                raise ApiError(
                    409, "batch_recalled",
                    f"批号 {batch_no} 已召回，不能再安装（含已发到工单手上的件）",
                    details={"batch_no": batch_no},
                )
            # 每批每个位置全历史至多操作一次。
            prior = conn.execute(
                "SELECT record_id FROM installed_parts "
                "WHERE batch_no = ? AND pipe_id = ? AND position_no = ?",
                (batch_no, pipe_id, position_no),
            ).fetchone()
            if prior is not None:
                raise ApiError(
                    409, "batch_position_already_operated",
                    f"批号 {batch_no} 在安装位 (#{pipe_id}, {position_no}) "
                    "已操作过；每批每个位置至多操作一次",
                    details={"batch_no": batch_no, "pipe_id": pipe_id,
                             "position_no": position_no,
                             "existing_record_id": prior["record_id"]},
                )
            seen_batches[batch_no] = seen_batches.get(batch_no, 0) + 1

            expected = raw["expected_record_id"]
            if expected is not None and (
                isinstance(expected, bool) or not isinstance(expected, int)
            ):
                raise ApiError(
                    400, "invalid_expected_record_id",
                    f"entries[{i}].expected_record_id 必须是整数记录号或 null",
                )
            current = conn.execute(
                "SELECT * FROM installed_parts "
                "WHERE pipe_id = ? AND position_no = ? AND status = 'installed'",
                (pipe_id, position_no),
            ).fetchone()

            if expected is None:
                if current is not None:
                    raise ApiError(
                        409, "position_not_empty",
                        f"安装位 (#{pipe_id}, {position_no}) 预期为空，"
                        f"但当前装有记录 #{current['record_id']}（批号 "
                        f"{current['batch_no']}）；整批拒绝",
                        details={"pipe_id": pipe_id, "position_no": position_no,
                                 "actual_record_id": current["record_id"]},
                    )
            else:
                if current is None:
                    raise ApiError(
                        409, "expected_record_mismatch",
                        f"安装位 (#{pipe_id}, {position_no}) 当前为空，"
                        f"与预期在装记录 #{expected} 不符；整批拒绝",
                        details={"pipe_id": pipe_id, "position_no": position_no,
                                 "expected_record_id": expected,
                                 "actual_record_id": None},
                    )
                if current["record_id"] != expected:
                    raise ApiError(
                        409, "expected_record_mismatch",
                        f"安装位 (#{pipe_id}, {position_no}) 当前在装记录是 "
                        f"#{current['record_id']}，与预期 #{expected} 不符；"
                        "整批拒绝",
                        details={"pipe_id": pipe_id, "position_no": position_no,
                                 "expected_record_id": expected,
                                 "actual_record_id": current["record_id"]},
                    )
                # 换件须用相同品类。
                if current["category_id"] != batch["category_id"]:
                    raise ApiError(
                        409, "category_mismatch",
                        f"换件品类不符：位置 (#{pipe_id}, {position_no}) 现装品类 "
                        f"{current['category_id']}，新批号 {batch_no} 品类为 "
                        f"{batch['category_id']}；整批拒绝",
                        details={"pipe_id": pipe_id, "position_no": position_no,
                                 "installed_category": current["category_id"],
                                 "new_category": batch["category_id"]},
                    )

            parsed.append({
                "pipe_id": pipe_id, "position_no": position_no,
                "batch_no": batch_no, "category_id": batch["category_id"],
                "expected_record_id": expected,
                "current": dict(current) if current is not None else None,
            })

        # The order must hold enough non-recalled pieces of every batch used
        # in this batch of operations.  Recalled batches were already rejected
        # above; here we check quantities against what this order holds.
        needed: dict[str, int] = {}
        for entry in parsed:
            needed[entry["batch_no"]] = needed.get(entry["batch_no"], 0) + 1
        for batch_no, qty_needed in needed.items():
            held = self._order_held_quantity(conn, code, batch_no)
            if held < qty_needed:
                raise ApiError(
                    409, "insufficient_held_parts",
                    f"工单 {code} 手上未召回批号 {batch_no} 仅 {held} 件，"
                    f"本次安装需要 {qty_needed} 件；无法足量取得，整批拒绝",
                    details={"order_code": code, "batch_no": batch_no,
                             "held": held, "needed": qty_needed},
                )

        # All checks passed: the whole batch takes effect together.
        event_seq = self._insert_event(
            conn, "part.install_batch", actor["actor_id"], request_no, code,
            {"entries": [{"pipe_id": e["pipe_id"], "position_no": e["position_no"],
                          "batch_no": e["batch_no"],
                          "expected_record_id": e["expected_record_id"]}
                         for e in parsed]},
        )
        now = utc_now_iso()
        created_records: list[dict[str, Any]] = []
        # Aggregate the stock effects per batch (one ledger row per batch).
        per_batch: dict[str, int] = {}
        for entry in parsed:
            per_batch[entry["batch_no"]] = per_batch.get(entry["batch_no"], 0) + 1
        # Removed pieces belong to the OLD batch of each replaced record.
        old_scrap: dict[str, int] = {}
        for entry in parsed:
            if entry["current"] is not None:
                old_batch = entry["current"]["batch_no"]
                old_scrap[old_batch] = old_scrap.get(old_batch, 0) + 1

        # Free every replaced position FIRST so the active-position unique
        # index allows the new 'installed' row at the same (pipe, position).
        for entry in parsed:
            current = entry["current"]
            if current is not None:
                conn.execute(
                    """
                    UPDATE installed_parts
                       SET status = 'removed', removed_at = ?,
                           removed_accept_seq = ?, removed_by_order_code = ?
                     WHERE record_id = ?
                    """,
                    (now, event_seq, code, current["record_id"]),
                )

        for entry in parsed:
            current = entry["current"]
            cur = conn.execute(
                """
                INSERT INTO installed_parts
                    (batch_no, category_id, pipe_id, position_no, order_code,
                     status, expected_record_id, replaced_record_id, request_no,
                     accept_seq, installed_at)
                VALUES (?, ?, ?, ?, ?, 'installed', ?, ?, ?, ?, ?)
                """,
                (entry["batch_no"], entry["category_id"], entry["pipe_id"],
                 entry["position_no"], code, entry["expected_record_id"],
                 current["record_id"] if current is not None else None,
                 request_no, event_seq, now),
            )
            record_id = int(cur.lastrowid)
            created_records.append({
                "record_id": record_id,
                "pipe_id": entry["pipe_id"],
                "position_no": entry["position_no"],
                "batch_no": entry["batch_no"],
                "category_id": entry["category_id"],
                "action": "replace" if current is not None else "install",
                "expected_record_id": entry["expected_record_id"],
                "replaced_record_id": current["record_id"] if current is not None else None,
                "order_code": code,
                "accept_seq": event_seq,
            })

        # Newly installed pieces leave the order's hands and enter the
        # currently-installed bucket.
        for batch_no, qty in per_batch.items():
            self._append_ledger(
                conn, batch_no=batch_no, movement_type="install",
                warehouse_change=0, held_change=-qty, installed_change=qty,
                scrapped_change=0, order_code=code, request_no=request_no,
                accept_seq=event_seq,
            )
        # Replaced (removed) pieces leave the installed bucket and become
        # registered scrap; they can never be issued to another order.
        for old_batch, qty in old_scrap.items():
            self._append_ledger(
                conn, batch_no=old_batch, movement_type="scrap",
                warehouse_change=0, held_change=0, installed_change=-qty,
                scrapped_change=qty, order_code=code, request_no=request_no,
                accept_seq=event_seq, note="换件拆下，登记为废件",
            )

        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "order_code": code,
            "records": created_records,
            "record_ids": [r["record_id"] for r in created_records],
            "order_holdings": self._order_holdings(conn, code),
        }

    # ----------------------------------------------------------- completion
    def completion_blockers(self, conn, code: str) -> dict[str, Any]:
        """Return reasons the order may not complete (held parts / recalled
        pieces of its own still installed)."""
        holdings = self._order_holdings(conn, code)
        held_total = sum(h["quantity"] for h in holdings)
        active = self._order_active_installs(conn, code)
        recalled_active = [a for a in active if a["batch_recalled"]]
        blockers: list[str] = []
        if held_total:
            blockers.append("held_parts")
        if recalled_active:
            blockers.append("recalled_parts_installed")
        return {
            "blockers": blockers,
            "held_total": held_total,
            "holdings": holdings,
            "recalled_installed": recalled_active,
        }

    # --------------------------------------------------------------- reads
    def list_categories(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT category_id FROM part_categories ORDER BY accept_seq, category_id"
            ).fetchall()
            return {"categories": [self._category_payload(conn, r["category_id"])
                                   for r in rows]}

    def _category_payload(self, conn, category_id: str) -> dict[str, Any]:
        row = self._category_row(conn, category_id)
        batch_rows = conn.execute(
            "SELECT batch_no FROM part_batches WHERE category_id = ? "
            "ORDER BY accept_seq, batch_no",
            (category_id,),
        ).fetchall()
        return {
            "category_id": row["category_id"],
            "name": row["name"],
            "created_at": row["created_at"],
            "accept_seq": row["accept_seq"],
            "batch_count": len(batch_rows),
            "batch_nos": [r["batch_no"] for r in batch_rows],
        }

    def list_batches(self, *, category_id: str | None = None,
                     recalled: bool | None = None) -> dict[str, Any]:
        with self._read_conn() as conn:
            sql = "SELECT batch_no FROM part_batches WHERE 1=1"
            params: list[Any] = []
            if category_id is not None:
                sql += " AND category_id = ?"
                params.append(category_id)
            if recalled is not None:
                sql += " AND recalled = ?"
                params.append(1 if recalled else 0)
            sql += " ORDER BY accept_seq, batch_no"
            rows = conn.execute(sql, params).fetchall()
            return {"batches": [self._batch_payload_conn(conn, r["batch_no"])
                                for r in rows]}

    def batch_payload(self, batch_no: str, conn=None) -> dict[str, Any]:
        if conn is None:
            with self._read_conn() as c:
                return self._batch_payload_conn(c, batch_no)
        return self._batch_payload_conn(conn, batch_no)

    def _batch_payload_conn(self, conn, batch_no: str) -> dict[str, Any]:
        batch = self._batch_row(conn, batch_no)
        totals = self._stock_totals(conn, batch_no)
        arrived = self._arrived_total(conn, batch_no)
        recalled = bool(batch["recalled"])
        # Warehouse split into available / quarantined follows recall state.
        warehouse = totals["warehouse"]
        available = 0 if recalled else warehouse
        quarantined = warehouse if recalled else 0

        held_rows = conn.execute(
            """
            SELECT order_code, COALESCE(SUM(held_change), 0) AS qty
              FROM part_stock_ledger
             WHERE batch_no = ?
             GROUP BY order_code
            HAVING qty > 0
             ORDER BY order_code
            """,
            (batch_no,),
        ).fetchall()
        held_by_order = [
            {"order_code": r["order_code"], "quantity": int(r["qty"])}
            for r in held_rows
        ]

        installed_rows = conn.execute(
            """
            SELECT ip.*, p.node_a, p.node_b, p.valve_id
              FROM installed_parts ip
              JOIN network_pipes p ON p.pipe_id = ip.pipe_id
             WHERE ip.batch_no = ? AND ip.status = 'installed'
             ORDER BY ip.pipe_id, ip.position_no, ip.record_id
            """,
            (batch_no,),
        ).fetchall()
        installed = [
            {
                "record_id": r["record_id"],
                "pipe_id": r["pipe_id"],
                "pipe_endpoints": [r["node_a"], r["node_b"]],
                "valve_id": r["valve_id"],
                "position_no": r["position_no"],
                "order_code": r["order_code"],
                "installed_at": r["installed_at"],
                "accept_seq": r["accept_seq"],
                "batch_recalled": recalled,
            }
            for r in installed_rows
        ]

        removed_rows = conn.execute(
            """
            SELECT ip.record_id, ip.pipe_id, p.node_a, p.node_b,
                   ip.position_no, ip.order_code, ip.installed_at,
                   ip.removed_at, ip.removed_by_order_code,
                   ip.replaced_record_id, ip.expected_record_id, ip.accept_seq
              FROM installed_parts ip
              JOIN network_pipes p ON p.pipe_id = ip.pipe_id
             WHERE ip.batch_no = ? AND ip.status = 'removed'
             ORDER BY ip.removed_accept_seq, ip.record_id
            """,
            (batch_no,),
        ).fetchall()
        removed = [dict(r) for r in removed_rows]

        # 待换清单：当前在装且属于召回批的位置（已拆件自然消失）。
        pending_replacement = [
            {"record_id": r["record_id"], "pipe_id": r["pipe_id"],
             "position_no": r["position_no"], "order_code": r["order_code"]}
            for r in installed_rows if recalled
        ]

        return {
            "batch_no": batch["batch_no"],
            "category_id": batch["category_id"],
            "recalled": recalled,
            "recall": (
                {"request_no": batch["recall_request_no"],
                 "accept_seq": batch["recall_accept_seq"],
                 "created_at": batch["recall_created_at"],
                 "reason": batch["recall_reason"]}
                if recalled else None
            ),
            "created_at": batch["created_at"],
            "register_accept_seq": batch["accept_seq"],
            "quantity": {
                "arrived_total": arrived,
                "warehouse_total": warehouse,
                "available": available,
                "quarantined": quarantined,
                "held_total": totals["held"],
                "installed_total": totals["installed"],
                "scrapped_total": totals["scrapped"],
            },
            "held_by_order": held_by_order,
            "installed": installed,
            "pending_replacement": pending_replacement,
            "removed_records": removed,
        }

    def _order_holdings(self, conn, code: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT sl.batch_no, b.category_id, b.recalled,
                   COALESCE(SUM(sl.held_change), 0) AS qty
              FROM part_stock_ledger sl
              JOIN part_batches b ON b.batch_no = sl.batch_no
             WHERE sl.order_code = ?
             GROUP BY sl.batch_no
            HAVING qty > 0
             ORDER BY sl.batch_no
            """,
            (code,),
        ).fetchall()
        return [
            {"batch_no": r["batch_no"], "category_id": r["category_id"],
             "quantity": int(r["qty"]), "batch_recalled": bool(r["recalled"])}
            for r in rows
        ]

    def _order_active_installs(self, conn, code: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT ip.*, b.recalled AS batch_recalled, p.node_a, p.node_b
              FROM installed_parts ip
              JOIN part_batches b ON b.batch_no = ip.batch_no
              JOIN network_pipes p ON p.pipe_id = ip.pipe_id
             WHERE ip.order_code = ? AND ip.status = 'installed'
             ORDER BY ip.pipe_id, ip.position_no
            """,
            (code,),
        ).fetchall()
        return [
            {"record_id": r["record_id"], "batch_no": r["batch_no"],
             "category_id": r["category_id"], "pipe_id": r["pipe_id"],
             "pipe_endpoints": [r["node_a"], r["node_b"]],
             "position_no": r["position_no"], "installed_at": r["installed_at"],
             "batch_recalled": bool(r["batch_recalled"])}
            for r in rows
        ]

    def order_parts_section(self, conn, code: str) -> dict[str, Any]:
        """Spare-part view embedded into the work-order detail payload."""
        holdings = self._order_holdings(conn, code)
        active = self._order_active_installs(conn, code)
        history_rows = conn.execute(
            """
            SELECT ip.record_id, ip.batch_no, ip.category_id, ip.pipe_id,
                   ip.position_no, ip.status, ip.order_code, ip.expected_record_id,
                   ip.replaced_record_id, ip.installed_at, ip.removed_at,
                   ip.removed_by_order_code, ip.accept_seq,
                   p.node_a, p.node_b
              FROM installed_parts ip
              JOIN network_pipes p ON p.pipe_id = ip.pipe_id
             WHERE ip.order_code = ?
             ORDER BY ip.accept_seq, ip.record_id
            """,
            (code,),
        ).fetchall()
        history = []
        for r in history_rows:
            item = {k: r[k] for k in r.keys()}
            item["pipe_endpoints"] = [r["node_a"], r["node_b"]]
            del item["node_a"]
            del item["node_b"]
            history.append(item)
        blockers = self.completion_blockers(conn, code)
        return {
            "holdings": holdings,
            "held_total": sum(h["quantity"] for h in holdings),
            "active_installs": active,
            "install_history": history,
            "completion_blockers": blockers["blockers"],
        }
