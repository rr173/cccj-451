"""Water settlement service: one billing scheme, versioned meter readings
and responsibility handovers, monthly bills with exact rational
interpolation + largest-remainder fen allocation, correction batches that
issue signed adjustments for already-billed months, and group payments.

Everything mutating goes through the same serialized idempotent machinery as
the other modules (process write lock + ``BEGIN IMMEDIATE`` + request
receipts), so billing / correction / payment concurrency has one total
acceptance order (``events.seq``) and all state survives a restart.
"""

from __future__ import annotations

import json
import time
from fractions import Fraction
from typing import Any

from . import water_settle as ws
from .db import utc_now_iso
from .service_core import ApiError

MAX_BATCH_ITEMS = 1000
MAX_TEXT_LEN = 64


def _meter_id(raw: Any, field: str) -> str:
    if not isinstance(raw, str) or not ws.METER_ID_RE.match(raw):
        raise ApiError(
            400, "invalid_meter_id",
            f"{field} 必须是 1-64 位字母/数字/点/下划线/连字符，且以字母或数字开头",
        )
    return raw


def _group_id(raw: Any, field: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError(400, "invalid_group_id", f"{field} 必须是非空小组编号")
    value = raw.strip()
    if len(value) > MAX_TEXT_LEN:
        raise ApiError(400, "field_too_long", f"{field} 最长 {MAX_TEXT_LEN} 字符")
    return value


def _nonneg_int(raw: Any, field: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ApiError(400, "invalid_reading", f"{field} 必须是非负整数升")
    return raw


def _positive_int(raw: Any, field: str, *, max_value: int = 10**12) -> int:
    if (isinstance(raw, bool) or not isinstance(raw, int)
            or raw <= 0 or raw > max_value):
        raise ApiError(400, "invalid_integer", f"{field} 必须是正整数")
    return raw


class WaterMixin:
    # ------------------------------------------------------------- scheme
    def _scheme_row(self, conn, *, required: bool = True):
        row = conn.execute("SELECT * FROM water_scheme WHERE id = 1").fetchone()
        if row is None and required:
            raise ApiError(
                409, "water_scheme_not_registered",
                "尚未启用用水计费表；请先由园方 admin 调用 "
                "POST /api/water/scheme 启用一套计费表",
            )
        return row

    def _group_actor(self, conn, group_id: str):
        row = conn.execute(
            "SELECT * FROM actors WHERE actor_id = ? AND role = 'group'",
            (group_id,),
        ).fetchone()
        if row is None:
            raise ApiError(
                400, "unknown_group",
                f"付费小组 {group_id!r} 不是已登记的模拟小组身份"
                "（种子身份为 team-a / team-b / team-c）",
            )
        return row

    def _meter_row(self, conn, meter_id: str):
        row = conn.execute(
            "SELECT * FROM water_meters WHERE meter_id = ?", (meter_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "meter_not_found", f"计费表 {meter_id!r} 不存在")
        return row

    def apply_water_scheme(self, conn, actor, request_no: str,
                           payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self._scheme_row(conn, required=False) is not None:
            raise ApiError(
                409, "water_scheme_exists",
                "一套计费表只能启用一次；起始读数与初始责任固定，"
                "之后的抄表补录/更正请走 POST /api/water/corrections",
            )
        if conn.execute(
            "SELECT 1 FROM network_meta WHERE id = 1"
        ).fetchone() is None:
            raise ApiError(
                409, "network_not_registered",
                "分表必须绑定到既有管网中的用水点（network_nodes.kind='outlet'）；"
                "请先由 admin 登记固定管网 POST /api/network",
            )

        start_at = payload.get("start_at")
        if not ws.is_month_boundary(start_at):
            raise ApiError(
                400, "invalid_start_at",
                "start_at 必须是 UTC 月初 00:00:00 的整数秒（如 2026-01-01 "
                "00:00:00Z = 1767225600）",
            )
        start_at = int(start_at)
        start_month = ws.month_label_at(start_at)
        price = _positive_int(payload.get("unit_price_fen"), "unit_price_fen",
                              max_value=10**9)

        master_raw = payload.get("master_meter")
        if not isinstance(master_raw, dict):
            raise ApiError(400, "invalid_scheme", "master_meter 必须是对象")
        master_id = _meter_id(master_raw.get("meter_id"), "master_meter.meter_id")
        master_initial = _nonneg_int(
            master_raw.get("initial_reading"), "master_meter.initial_reading")

        raw_subs = payload.get("sub_meters")
        if not isinstance(raw_subs, list) or not raw_subs:
            raise ApiError(400, "invalid_sub_meters",
                           "sub_meters 必须是非空数组（每块分表绑定一个既有用水点）")
        if len(raw_subs) > MAX_BATCH_ITEMS:
            raise ApiError(400, "too_many_sub_meters",
                           f"一次最多登记 {MAX_BATCH_ITEMS} 块分表")

        outlet_rows = {
            r["node_id"]: r
            for r in conn.execute("SELECT node_id, kind FROM network_nodes")
        }
        meters: list[dict[str, Any]] = [
            {"meter_id": master_id, "role": "master", "outlet_id": None,
             "initial_reading": master_initial, "initial_group_id": None}
        ]
        seen_meter_ids = {master_id}
        seen_outlets: set[str] = set()
        for i, raw in enumerate(raw_subs):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_sub_meters",
                               f"sub_meters[{i}] 必须是对象")
            mid = _meter_id(raw.get("meter_id"), f"sub_meters[{i}].meter_id")
            if mid in seen_meter_ids:
                raise ApiError(400, "duplicate_meter_id",
                               f"表号 {mid} 在本套计费表中重复")
            seen_meter_ids.add(mid)
            outlet_id = _group_id(raw.get("outlet_id"),
                                  f"sub_meters[{i}].outlet_id")
            outlet = outlet_rows.get(outlet_id)
            if outlet is None:
                raise ApiError(
                    404, "outlet_not_found",
                    f"分表 {mid} 绑定的用水点 {outlet_id!r} 不在已登记管网节点中",
                )
            if outlet["kind"] != "outlet":
                raise ApiError(
                    400, "outlet_must_be_water_point",
                    f"节点 {outlet_id} 的类型是 {outlet['kind']}；"
                    "分表只能绑定 kind='outlet' 的用水点",
                )
            if outlet_id in seen_outlets:
                raise ApiError(
                    409, "duplicate_outlet_binding",
                    f"用水点 {outlet_id} 已绑定另一块分表；不同分表必须绑定不同用水点",
                )
            seen_outlets.add(outlet_id)
            initial_reading = _nonneg_int(
                raw.get("initial_reading"),
                f"sub_meters[{i}].initial_reading")
            initial_group = _group_id(
                raw.get("initial_group_id"),
                f"sub_meters[{i}].initial_group_id")
            self._group_actor(conn, initial_group)
            meters.append({
                "meter_id": mid, "role": "sub", "outlet_id": outlet_id,
                "initial_reading": initial_reading,
                "initial_group_id": initial_group,
            })

        event_seq = self._insert_event(
            conn, "water.scheme_enable", actor["actor_id"], request_no,
            f"water-scheme:{start_month}",
            {"start_at": start_at, "start_month": start_month,
             "unit_price_fen": price,
             "master_meter": master_id,
             "sub_meters": [m["meter_id"] for m in meters if m["role"] == "sub"],
             "outlets": sorted(seen_outlets)},
        )
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO water_scheme
                (id, start_at, start_month, unit_price_fen, request_no,
                 accept_seq, created_at)
            VALUES (1, ?, ?, ?, ?, ?, ?)
            """,
            (start_at, start_month, price, request_no, event_seq, now),
        )
        for idx, m in enumerate(meters):
            conn.execute(
                """
                INSERT INTO water_meters
                    (meter_id, meter_role, idx, outlet_id, initial_reading,
                     initial_group_id, request_no, accept_seq, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (m["meter_id"], m["role"], idx, m["outlet_id"],
                 m["initial_reading"], m["initial_group_id"],
                 request_no, event_seq, now),
            )
            # 起始累计读数固定为起算时刻的 version=1 initial 记录。
            conn.execute(
                """
                INSERT INTO water_reading_records
                    (meter_id, at_sec, reading, version, kind, supersedes_id,
                     request_no, accept_seq, created_at)
                VALUES (?, ?, ?, 1, 'initial', NULL, ?, ?, ?)
                """,
                (m["meter_id"], start_at, m["initial_reading"],
                 request_no, event_seq, now),
            )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "scheme": self.scheme_payload(conn),
        }

    # ------------------------------------------------------- versioned state
    def _current_reading_rows(self, conn, meter_id: str):
        return conn.execute(
            """
            SELECT r.* FROM water_reading_records r
             WHERE r.meter_id = ?
               AND r.version = (
                   SELECT MAX(r2.version) FROM water_reading_records r2
                    WHERE r2.meter_id = r.meter_id AND r2.at_sec = r.at_sec)
             ORDER BY r.at_sec, r.record_id
            """,
            (meter_id,),
        ).fetchall()

    def _reading_points(self, conn, meter_id: str):
        rows = self._current_reading_rows(conn, meter_id)
        points = [(r["at_sec"], Fraction(int(r["reading"]))) for r in rows]
        meta = [
            {"record_id": r["record_id"], "version": r["version"],
             "at": r["at_sec"], "reading": int(r["reading"]),
             "kind": r["kind"]}
            for r in rows
        ]
        return meta, points

    def _current_handover_rows(self, conn, meter_id: str):
        return conn.execute(
            """
            SELECT h.* FROM water_handover_records h
             WHERE h.meter_id = ?
               AND h.version = (
                   SELECT MAX(h2.version) FROM water_handover_records h2
                    WHERE h2.meter_id = h.meter_id AND h2.at_sec = h.at_sec)
             ORDER BY h.at_sec, h.record_id
            """,
            (meter_id,),
        ).fetchall()

    def _balance_parts(self, conn, group_id: str) -> dict[str, Any]:
        charged = int(conn.execute(
            "SELECT COALESCE(SUM(amount_fen), 0) AS n FROM water_bill_lines "
            "WHERE party_type = 'group' AND group_id = ?", (group_id,),
        ).fetchone()["n"])
        adjusted = int(conn.execute(
            "SELECT COALESCE(SUM(delta_fen), 0) AS n FROM water_adjustment_lines "
            "WHERE party_type = 'group' AND group_id = ?", (group_id,),
        ).fetchone()["n"])
        paid = int(conn.execute(
            "SELECT COALESCE(SUM(amount_fen), 0) AS n FROM water_payments "
            "WHERE group_id = ?", (group_id,),
        ).fetchone()["n"])
        balance = charged + adjusted - paid
        return {
            "group_id": group_id,
            "charged_fen": charged,
            "adjustment_net_fen": adjusted,
            "paid_fen": paid,
            "balance_fen": balance,
            "arrears_fen": max(balance, 0),
            "credit_fen": max(-balance, 0),
        }

    # ------------------------------------------------------ month settlement
    def _settle_month(self, conn, scheme, month: str) -> dict[str, Any]:
        """Compute the legal settlement for one month from CURRENT state.

        Raises :class:`ApiError` (coverage / per-period master-vs-subs) when
        the month cannot be billed.  All arithmetic is exact ``Fraction``.
        """
        m0, m1 = ws.month_bounds(month)
        if m0 < int(scheme["start_at"]):
            raise ApiError(
                400, "month_before_scheme_start",
                f"月份 {month} 早于统一起算月 {scheme['start_month']}",
            )
        price = int(scheme["unit_price_fen"])
        meter_rows = conn.execute(
            "SELECT * FROM water_meters ORDER BY idx, meter_id"
        ).fetchall()
        master = next((m for m in meter_rows if m["meter_role"] == "master"), None)
        if master is None:  # pragma: no cover - schema guarantees
            raise ApiError(500, "water_scheme_broken", "计费表缺少总表")
        subs = [m for m in meter_rows if m["meter_role"] == "sub"]

        def coverage_or_error(meter, points):
            if not points or points[0][0] > m0 or points[-1][0] < m1:
                have_start = points[0][0] if points else None
                have_end = points[-1][0] if points else None
                raise ApiError(
                    409, "month_reading_coverage_incomplete",
                    f"月份 {month} 要求表 {meter['meter_id']} 的读数覆盖整月 "
                    f"[ {m0}, {m1} )：需要起于 <= {m0}、止于 >= {m1} 的读数；"
                    f"当前最早 {have_start}、最晚 {have_end}；不作读数范围外推算",
                    details={"month": month, "meter_id": meter["meter_id"],
                             "period_start": m0, "period_end": m1,
                             "first_reading_at": have_start,
                             "last_reading_at": have_end},
                )

        master_meta, master_points = self._reading_points(conn, master["meter_id"])
        coverage_or_error(master, master_points)
        master_usage = ws.interval_usage(master_points, m0, m1)

        sub_points: dict[str, list[tuple[int, Fraction]]] = {}
        sub_meta: dict[str, list[dict]] = {}
        handover_snapshot: list[dict[str, Any]] = []
        usage_by_group: dict[str, Fraction] = {}
        segments: list[dict[str, Any]] = []

        for sub in subs:
            meta, points = self._reading_points(conn, sub["meter_id"])
            coverage_or_error(sub, points)
            sub_points[sub["meter_id"]] = points
            sub_meta[sub["meter_id"]] = meta
            ho_rows = self._current_handover_rows(conn, sub["meter_id"])
            ho = [(r["at_sec"], r["group_id"], r["record_id"], r["version"])
                  for r in ho_rows]
            for r in ho_rows:
                handover_snapshot.append({
                    "meter_id": sub["meter_id"],
                    "record_id": r["record_id"], "version": r["version"],
                    "at": r["at_sec"], "group_id": r["group_id"],
                })

            def group_at(t: int, ho_list=ho, initial=sub["initial_group_id"]):
                current = initial
                for at_sec, group_id, _rid, _ver in ho_list:
                    if at_sec <= t:
                        current = group_id
                    else:
                        break
                return current

            breaks = {m0, m1}
            for at_sec, _g, _r, _v in ho:
                if m0 < at_sec < m1:
                    breaks.add(at_sec)
            ordered_breaks = sorted(breaks)
            for a, b in zip(ordered_breaks, ordered_breaks[1:]):
                group_id = group_at(a)
                used = ws.interval_usage(points, a, b)
                usage_by_group[group_id] = (
                    usage_by_group.get(group_id, Fraction(0)) + used)
                segments.append({
                    "meter_id": sub["meter_id"],
                    "outlet_id": sub["outlet_id"],
                    "group_id": group_id,
                    "start_at": a, "end_at": b,
                    "usage_liters": ws.frac_dict(used),
                    "reading_at_start": ws.frac_dict(
                        ws.interpolate_reading(points, a)),
                    "reading_at_end": ws.frac_dict(
                        ws.interpolate_reading(points, b)),
                })

        # "任一时段内分表合计用量超过总表" check on the finest partition
        # induced by every meter's reading timestamps inside the month.
        # Between two consecutive union timestamps every cumulative curve is
        # linear, so a violation over any sub-period implies the whole cell
        # violates (linear difference); checking cells is therefore exact.
        cell_times = {m0, m1}
        all_series = [("master", master_points)] + list(sub_points.items())
        for _mid, points in all_series:
            for at_sec, _val in points:
                if m0 < at_sec < m1:
                    cell_times.add(at_sec)
        cells = sorted(cell_times)
        period_cells: list[dict[str, Any]] = []
        for a, b in zip(cells, cells[1:]):
            u_master = ws.interval_usage(master_points, a, b)
            u_subs = sum(
                (ws.interval_usage(points, a, b)
                 for points in sub_points.values()),
                Fraction(0),
            )
            if u_subs > u_master:
                raise ApiError(
                    409, "sub_meter_exceeds_master_in_period",
                    f"月份 {month} 的时段 [{a}, {b}) 内分表合计用量 "
                    f"{u_subs} 升超过总表用量 {u_master} 升；"
                    "即使全月相抵后有余量，该月也不能出账",
                    details={
                        "month": month, "start_at": a, "end_at": b,
                        "master_usage_liters": ws.frac_dict(u_master),
                        "sub_total_usage_liters": ws.frac_dict(u_subs),
                        "excess_liters": ws.frac_dict(u_subs - u_master),
                    },
                )
            period_cells.append({
                "start_at": a, "end_at": b,
                "master_usage_liters": ws.frac_dict(u_master),
                "sub_total_usage_liters": ws.frac_dict(u_subs),
                "residual_usage_liters": ws.frac_dict(u_master - u_subs),
            })

        # The residual master-minus-subs usage is borne by the garden.
        group_usage_total = sum(usage_by_group.values(), Fraction(0))
        garden_usage = master_usage - group_usage_total
        if garden_usage < 0:  # pragma: no cover - cell check prevents this
            raise ApiError(
                409, "sub_meter_exceeds_master",
                f"月份 {month} 全月分表合计超过总表",
                details={"month": month,
                         "master_usage": ws.frac_dict(master_usage),
                         "sub_total_usage": ws.frac_dict(group_usage_total)})

        usage_by_party: dict[ws.PartyKey, Fraction] = {
            ("group", gid): used for gid, used in usage_by_group.items()
        }
        usage_by_party[("garden", None)] = garden_usage
        alloc = ws.allocate_fees(usage_by_party, price)

        parties_out: list[dict[str, Any]] = []
        ordered_keys = sorted(
            (k for k in alloc["parties"] if k[0] == "group"),
            key=ws.party_order_key,
        ) + [("garden", None)]
        for key in ordered_keys:
            p = alloc["parties"][key]
            parties_out.append({
                "party_type": key[0],
                "group_id": key[1],
                "usage_liters": ws.frac_dict(p["usage"]),
                "exact_fee_fen": ws.frac_dict(p["exact_fee"]),
                "base_fen": p["base_fen"],
                "remainder_fen": ws.frac_dict(p["remainder"]),
                "bonus_fen": p["bonus_fen"],
                "amount_fen": p["amount_fen"],
            })

        readings_snapshot: list[dict[str, Any]] = []
        readings_snapshot.append({"meter_id": master["meter_id"], "records": master_meta})
        for sub in subs:
            readings_snapshot.append(
                {"meter_id": sub["meter_id"], "records": sub_meta[sub["meter_id"]]})

        return {
            "month": month,
            "period_start": m0,
            "period_end": m1,
            "unit_price_fen": price,
            "master_meter_id": master["meter_id"],
            "master_usage": master_usage,
            "master_exact_fee": master_usage * price,
            "alloc": alloc,
            "parties": parties_out,
            "segments": segments,
            "period_cells": period_cells,
            "readings_snapshot": readings_snapshot,
            "handovers_snapshot": handover_snapshot,
        }

    def _snapshot_json(self, result: dict[str, Any]) -> str:
        """JSON-safe audit snapshot of a settlement result."""
        alloc = result["alloc"]
        parties = []
        for key in sorted(alloc["parties"], key=ws.party_order_key):
            p = alloc["parties"][key]
            parties.append({
                "party_type": key[0], "group_id": key[1],
                "usage_liters": ws.frac_dict(p["usage"]),
                "exact_fee_fen": ws.frac_dict(p["exact_fee"]),
                "base_fen": p["base_fen"],
                "remainder_fen": ws.frac_dict(p["remainder"]),
                "bonus_fen": p["bonus_fen"],
                "amount_fen": p["amount_fen"],
            })
        snapshot = {
            "month": result["month"],
            "period_start": result["period_start"],
            "period_end": result["period_end"],
            "unit_price_fen": result["unit_price_fen"],
            "master_meter_id": result["master_meter_id"],
            "master_usage_liters": ws.frac_dict(result["master_usage"]),
            "master_exact_fee_fen": ws.frac_dict(result["master_exact_fee"]),
            "master_fee_floor_fen": alloc["total_floor_fen"],
            "leftover_cents": alloc["leftover_cents"],
            "allocated_total_fen": alloc["allocated_total_fen"],
            "parties": parties,
            "segments": result["segments"],
            "period_cells": result["period_cells"],
            "readings_used": result["readings_snapshot"],
            "handovers_used": result["handovers_snapshot"],
        }
        return json.dumps(snapshot, ensure_ascii=False, sort_keys=True)

    # --------------------------------------------------------------- billing
    def apply_issue_bill(self, conn, actor, request_no: str,
                         payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        scheme = self._scheme_row(conn)
        month = ws.parse_month(payload.get("month"))
        m0, m1 = ws.month_bounds(month)
        if m0 < int(scheme["start_at"]):
            raise ApiError(
                400, "month_before_scheme_start",
                f"只能为起算月 {scheme['start_month']} 及之后的 UTC 自然月出账",
            )
        if conn.execute(
            "SELECT 1 FROM water_bills WHERE month = ?", (month,)
        ).fetchone() is not None:
            raise ApiError(
                409, "bill_already_issued",
                f"月份 {month} 的账单已出；出账后更正请用补正申报，系统会签出调整单",
                details={"month": month},
            )
        # Natural-month order: the start month first, then every previous
        # month must already have a bill.
        if m0 != int(scheme["start_at"]):
            prev = ws.previous_month(month)
            if conn.execute(
                "SELECT 1 FROM water_bills WHERE month = ?", (prev,)
            ).fetchone() is None:
                raise ApiError(
                    409, "bill_order_gap",
                    f"必须按 UTC 自然月顺序出账：出 {month} 前请先出 {prev}",
                    details={"month": month, "required_previous_month": prev},
                )
        now_sec = int(time.time())
        if m1 > now_sec:
            raise ApiError(
                409, "month_not_elapsed",
                f"月份 {month} 在 UTC 下尚未结束（月末边界 {m1} 晚于当前 {now_sec}）；"
                "只能为已过去的月份出账",
                details={"month": month, "period_end": m1, "now": now_sec},
            )

        result = self._settle_month(conn, scheme, month)

        event_seq = self._insert_event(
            conn, "water.bill_issue", actor["actor_id"], request_no,
            f"bill:{month}",
            {"month": month,
             "allocated_total_fen": result["alloc"]["allocated_total_fen"],
             "parties": [{"party_type": p["party_type"],
                          "group_id": p["group_id"],
                          "amount_fen": p["amount_fen"]}
                         for p in result["parties"]]},
        )
        bill_no = f"WB-{month}"
        cur = conn.execute(
            """
            INSERT INTO water_bills
                (bill_no, month, period_start, period_end, unit_price_fen,
                 master_usage_n, master_usage_d, master_exact_fee_n,
                 master_exact_fee_d, master_fee_floor, allocated_total_fen,
                 snapshot_json, request_no, accept_seq, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (bill_no, month, m0, m1, int(scheme["unit_price_fen"]),
             result["master_usage"].numerator, result["master_usage"].denominator,
             result["master_exact_fee"].numerator,
             result["master_exact_fee"].denominator,
             result["alloc"]["total_floor_fen"],
             result["alloc"]["allocated_total_fen"],
             self._snapshot_json(result), request_no, event_seq, utc_now_iso()),
        )
        bill_id = int(cur.lastrowid)
        for idx, p in enumerate(result["parties"]):
            exact = Fraction(p["exact_fee_fen"]["numerator"],
                            p["exact_fee_fen"]["denominator"])
            rem = Fraction(p["remainder_fen"]["numerator"],
                           p["remainder_fen"]["denominator"])
            conn.execute(
                """
                INSERT INTO water_bill_lines
                    (bill_id, party_type, group_id, idx, usage_n, usage_d,
                     exact_fee_n, exact_fee_d, base_fen, remainder_n, remainder_d,
                     bonus_fen, amount_fen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (bill_id, p["party_type"], p["group_id"], idx,
                 p["usage_liters"]["numerator"], p["usage_liters"]["denominator"],
                 exact.numerator, exact.denominator, p["base_fen"],
                 rem.numerator, rem.denominator, p["bonus_fen"],
                 p["amount_fen"]),
            )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "bill": self.bill_payload(conn, bill_id=bill_id)["bill"],
        }

    # ------------------------------------------------------------ correction
    def _resolve_slot_reference(self, conn, table: str, meter_id: str,
                                at_sec: int, raw: dict[str, Any],
                                what: str) -> tuple[Any, int, int | None]:
        """Validate an optional version reference for a versioned slot.

        Returns ``(current_row_or_None, new_version, supersedes_id)``.
        """
        cur = conn.execute(
            f"""
            SELECT * FROM {table}
             WHERE meter_id = ? AND at_sec = ?
               AND version = (SELECT MAX(version) FROM {table}
                               WHERE meter_id = ? AND at_sec = ?)
            """,
            (meter_id, at_sec, meter_id, at_sec),
        ).fetchone()
        exp_ver = raw.get("expected_version")
        exp_rid = raw.get("expected_record_id")
        if exp_ver is not None and (
                isinstance(exp_ver, bool) or not isinstance(exp_ver, int)
                or exp_ver <= 0):
            raise ApiError(400, "invalid_expected_version",
                           f"{what} 的 expected_version 必须是正整数版本号")
        if exp_rid is not None and (
                isinstance(exp_rid, bool) or not isinstance(exp_rid, int)
                or exp_rid <= 0):
            raise ApiError(400, "invalid_expected_record_id",
                           f"{what} 的 expected_record_id 必须是正整数记录号")
        if cur is None:
            if exp_ver is not None or exp_rid is not None:
                raise ApiError(
                    409, "expected_record_mismatch",
                    f"{what}（表 {meter_id}，时刻 {at_sec}）当前没有记录，"
                    "不能引用版本；新抄表/新交接请省略 expected_version 作为补录",
                    details={"meter_id": meter_id, "at": at_sec,
                             "actual_version": None,
                             "actual_record_id": None},
                )
            return None, 1, None
        if exp_ver is None and exp_rid is None:
            raise ApiError(
                409, "correction_reference_required",
                f"更正已有{what}（表 {meter_id}，时刻 {at_sec}）必须引用当前记录版本："
                f"expected_version={cur['version']} 或 expected_record_id="
                f"{cur['record_id']}；若要登记新时刻请使用新的 at",
                details={"meter_id": meter_id, "at": at_sec,
                         "actual_version": cur["version"],
                         "actual_record_id": cur["record_id"]},
            )
        if exp_ver is not None and exp_ver != int(cur["version"]):
            raise ApiError(
                409, "expected_version_mismatch",
                f"引用的记录版本 {exp_ver} 不是 {what}（表 {meter_id}，时刻 "
                f"{at_sec}）的当前版本 {cur['version']}；整份补正拒绝",
                details={"meter_id": meter_id, "at": at_sec,
                         "expected_version": exp_ver,
                         "actual_version": cur["version"],
                         "actual_record_id": cur["record_id"]},
            )
        if exp_rid is not None and exp_rid != int(cur["record_id"]):
            raise ApiError(
                409, "expected_record_mismatch",
                f"引用的记录号 {exp_rid} 不是 {what}（表 {meter_id}，时刻 "
                f"{at_sec}）的当前记录 {cur['record_id']}；整份补正拒绝",
                details={"meter_id": meter_id, "at": at_sec,
                         "expected_record_id": exp_rid,
                         "actual_record_id": cur["record_id"],
                         "actual_version": cur["version"]},
            )
        return cur, int(cur["version"]) + 1, int(cur["record_id"])

    def apply_water_correction(
        self, conn, actor, request_no: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        scheme = self._scheme_row(conn)
        start_at = int(scheme["start_at"])
        raw_readings = payload.get("readings")
        raw_handovers = payload.get("handovers")
        if raw_readings is None and raw_handovers is None:
            raise ApiError(400, "empty_correction",
                           "补正申报必须至少包含 readings 或 handovers 数组")
        if raw_readings is not None and not isinstance(raw_readings, list):
            raise ApiError(400, "invalid_readings", "readings 必须是数组")
        if raw_handovers is not None and not isinstance(raw_handovers, list):
            raise ApiError(400, "invalid_handovers", "handovers 必须是数组")
        n_readings = len(raw_readings or [])
        n_handovers = len(raw_handovers or [])
        if n_readings + n_handovers == 0:
            raise ApiError(400, "empty_correction",
                           "补正申报的 readings/handovers 均为空")
        if n_readings > MAX_BATCH_ITEMS or n_handovers > MAX_BATCH_ITEMS:
            raise ApiError(400, "too_many_correction_items",
                           f"每类补正一次最多 {MAX_BATCH_ITEMS} 条")

        parsed_readings: list[dict[str, Any]] = []
        seen_reading_slots: set[tuple[str, int]] = set()
        for i, raw in enumerate(raw_readings or []):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_readings", f"readings[{i}] 必须是对象")
            meter_id = _meter_id(raw.get("meter_id"), f"readings[{i}].meter_id")
            self._meter_row(conn, meter_id)
            at_sec = ws.validate_epoch_second(raw.get("at"), f"readings[{i}].at")
            if at_sec <= start_at:
                raise ApiError(
                    400, "reading_time_after_start_required",
                    f"readings[{i}] 的抄表时刻必须晚于统一起算时刻 {start_at}"
                    "（起算时刻的起始读数固定）",
                )
            reading = _nonneg_int(raw.get("reading"), f"readings[{i}].reading")
            slot = (meter_id, at_sec)
            if slot in seen_reading_slots:
                raise ApiError(
                    400, "duplicate_reading_slot_in_request",
                    f"同一申报中表 {meter_id} 在时刻 {at_sec} 出现多条读数；"
                    "每个时刻只能有一个有效读数",
                )
            seen_reading_slots.add(slot)
            _cur, new_version, supersedes = self._resolve_slot_reference(
                conn, "water_reading_records", meter_id, at_sec, raw, "读数记录")
            parsed_readings.append({
                "meter_id": meter_id, "at": at_sec, "reading": reading,
                "version": new_version, "supersedes_id": supersedes,
                "action": "correct" if supersedes is not None else "record",
            })

        parsed_handovers: list[dict[str, Any]] = []
        seen_ho_slots: set[tuple[str, int]] = set()
        for i, raw in enumerate(raw_handovers or []):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_handovers", f"handovers[{i}] 必须是对象")
            meter_id = _meter_id(raw.get("meter_id"), f"handovers[{i}].meter_id")
            meter = self._meter_row(conn, meter_id)
            if meter["meter_role"] != "sub":
                raise ApiError(
                    400, "handover_requires_sub_meter",
                    f"交接只针对分表；表 {meter_id} 是总表，付费责任由园方承担",
                )
            at_sec = ws.validate_epoch_second(raw.get("at"), f"handovers[{i}].at")
            if at_sec <= start_at:
                raise ApiError(
                    400, "handover_time_after_start_required",
                    f"handovers[{i}] 的交接时刻必须晚于统一起算时刻 {start_at}"
                    "（各分表的初始责任固定）",
                )
            group_id = _group_id(raw.get("group_id"), f"handovers[{i}].group_id")
            self._group_actor(conn, group_id)
            slot = (meter_id, at_sec)
            if slot in seen_ho_slots:
                raise ApiError(
                    400, "duplicate_handover_slot_in_request",
                    f"同一申报中分表 {meter_id} 在时刻 {at_sec} 出现多条交接；"
                    "同一分表同一时刻至多一条有效交接",
                )
            seen_ho_slots.add(slot)
            _cur, new_version, supersedes = self._resolve_slot_reference(
                conn, "water_handover_records", meter_id, at_sec, raw, "交接记录")
            parsed_handovers.append({
                "meter_id": meter_id, "at": at_sec, "group_id": group_id,
                "version": new_version, "supersedes_id": supersedes,
                "action": "correct" if supersedes is not None else "record",
            })

        # All references and shape checks passed: one acceptance event and
        # the whole batch takes effect together.
        event_seq = self._insert_event(
            conn, "water.correction_batch", actor["actor_id"], request_no,
            "water-correction",
            {"readings": [{"meter_id": r["meter_id"], "at": r["at"],
                           "reading": r["reading"], "version": r["version"],
                           "action": r["action"]} for r in parsed_readings],
             "handovers": [{"meter_id": h["meter_id"], "at": h["at"],
                            "group_id": h["group_id"], "version": h["version"],
                            "action": h["action"]} for h in parsed_handovers]},
        )
        now = utc_now_iso()
        for r in parsed_readings:
            conn.execute(
                """
                INSERT INTO water_reading_records
                    (meter_id, at_sec, reading, version, kind, supersedes_id,
                     request_no, accept_seq, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (r["meter_id"], r["at"], r["reading"], r["version"],
                 "correct" if r["action"] == "correct" else "record",
                 r["supersedes_id"], request_no, event_seq, now),
            )
        for h in parsed_handovers:
            conn.execute(
                """
                INSERT INTO water_handover_records
                    (meter_id, at_sec, group_id, version, supersedes_id,
                     request_no, accept_seq, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (h["meter_id"], h["at"], h["group_id"], h["version"],
                 h["supersedes_id"], request_no, event_seq, now),
            )

        # Post-state full checks: cumulative readings must never decrease
        # along each meter's complete effective series.
        for meter in conn.execute(
            "SELECT meter_id FROM water_meters ORDER BY idx"
        ).fetchall():
            prev_at: int | None = None
            prev_reading: int | None = None
            prev_record: int | None = None
            for r in self._current_reading_rows(conn, meter["meter_id"]):
                if prev_reading is not None and int(r["reading"]) < prev_reading:
                    raise ApiError(
                        409, "reading_cumulative_decreases",
                        f"表 {meter['meter_id']} 申报后完整序列中，时刻 {r['at_sec']} "
                        f"的累计读数 {r['reading']} 低于前一时刻 {prev_at} 的 "
                        f"{prev_reading}（记录 #{prev_record}）；整份补正拒绝",
                        details={"meter_id": meter["meter_id"],
                                 "at": r["at_sec"], "reading": r["reading"],
                                 "previous_at": prev_at,
                                 "previous_reading": prev_reading,
                                 "previous_record_id": prev_record},
                    )
                prev_at = int(r["at_sec"])
                prev_reading = int(r["reading"])
                prev_record = int(r["record_id"])

        # Every already-billed month touched (we conservatively recompute ALL
        # billed months) must still settle legally; otherwise the whole batch
        # is rejected by the savepoint rollback.
        bill_rows = conn.execute(
            "SELECT bill_id, bill_no, month FROM water_bills ORDER BY period_start"
        ).fetchall()
        adjustments: list[dict[str, Any]] = []
        for bill in bill_rows:
            try:
                result = self._settle_month(conn, scheme, bill["month"])
            except ApiError as exc:
                raise ApiError(
                    409, "correction_breaks_billed_month",
                    f"补正后已出账月份 {bill['month']} 不能合法结算"
                    f"（{exc.code}: {exc.message}）；整份补正拒绝，未写入任何记录",
                    details={"month": bill["month"], "bill_no": bill["bill_no"],
                             "reason_code": exc.code,
                             "reason_details": exc.details},
                ) from exc

            net = self._party_net_map(conn, int(bill["bill_id"]))
            new_amounts = {
                key: p["amount_fen"]
                for key, p in result["alloc"]["parties"].items()
            }
            deltas: list[dict[str, Any]] = []
            all_keys = set(net) | set(new_amounts)
            for key in sorted(all_keys, key=ws.party_order_key):
                previous_net = int(net.get(key, 0))
                recomputed = int(new_amounts.get(key, 0))
                delta = recomputed - previous_net
                if delta == 0:
                    continue  # 无变化的金额无需记一笔
                party = result["alloc"]["parties"].get(key)
                deltas.append({
                    "party_type": key[0], "group_id": key[1],
                    "previous_net_fen": previous_net,
                    "recomputed_amount_fen": recomputed,
                    "delta_fen": delta,
                    "usage_liters": (ws.frac_dict(party["usage"]) if party else None),
                    "exact_fee_fen": (ws.frac_dict(party["exact_fee"]) if party else None),
                    "base_fen": party["base_fen"] if party else None,
                    "bonus_fen": party["bonus_fen"] if party else None,
                })
            if not deltas:
                continue

            adj_no = f"WA-{bill['month']}-{event_seq}"
            adj_cur = conn.execute(
                """
                INSERT INTO water_adjustments
                    (adjustment_no, bill_id, month, correction_request_no,
                     accept_seq, recompute_snapshot_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (adj_no, bill["bill_id"], bill["month"], request_no,
                 event_seq, self._snapshot_json(result), utc_now_iso()),
            )
            adj_id = int(adj_cur.lastrowid)
            for d in deltas:
                conn.execute(
                    """
                    INSERT INTO water_adjustment_lines
                        (adjustment_id, party_type, group_id, previous_net_fen,
                         recomputed_amount_fen, delta_fen)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (adj_id, d["party_type"], d["group_id"],
                     d["previous_net_fen"], d["recomputed_amount_fen"],
                     d["delta_fen"]),
                )
            adjustments.append(
                self.adjustment_payload(conn, adjustment_id=adj_id)["adjustment"])

        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "applied": {"readings": len(parsed_readings),
                        "handovers": len(parsed_handovers)},
            "adjustments": adjustments,
            "adjustment_count": len(adjustments),
            "scheme": self.scheme_payload(conn),
        }

    def _party_net_map(self, conn, bill_id: int) -> dict[ws.PartyKey, int]:
        net: dict[ws.PartyKey, int] = {}
        for r in conn.execute(
            "SELECT party_type, group_id, amount_fen FROM water_bill_lines "
            "WHERE bill_id = ?", (bill_id,)
        ).fetchall():
            key = (r["party_type"], r["group_id"])
            net[key] = net.get(key, 0) + int(r["amount_fen"])
        for r in conn.execute(
            """
            SELECT l.party_type, l.group_id, l.delta_fen
              FROM water_adjustment_lines l
              JOIN water_adjustments a ON a.adjustment_id = l.adjustment_id
             WHERE a.bill_id = ?
            """,
            (bill_id,),
        ).fetchall():
            key = (r["party_type"], r["group_id"])
            net[key] = net.get(key, 0) + int(r["delta_fen"])
        return net

    # -------------------------------------------------------------- payments
    def apply_register_payment(
        self, conn, actor, request_no: str, payload: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        self._scheme_row(conn)
        group_id = _group_id(payload.get("group_id"), "group_id")
        self._group_actor(conn, group_id)
        amount = _positive_int(payload.get("amount_fen"), "amount_fen",
                               max_value=10**10)
        balance = self._balance_parts(conn, group_id)
        arrears = balance["arrears_fen"]
        if amount > arrears:
            raise ApiError(
                409, "payment_exceeds_arrears",
                f"小组 {group_id} 当前欠费 {arrears} 分（余额 "
                f"{balance['balance_fen']} 分），本次缴款 {amount} 分超过欠费；"
                "金额必须为正整数分且不超过办理时的欠费",
                details={"group_id": group_id,
                         "balance_fen": balance["balance_fen"],
                         "arrears_fen": arrears,
                         "credit_fen": balance["credit_fen"],
                         "requested_fen": amount},
            )
        event_seq = self._insert_event(
            conn, "water.payment", actor["actor_id"], request_no,
            f"payment:{group_id}",
            {"group_id": group_id, "amount_fen": amount,
             "balance_before_fen": balance["balance_fen"]},
        )
        payment_no = f"PAY-{event_seq}"
        cur = conn.execute(
            """
            INSERT INTO water_payments
                (payment_no, group_id, amount_fen, balance_before_fen,
                 request_no, accept_seq, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (payment_no, group_id, amount, balance["balance_fen"],
             request_no, event_seq, utc_now_iso()),
        )
        payment_id = int(cur.lastrowid)
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "payment": self.payment_payload(conn, payment_id=payment_id)["payment"],
            "balance": self._balance_parts(conn, group_id),
        }

    # ---------------------------------------------------------------- reads
    def scheme_payload(self, conn=None) -> dict[str, Any]:
        if conn is None:
            with self._read_conn() as read_conn:
                return self.scheme_payload(read_conn)
        scheme = conn.execute(
            "SELECT * FROM water_scheme WHERE id = 1"
        ).fetchone()
        if scheme is None:
            raise ApiError(404, "water_scheme_not_registered",
                           "用水计费表尚未启用")
        outlet_kinds = {
            r["node_id"]: r["kind"]
            for r in conn.execute("SELECT node_id, kind FROM network_nodes")
        }
        meters: list[dict[str, Any]] = []
        for m in conn.execute(
            "SELECT * FROM water_meters ORDER BY idx, meter_id"
        ).fetchall():
            item = {k: m[k] for k in m.keys()}
            item["current_readings"] = [
                {"record_id": r["record_id"], "version": r["version"],
                 "at": r["at_sec"], "reading": int(r["reading"]),
                 "kind": r["kind"], "request_no": r["request_no"],
                 "accept_seq": r["accept_seq"], "created_at": r["created_at"]}
                for r in self._current_reading_rows(conn, m["meter_id"])
            ]
            if m["meter_role"] == "sub":
                item["outlet_kind"] = outlet_kinds.get(m["outlet_id"])
                item["current_handovers"] = [
                    {"record_id": r["record_id"], "version": r["version"],
                     "at": r["at_sec"], "group_id": r["group_id"],
                     "request_no": r["request_no"], "accept_seq": r["accept_seq"],
                     "created_at": r["created_at"]}
                    for r in self._current_handover_rows(conn, m["meter_id"])
                ]
            meters.append(item)
        return {"scheme": dict(scheme), "meters": meters}

    @staticmethod
    def _line_dict(r) -> dict[str, Any]:
        return {
            "party_type": r["party_type"],
            "group_id": r["group_id"],
            "usage_liters": {"numerator": r["usage_n"],
                             "denominator": r["usage_d"]},
            "exact_fee_fen": {"numerator": r["exact_fee_n"],
                              "denominator": r["exact_fee_d"]},
            "base_fen": r["base_fen"],
            "remainder_fen": {"numerator": r["remainder_n"],
                              "denominator": r["remainder_d"]},
            "bonus_fen": r["bonus_fen"],
            "amount_fen": r["amount_fen"],
        }

    def _bill_row(self, conn, bill_no: str):
        row = conn.execute(
            "SELECT * FROM water_bills WHERE bill_no = ?", (bill_no,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "bill_not_found", f"账单 {bill_no!r} 不存在")
        return row

    def bill_payload(self, conn, *, bill_id: int | None = None,
                     bill_no: str | None = None) -> dict[str, Any]:
        if bill_id is not None:
            b = conn.execute(
                "SELECT * FROM water_bills WHERE bill_id = ?", (bill_id,)
            ).fetchone()
            if b is None:  # pragma: no cover
                raise ApiError(404, "bill_not_found", "账单不存在")
        else:
            b = self._bill_row(conn, bill_no or "")
        lines = conn.execute(
            "SELECT * FROM water_bill_lines WHERE bill_id = ? "
            "ORDER BY idx, line_id", (b["bill_id"],)
        ).fetchall()
        try:
            snapshot = json.loads(b["snapshot_json"])
        except json.JSONDecodeError:  # pragma: no cover
            snapshot = None
        return {"bill": {
            "bill_id": b["bill_id"], "bill_no": b["bill_no"],
            "month": b["month"],
            "period_start": b["period_start"], "period_end": b["period_end"],
            "unit_price_fen": b["unit_price_fen"],
            "master_usage_liters": {"numerator": b["master_usage_n"],
                                    "denominator": b["master_usage_d"]},
            "master_exact_fee_fen": {"numerator": b["master_exact_fee_n"],
                                     "denominator": b["master_exact_fee_d"]},
            "master_fee_floor_fen": b["master_fee_floor"],
            "allocated_total_fen": b["allocated_total_fen"],
            "request_no": b["request_no"], "accept_seq": b["accept_seq"],
            "created_at": b["created_at"],
            "parties": [self._line_dict(r) for r in lines],
            "snapshot": snapshot,
        }}

    def _bill_summary(self, conn, b) -> dict[str, Any]:
        lines = conn.execute(
            "SELECT party_type, group_id, amount_fen, bonus_fen "
            "FROM water_bill_lines WHERE bill_id = ? ORDER BY idx",
            (b["bill_id"],),
        ).fetchall()
        adj_count = conn.execute(
            "SELECT COUNT(*) AS n FROM water_adjustments WHERE bill_id = ?",
            (b["bill_id"],),
        ).fetchone()["n"]
        return {
            "bill_no": b["bill_no"], "month": b["month"],
            "period_start": b["period_start"], "period_end": b["period_end"],
            "unit_price_fen": b["unit_price_fen"],
            "master_fee_floor_fen": b["master_fee_floor"],
            "allocated_total_fen": b["allocated_total_fen"],
            "accept_seq": b["accept_seq"], "created_at": b["created_at"],
            "adjustment_count": int(adj_count),
            "parties": [{"party_type": r["party_type"],
                         "group_id": r["group_id"],
                         "bonus_fen": r["bonus_fen"],
                         "amount_fen": r["amount_fen"]} for r in lines],
        }

    def get_bill(self, bill_no: str, actor) -> dict[str, Any]:
        with self._read_conn() as conn:
            if actor["role"] == "admin":
                return self.bill_payload(conn, bill_no=bill_no)
            if actor["role"] == "group":
                b = self._bill_row(conn, bill_no)
                gid = actor["group_id"]
                line = conn.execute(
                    "SELECT * FROM water_bill_lines WHERE bill_id = ? "
                    "AND party_type = 'group' AND group_id = ?",
                    (b["bill_id"], gid),
                ).fetchone()
                if line is None:
                    raise ApiError(
                        403, "forbidden_group_data",
                        f"小组 {gid} 与账单 {bill_no} 无关；小组只能查本组账单",
                    )
                snapshot = json.loads(b["snapshot_json"])
                return {"bill": {
                    "bill_no": b["bill_no"], "month": b["month"],
                    "period_start": b["period_start"],
                    "period_end": b["period_end"],
                    "unit_price_fen": b["unit_price_fen"],
                    "created_at": b["created_at"],
                    "my_line": self._line_dict(line),
                    "my_segments": [s for s in snapshot.get("segments", [])
                                    if s.get("group_id") == gid],
                }}
            raise ApiError(403, "forbidden_role",
                           "用水账单仅园方或相关管理小组可查")

    def list_bills(self, actor) -> dict[str, Any]:
        with self._read_conn() as conn:
            if actor["role"] == "admin":
                rows = conn.execute(
                    "SELECT * FROM water_bills ORDER BY period_start, bill_id"
                ).fetchall()
                return {"bills": [self._bill_summary(conn, b) for b in rows]}
            if actor["role"] == "group":
                gid = actor["group_id"]
                rows = conn.execute(
                    """
                    SELECT b.*, l.amount_fen AS my_amount, l.base_fen AS my_base,
                           l.bonus_fen AS my_bonus
                      FROM water_bills b
                      JOIN water_bill_lines l ON l.bill_id = b.bill_id
                     WHERE l.party_type = 'group' AND l.group_id = ?
                     ORDER BY b.period_start, b.bill_id
                    """,
                    (gid,),
                ).fetchall()
                return {"group_id": gid, "bills": [
                    {"bill_no": r["bill_no"], "month": r["month"],
                     "period_start": r["period_start"],
                     "period_end": r["period_end"],
                     "unit_price_fen": r["unit_price_fen"],
                     "created_at": r["created_at"],
                     "my_base_fen": r["my_base"],
                     "my_bonus_fen": r["my_bonus"],
                     "my_amount_fen": r["my_amount"]}
                    for r in rows]}
            raise ApiError(403, "forbidden_role",
                           "用水账单仅园方或管理小组可查")

    def adjustment_payload(self, conn, *, adjustment_id: int | None = None,
                           adjustment_no: str | None = None) -> dict[str, Any]:
        if adjustment_id is not None:
            a = conn.execute(
                """
                SELECT a.*, b.bill_no AS bill_no, b.month AS bill_month
                  FROM water_adjustments a
                  JOIN water_bills b ON b.bill_id = a.bill_id
                 WHERE a.adjustment_id = ?
                """,
                (adjustment_id,),
            ).fetchone()
        else:
            a = conn.execute(
                """
                SELECT a.*, b.bill_no AS bill_no, b.month AS bill_month
                  FROM water_adjustments a
                  JOIN water_bills b ON b.bill_id = a.bill_id
                 WHERE a.adjustment_no = ?
                """,
                (adjustment_no,),
            ).fetchone()
        if a is None:
            raise ApiError(404, "adjustment_not_found",
                           f"调整单 {adjustment_no or adjustment_id!r} 不存在")
        lines = conn.execute(
            "SELECT * FROM water_adjustment_lines WHERE adjustment_id = ? "
            "ORDER BY adj_line_id", (a["adjustment_id"],)
        ).fetchall()
        try:
            recomputed = json.loads(a["recompute_snapshot_json"])
        except json.JSONDecodeError:  # pragma: no cover
            recomputed = None
        return {"adjustment": {
            "adjustment_id": a["adjustment_id"],
            "adjustment_no": a["adjustment_no"],
            "bill_no": a["bill_no"], "month": a["month"],
            "correction_request_no": a["correction_request_no"],
            "accept_seq": a["accept_seq"], "created_at": a["created_at"],
            "lines": [{"party_type": r["party_type"],
                       "group_id": r["group_id"],
                       "previous_net_fen": r["previous_net_fen"],
                       "recomputed_amount_fen": r["recomputed_amount_fen"],
                       "delta_fen": r["delta_fen"]} for r in lines],
            "recomputed": recomputed,
        }}

    def list_adjustments(self, actor) -> dict[str, Any]:
        with self._read_conn() as conn:
            if actor["role"] == "admin":
                rows = conn.execute(
                    "SELECT adjustment_no FROM water_adjustments "
                    "ORDER BY accept_seq, adjustment_id"
                ).fetchall()
                return {"adjustments": [
                    self.adjustment_payload(conn, adjustment_no=r["adjustment_no"])
                    for r in rows]}
            if actor["role"] == "group":
                gid = actor["group_id"]
                rows = conn.execute(
                    """
                    SELECT a.adjustment_no, a.month, a.bill_id,
                           a.correction_request_no, a.accept_seq, a.created_at,
                           l.previous_net_fen, l.recomputed_amount_fen,
                           l.delta_fen
                      FROM water_adjustments a
                      JOIN water_adjustment_lines l
                        ON l.adjustment_id = a.adjustment_id
                     WHERE l.party_type = 'group' AND l.group_id = ?
                     ORDER BY a.accept_seq, a.adjustment_id
                    """,
                    (gid,),
                ).fetchall()
                return {"group_id": gid, "adjustments": [dict(r) for r in rows]}
            raise ApiError(403, "forbidden_role",
                           "调整单仅园方或相关管理小组可查")

    def get_adjustment(self, adjustment_no: str, actor) -> dict[str, Any]:
        with self._read_conn() as conn:
            if actor["role"] == "admin":
                return self.adjustment_payload(conn, adjustment_no=adjustment_no)
            if actor["role"] == "group":
                payload = self.adjustment_payload(conn, adjustment_no=adjustment_no)
                gid = actor["group_id"]
                mine = [l for l in payload["adjustment"]["lines"]
                        if l["party_type"] == "group" and l["group_id"] == gid]
                if not mine:
                    raise ApiError(
                        403, "forbidden_group_data",
                        f"小组 {gid} 与调整单 {adjustment_no} 无关",
                    )
                return {"adjustment": {
                    "adjustment_no": payload["adjustment"]["adjustment_no"],
                    "bill_no": payload["adjustment"]["bill_no"],
                    "month": payload["adjustment"]["month"],
                    "correction_request_no":
                        payload["adjustment"]["correction_request_no"],
                    "accept_seq": payload["adjustment"]["accept_seq"],
                    "created_at": payload["adjustment"]["created_at"],
                    "my_line": mine[0],
                }}
            raise ApiError(403, "forbidden_role", "调整单仅园方或管理小组可查")

    def payment_payload(self, conn, *, payment_id: int | None = None,
                        payment_no: str | None = None) -> dict[str, Any]:
        if payment_id is not None:
            r = conn.execute(
                "SELECT * FROM water_payments WHERE payment_id = ?",
                (payment_id,),
            ).fetchone()
        else:
            r = conn.execute(
                "SELECT * FROM water_payments WHERE payment_no = ?",
                (payment_no,),
            ).fetchone()
        if r is None:
            raise ApiError(404, "payment_not_found",
                           f"缴款回执 {payment_no or payment_id!r} 不存在")
        return {"payment": {k: r[k] for k in r.keys()}}

    def list_payments(self, actor, group_id: str | None = None) -> dict[str, Any]:
        with self._read_conn() as conn:
            if actor["role"] == "admin":
                if group_id is not None:
                    group_id = _group_id(group_id, "group_id")
                    self._group_actor(conn, group_id)
                    rows = conn.execute(
                        "SELECT * FROM water_payments WHERE group_id = ? "
                        "ORDER BY payment_id", (group_id,)).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM water_payments ORDER BY payment_id"
                    ).fetchall()
                return {"payments": [dict(r) for r in rows]}
            if actor["role"] == "group":
                gid = actor["group_id"]
                rows = conn.execute(
                    "SELECT * FROM water_payments WHERE group_id = ? "
                    "ORDER BY payment_id", (gid,)).fetchall()
                return {"group_id": gid, "payments": [dict(r) for r in rows]}
            raise ApiError(403, "forbidden_role", "缴款回执仅园方或小组本人可查")

    def get_payment(self, payment_no: str, actor) -> dict[str, Any]:
        with self._read_conn() as conn:
            payload = self.payment_payload(conn, payment_no=payment_no)
            if actor["role"] == "admin":
                return payload
            if actor["role"] == "group":
                if payload["payment"]["group_id"] != actor["group_id"]:
                    raise ApiError(
                        403, "forbidden_group_data",
                        f"小组 {actor['group_id']} 只能查本组缴款回执",
                    )
                return payload
            raise ApiError(403, "forbidden_role", "缴款回执仅园方或小组本人可查")

    def balances_payload(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            groups = [r["actor_id"] for r in conn.execute(
                "SELECT actor_id FROM actors WHERE role = 'group' "
                "ORDER BY actor_id"
            ).fetchall()]
            return {
                "groups": [self._balance_parts(conn, gid) for gid in groups],
                "garden": self._garden_balance(conn),
            }

    def _garden_balance(self, conn) -> dict[str, Any]:
        charged = int(conn.execute(
            "SELECT COALESCE(SUM(amount_fen), 0) AS n FROM water_bill_lines "
            "WHERE party_type = 'garden'").fetchone()["n"])
        adjusted = int(conn.execute(
            "SELECT COALESCE(SUM(delta_fen), 0) AS n "
            "FROM water_adjustment_lines WHERE party_type = 'garden'"
        ).fetchone()["n"])
        return {"party": "garden", "charged_fen": charged,
                "adjustment_net_fen": adjusted,
                "allocated_net_fen": charged + adjusted}

    def my_settlement(self, actor) -> dict[str, Any]:
        if actor["role"] != "group":
            raise ApiError(403, "forbidden_role",
                           "本组结算视图只对 role='group' 的模拟身份开放")
        gid = actor["group_id"]
        with self._read_conn() as conn:
            balance = self._balance_parts(conn, gid)
            bill_rows = conn.execute(
                """
                SELECT b.*, l.amount_fen AS my_amount, l.base_fen AS my_base,
                       l.bonus_fen AS my_bonus
                  FROM water_bills b
                  JOIN water_bill_lines l ON l.bill_id = b.bill_id
                 WHERE l.party_type = 'group' AND l.group_id = ?
                 ORDER BY b.period_start, b.bill_id
                """,
                (gid,),
            ).fetchall()
            bills = [{
                "bill_no": r["bill_no"], "month": r["month"],
                "period_start": r["period_start"],
                "period_end": r["period_end"],
                "unit_price_fen": r["unit_price_fen"],
                "created_at": r["created_at"],
                "my_base_fen": r["my_base"], "my_bonus_fen": r["my_bonus"],
                "my_amount_fen": r["my_amount"],
                "bill_path": f"/api/water/bills/{r['bill_no']}",
            } for r in bill_rows]
            adj_rows = conn.execute(
                """
                SELECT a.adjustment_no, a.bill_id, a.month, b.bill_no AS bill_no,
                       a.correction_request_no, a.accept_seq, a.created_at,
                       l.previous_net_fen, l.recomputed_amount_fen, l.delta_fen
                  FROM water_adjustments a
                  JOIN water_adjustment_lines l
                    ON l.adjustment_id = a.adjustment_id
                  JOIN water_bills b ON b.bill_id = a.bill_id
                 WHERE l.party_type = 'group' AND l.group_id = ?
                 ORDER BY a.accept_seq, a.adjustment_id
                """,
                (gid,),
            ).fetchall()
            adjustments = [dict(r) for r in adj_rows]
            payment_rows = conn.execute(
                "SELECT * FROM water_payments WHERE group_id = ? ORDER BY payment_id",
                (gid,),
            ).fetchall()
            payments = [dict(r) for r in payment_rows]
            return {
                "group_id": gid,
                "balance": balance,
                "bills": bills,
                "adjustments": adjustments,
                "payments": payments,
            }
