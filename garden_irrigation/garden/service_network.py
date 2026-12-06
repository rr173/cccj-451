"""Pipe-network operations: registration, valve command batches, field
reports, lockout tagging (停水挂牌) and guaranteed-safe reopen batches
(分批复水).

All operations run inside the same serialized idempotent mutation machinery as
the map/order operations, so concurrent issuance / reports / tagging / starts /
completions take effect in one total acceptance order (``events.seq``) and
survive process restarts from the SQLite file.
"""

from __future__ import annotations

import re
from typing import Any

from . import network as net
from .db import utc_now_iso
from .service_core import ApiError

LOCAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_VALVES = 14


class NetworkMixin:
    # ------------------------------------------------------------- loading
    def _require_network(self, conn):
        meta = conn.execute(
            "SELECT * FROM network_meta WHERE id = 1"
        ).fetchone()
        if meta is None:
            raise ApiError(
                409, "network_not_registered",
                "园方尚未登记固定管网；请先由 admin 调用 POST /api/network",
            )
        return meta

    def _load_network(self, conn) -> dict[str, Any]:
        meta = self._require_network(conn)
        node_rows = conn.execute(
            "SELECT * FROM network_nodes ORDER BY idx"
        ).fetchall()
        pipe_rows = conn.execute(
            "SELECT * FROM network_pipes ORDER BY pipe_id"
        ).fetchall()
        valve_rows = conn.execute(
            "SELECT * FROM network_valves ORDER BY valve_id"
        ).fetchall()
        nodes = [dict(r) for r in node_rows]
        pipes = [dict(r) for r in pipe_rows]
        valves = [dict(r) for r in valve_rows]
        adj = net.build_adjacency(
            [
                {
                    "pipe_id": p["pipe_id"],
                    "a": p["node_a"],
                    "b": p["node_b"],
                    "valve_id": p["valve_id"],
                }
                for p in pipes
            ]
        )
        return {"meta": dict(meta), "nodes": nodes, "pipes": pipes,
                "valves": valves, "adj": adj}

    def _confirmed_positions(self, valves: list[dict[str, Any]]) -> dict[str, str]:
        return {v["valve_id"]: v["confirmed_state"] for v in valves}

    def _pending_commands(self, conn) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM valve_commands WHERE status = 'pending' ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    def _active_lockouts(self, conn) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM lockouts WHERE released_at IS NULL ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------- register
    def apply_register_network(self, conn, actor, request_no: str,
                               payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if conn.execute("SELECT 1 FROM network_meta WHERE id = 1").fetchone():
            raise ApiError(
                409, "network_already_registered",
                "固定管网只登记一次；管网结构不支持在线变更",
            )

        raw_nodes = payload.get("nodes")
        raw_pipes = payload.get("pipes")
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise ApiError(400, "invalid_nodes", "nodes 必须是非空数组")
        if not isinstance(raw_pipes, list) or not raw_pipes:
            raise ApiError(400, "invalid_pipes", "pipes 必须是非空数组")

        nodes: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for i, raw in enumerate(raw_nodes):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_nodes", f"nodes[{i}] 必须是对象")
            node_id = raw.get("node_id")
            if not isinstance(node_id, str) or not LOCAL_ID_RE.match(node_id):
                raise ApiError(
                    400, "invalid_node_id",
                    f"nodes[{i}].node_id 必须是 1-64 位字母/数字/点/下划线/连字符",
                )
            if node_id in seen_ids:
                raise ApiError(400, "duplicate_node_id", f"节点编号重复：{node_id}")
            seen_ids.add(node_id)
            kind = raw.get("kind")
            if kind not in ("source", "outlet", "junction"):
                raise ApiError(
                    400, "invalid_node_kind",
                    f"nodes[{i}].kind 必须是 source / outlet / junction",
                )
            critical = bool(raw.get("critical", False))
            weight = raw.get("weight")
            if kind != "outlet" and (critical or weight is not None):
                raise ApiError(
                    400, "invalid_node_attributes",
                    f"节点 {node_id} 不是用水点，不能携带 critical / weight",
                )
            if critical and weight is not None:
                raise ApiError(
                    400, "invalid_node_attributes",
                    f"持续供水用水点 {node_id} 不设复水权重",
                )
            if not critical and kind == "outlet":
                if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
                    raise ApiError(
                        400, "invalid_outlet_weight",
                        f"普通用水点 {node_id} 必须有正整数 weight",
                    )
            nodes.append(
                {"node_id": node_id, "kind": kind,
                 "critical": 1 if critical else 0,
                 "weight": weight if isinstance(weight, int) and not isinstance(weight, bool) else None}
            )

        sources = [n["node_id"] for n in nodes if n["kind"] == "source"]
        outlets = [n["node_id"] for n in nodes if n["kind"] == "outlet"]
        critical_outlets = [
            n["node_id"] for n in nodes if n["kind"] == "outlet" and n["critical"]
        ]
        if not sources:
            raise ApiError(400, "network_needs_source", "管网至少要有一个供水源")
        if not outlets:
            raise ApiError(400, "network_needs_outlet", "管网至少要有一个用水点")

        pipes: list[dict[str, Any]] = []
        valve_seen: set[str] = set()
        pipe_pairs: set[tuple[str, str]] = set()
        for i, raw in enumerate(raw_pipes):
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_pipes", f"pipes[{i}] 必须是对象")
            a, b = raw.get("a"), raw.get("b")
            if not isinstance(a, str) or not isinstance(b, str) or a == b:
                raise ApiError(
                    400, "invalid_pipe_endpoints",
                    f"pipes[{i}] 必须给出两个不同的已登记节点 a / b",
                )
            if a not in seen_ids or b not in seen_ids:
                raise ApiError(
                    400, "unknown_pipe_node",
                    f"pipes[{i}] 的端点 {a!r}/{b!r} 未在 nodes 中登记",
                )
            pair = tuple(sorted((a, b)))
            if pair in pipe_pairs:
                raise ApiError(
                    400, "duplicate_pipe",
                    f"管段 {a} <-> {b} 重复登记",
                )
            pipe_pairs.add(pair)
            valve_id = raw.get("valve_id")
            state = raw.get("state")
            if valve_id is not None:
                if not isinstance(valve_id, str) or not LOCAL_ID_RE.match(valve_id):
                    raise ApiError(
                        400, "invalid_valve_id",
                        f"pipes[{i}].valve_id 编号非法",
                    )
                if valve_id in valve_seen:
                    raise ApiError(
                        400, "duplicate_valve_id",
                        f"阀门编号重复：{valve_id}（一只阀只能控制一段管）",
                    )
                if state not in ("open", "closed"):
                    raise ApiError(
                        400, "invalid_valve_state",
                        f"阀门 {valve_id} 登记时必须给出已确认开关位置 state=open/closed",
                    )
                valve_seen.add(valve_id)
            elif state is not None:
                raise ApiError(
                    400, "valveless_pipe_state",
                    f"pipes[{i}] 是无阀管段，不能携带 state",
                )
            pipes.append({"idx": i, "a": a, "b": b,
                          "valve_id": valve_id, "state": state})

        if len(valve_seen) > MAX_VALVES:
            raise ApiError(
                400, "too_many_valves",
                f"一套管网最多 {MAX_VALVES} 只阀，本次登记 {len(valve_seen)} 只",
            )

        adj = net.build_adjacency(
            [{"pipe_id": i, "a": p["a"], "b": p["b"],
              "valve_id": p["valve_id"]} for i, p in enumerate(pipes)]
        )
        # Structural connectivity with every valve open.
        reachable_all_open = net.wet_nodes(
            adj, sources, {vid: "open" for vid in valve_seen}
        )
        isolated = [n["node_id"] for n in nodes if n["node_id"] not in reachable_all_open]
        if isolated:
            raise ApiError(
                400, "network_not_connected",
                "所有节点必须能从某个供水源沿管段到达；未连通节点："
                + ", ".join(isolated),
                details={"isolated_nodes": isolated},
            )

        # The registered initial valve positions must already satisfy the
        # continuous-supply requirement.
        initial_positions = {p["valve_id"]: p["state"] for p in pipes if p["valve_id"]}
        initial_wet = net.wet_nodes(adj, sources, initial_positions)
        dry_critical = [n for n in critical_outlets if n not in initial_wet]
        if dry_critical:
            raise ApiError(
                400, "initial_supply_violated",
                "初始阀位必须保证所有持续供水用水点有水；以下用水点初始即缺水："
                + ", ".join(dry_critical),
                details={"dry_critical_outlets": dry_critical},
            )

        event_seq = self._insert_event(
            conn, "network.register", actor["actor_id"], request_no, "network",
            {"nodes": len(nodes), "pipes": len(pipes), "valves": len(valve_seen),
             "critical_outlets": critical_outlets},
        )
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO network_meta (id, request_no, accept_seq, created_at) "
            "VALUES (1, ?, ?, ?)",
            (request_no, event_seq, now),
        )
        for n in nodes:
            conn.execute(
                "INSERT INTO network_nodes (node_id, idx, kind, critical, weight) "
                "VALUES (?, ?, ?, ?, ?)",
                (n["node_id"], next(i for i, x in enumerate(nodes)
                                    if x["node_id"] == n["node_id"]),
                 n["kind"], n["critical"], n["weight"]),
            )
        for p in pipes:
            cur = conn.execute(
                "INSERT INTO network_pipes (pipe_id, idx, node_a, node_b, valve_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (p["idx"], p["idx"], p["a"], p["b"], p["valve_id"]),
            )
            pipe_id = int(cur.lastrowid)
            p["pipe_id"] = pipe_id
        # Stable valve ordering index by valve id.
        for idx, vid in enumerate(sorted(valve_seen)):
            pipe_id = next(p["pipe_id"] for p in pipes if p["valve_id"] == vid)
            state = next(p["state"] for p in pipes if p["valve_id"] == vid)
            conn.execute(
                "INSERT INTO network_valves "
                "(valve_id, idx, pipe_id, confirmed_state) VALUES (?, ?, ?, ?)",
                (vid, idx, pipe_id, state),
            )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "network": self._network_payload_conn(conn),
        }

    # --------------------------------------------------------- close batch
    def apply_close_batch(self, conn, actor, request_no: str,
                          payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        loaded = self._load_network(conn)
        raw_ids = payload.get("valve_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError(
                400, "invalid_valve_ids",
                "valve_ids 必须是非空数组；本批至少签发一条关阀指令",
            )
        if len(raw_ids) != len(set(raw_ids)):
            raise ApiError(400, "duplicate_valve_in_batch", "同一批指令中阀门不得重复")
        valves_by_id = {v["valve_id"]: v for v in loaded["valves"]}
        pending = {c["valve_id"]: c for c in self._pending_commands(conn)}

        targets: list[dict[str, Any]] = []
        for vid in raw_ids:
            if not isinstance(vid, str) or vid not in valves_by_id:
                raise ApiError(400, "unknown_valve", f"阀门 {vid!r} 不存在")
            if vid in pending:
                raise ApiError(
                    409, "valve_has_pending_command",
                    f"阀门 {vid} 已有未决指令 #{pending[vid]['id']}，"
                    "同一阀一次只能有一条未决指令",
                    details={"valve_id": vid,
                             "pending_command_id": pending[vid]["id"]},
                )
            if valves_by_id[vid]["confirmed_state"] != "open":
                raise ApiError(
                    409, "valve_not_open",
                    f"阀门 {vid} 当前已确认关闭，不能再签发关阀指令",
                    details={"valve_id": vid,
                             "confirmed_state": valves_by_id[vid]["confirmed_state"]},
                )
            targets.append(valves_by_id[vid])

        # The batch may execute in any order with any partial success, so the
        # configuration with EVERY target valve closed must keep every
        # must-supply outlet wet (closing more valves can only reduce reach, so
        # this single worst case covers every partial execution).
        positions = self._confirmed_positions(loaded["valves"])
        test_positions = dict(positions)
        for v in targets:
            test_positions[v["valve_id"]] = "closed"
        wet = net.wet_nodes(loaded["adj"], self._source_ids(loaded), test_positions)
        dry_critical = [
            n["node_id"] for n in loaded["nodes"]
            if n["kind"] == "outlet" and n["critical"] and n["node_id"] not in wet
        ]
        if dry_critical:
            raise ApiError(
                409, "continuous_supply_violated",
                "整批关阀即使任意部分成功也必须维持持续供水；全部到位时以下持续供水"
                "用水点会断水，本批拒绝签发：" + ", ".join(dry_critical),
                details={"dry_critical_outlets": dry_critical},
            )

        event_seq = self._insert_event(
            conn, "valve.close_batch", actor["actor_id"], request_no,
            "valves", {"valve_ids": [v["valve_id"] for v in targets], "count": len(targets)},
        )
        now = utc_now_iso()
        created: list[dict[str, Any]] = []
        for v in targets:
            cur = conn.execute(
                """
                INSERT INTO valve_commands
                    (valve_id, action, status, request_no, accept_seq, created_at)
                VALUES (?, 'close', 'pending', ?, ?, ?)
                """,
                (v["valve_id"], request_no, event_seq, now),
            )
            created.append({
                "command_id": int(cur.lastrowid),
                "valve_id": v["valve_id"],
                "action": "close",
                "status": "pending",
                "request_no": request_no,
                "accept_seq": event_seq,
            })
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "commands": created,
        }

    # -------------------------------------------------------------- report
    def apply_command_report(self, conn, actor, request_no: str,
                             payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self._require_network(conn)
        command_id = payload.get("command_id")
        if isinstance(command_id, bool) or not isinstance(command_id, int):
            raise ApiError(400, "invalid_command_id", "command_id 必须是整数指令号")
        result = payload.get("result")
        if result not in ("done", "no_action"):
            raise ApiError(
                400, "invalid_report_result",
                "result 只能是 done（已到指定位置）或 no_action（未动作）",
            )
        command = conn.execute(
            "SELECT * FROM valve_commands WHERE id = ?", (command_id,)
        ).fetchone()
        if command is None:
            raise ApiError(404, "command_not_found", f"指令 #{command_id} 不存在")
        command = dict(command)

        if command["status"] != "pending":
            stored = command["status"]  # done / no_action
            if stored == result:
                return 200, {
                    "request_no": request_no,
                    "repeat": True,
                    "message": "该指令已结算；重复同一回报取回原结果",
                    "command": self._command_payload(conn, command_id),
                }
            raise ApiError(
                409, "command_result_conflict",
                f"指令 #{command_id} 已结算为 {stored}，冲突回报 {result} 被拒绝；"
                "迟到回报只能结算自己的指令",
                details={"command_id": command_id,
                         "stored_result": stored, "requested_result": result},
            )

        event_seq = self._insert_event(
            conn, "valve.report", actor["actor_id"], request_no,
            f"command:{command_id}",
            {"valve_id": command["valve_id"], "action": command["action"],
             "result": result},
        )
        now = utc_now_iso()
        if result == "done":
            target = "closed" if command["action"] == "close" else "open"
            conn.execute(
                "UPDATE network_valves SET confirmed_state = ? WHERE valve_id = ?",
                (target, command["valve_id"]),
            )
        conn.execute(
            "UPDATE valve_commands SET status = ?, settled_at = ?, "
            "settled_accept_seq = ? WHERE id = ?",
            (result, now, event_seq, command_id),
        )
        return 200, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "command": self._command_payload(conn, command_id),
        }

    # -------------------------------------------------------------- tag
    def apply_tag_lockout(self, conn, actor, request_no: str,
                          payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        loaded = self._load_network(conn)
        code = payload.get("order_code")
        if not isinstance(code, str):
            raise ApiError(400, "invalid_order_code", "order_code 必须是工单编号字符串")
        order = conn.execute(
            "SELECT * FROM orders WHERE code = ?", (code,)
        ).fetchone()
        if order is None:
            raise ApiError(404, "order_not_found", f"工单 {code!r} 不存在")
        repair_rows = conn.execute(
            "SELECT pipe_id FROM order_pipes WHERE order_code = ? ORDER BY pipe_id",
            (code,),
        ).fetchall()
        if not repair_rows:
            raise ApiError(
                409, "order_has_no_repair_pipes",
                f"工单 {code} 没有登记须停水检修的无阀管段，无需挂牌",
            )
        repair_pipe_ids = [r["pipe_id"] for r in repair_rows]

        existing = self._active_lockouts(conn)
        mine = [lock for lock in existing if lock["order_code"] == code]
        if mine:
            return 200, {
                "request_no": request_no,
                "business_replay": True,
                "message": "该工单已挂牌且未解除，重复挂牌取回原挂牌",
                "lockouts": self._lockout_payloads(conn, code),
            }

        pipe_by_id = {p["pipe_id"]: p for p in loaded["pipes"]}
        guarded: list[tuple[int, str]] = []
        for pid in repair_pipe_ids:
            pipe = pipe_by_id[pid]
            guarded.append((pid, pipe["node_a"]))
            guarded.append((pid, pipe["node_b"]))

        # "All possible valve positions" means every world still physically
        # possible right now: confirmed positions are fixed, while each pending
        # command may already have moved its valve to the target position or
        # may still leave it at the confirmed one (independent per valve).
        confirmed = self._confirmed_positions(loaded["valves"])
        uncertain = [
            (c["valve_id"], "closed" if c["action"] == "close" else "open")
            for c in self._pending_commands(conn)
        ]
        worlds = net.possible_worlds(confirmed, uncertain)
        bad = net.first_failing_world(
            loaded["adj"], self._source_ids(loaded), worlds, guarded
        )
        if bad is not None:
            world, pipe_id, endpoint = bad
            raise ApiError(
                409, "lockout_not_achievable",
                f"工单 {code} 尚不具备挂牌条件：存在仍可能发生的阀位世界使检修管段 "
                f"#{pipe_id} 的端点 {endpoint} 仍与水源连通。请先签发并落实足够的关阀指令。",
                details={"order_code": code, "pipe_id": pipe_id,
                         "wet_endpoint": endpoint, "possible_world": world},
            )

        event_seq = self._insert_event(
            conn, "lockout.tag", actor["actor_id"], request_no, code,
            {"pipe_ids": repair_pipe_ids, "count": len(repair_pipe_ids)},
        )
        now = utc_now_iso()
        for pid in repair_pipe_ids:
            conn.execute(
                """
                INSERT INTO lockouts
                    (order_code, pipe_id, request_no, accept_seq, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (code, pid, request_no, event_seq, now),
            )
        return 201, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "order_code": code,
            "lockouts": self._lockout_payloads(conn, code),
        }

    # -------------------------------------------------------- reopen batch
    def apply_reopen_batch(self, conn, actor, request_no: str,
                           payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        loaded = self._load_network(conn)
        adj = loaded["adj"]
        sources = self._source_ids(loaded)
        confirmed = self._confirmed_positions(loaded["valves"])
        weight_by_node = {
            n["node_id"]: n["weight"] for n in loaded["nodes"]
            if n["kind"] == "outlet" and not n["critical"]
        }
        normal_outlets = sorted(weight_by_node)
        critical_outlets = [
            n["node_id"] for n in loaded["nodes"]
            if n["kind"] == "outlet" and n["critical"]
        ]

        pending_rows = self._pending_commands(conn)
        pending_map = {c["valve_id"]: c for c in pending_rows}
        # Candidates: confirmed closed AND no pending command of their own.
        candidates = sorted(
            vid for vid, state in confirmed.items()
            if state == "closed" and vid not in pending_map
        )
        other_pending = sorted(pending_map)

        # Every still-binding lockout (挂牌未解除).  Both endpoints of every
        # locked repair pipe must stay disconnected from the sources.
        active = self._active_lockouts(conn)
        pipe_by_id = {p["pipe_id"]: p for p in loaded["pipes"]}
        guarded: set[str] = set()
        for lock in active:
            pipe = pipe_by_id[lock["pipe_id"]]
            guarded.add(pipe["node_a"])
            guarded.add(pipe["node_b"])

        # All worlds still possible given the OTHER pending commands: each may
        # settle at its target position or leave the valve where it is.
        uncertain = [
            (vid, "open" if pending_map[vid]["action"] == "open" else "closed")
            for vid in other_pending
        ]
        worlds = net.possible_worlds(confirmed, uncertain)

        def evaluate(subset: tuple[str, ...]):
            """Return (feasible, guaranteed_wet_node_set).

            The service must stay safe no matter how much of this batch
            actually opens and no matter how the other pending commands
            settle:

            * continuous supply must hold in every configuration; wet nodes
              grow monotonically as valves open, so the driest case (none of
              the batch opens) already bounds every partial and full result;
            * every locked-out, unfinished repair pipe must stay isolated in
              EVERY configuration, including whole-batch success: both of its
              endpoints must remain unreachable from any source;
            * guaranteed-wet outlets are the intersection over worlds of the
              wet sets when the whole batch has opened.
            """
            guaranteed: set[str] | None = None
            for world in worlds:
                # Driest case bounds continuous supply for every partial result.
                wet_zero = net.wet_nodes(adj, sources, world)
                if any(c not in wet_zero for c in critical_outlets):
                    return False, set()
                # Every subset of the batch (partial AND full success) must
                # keep every locked-out repair endpoint dry.
                for mask in range(0, 1 << len(subset)):
                    partial = dict(world)
                    for i, vid in enumerate(subset):
                        if mask & (1 << i):
                            partial[vid] = "open"
                    wet_partial = net.wet_nodes(adj, sources, partial)
                    if any(ep in wet_partial for ep in guarded):
                        return False, set()
                # Whole batch open: continuous supply + guaranteed wetness.
                full = dict(world)
                for vid in subset:
                    full[vid] = "open"
                wet_full = net.wet_nodes(adj, sources, full)
                if any(c not in wet_full for c in critical_outlets):
                    return False, set()
                guaranteed = wet_full if guaranteed is None else guaranteed & wet_full
            return True, guaranteed or set()

        # Enumerate the 2**|candidates| options (at most 2**14).  Empty batch
        # is always considered first and is the fallback.
        best = None  # (weight, -size handled via key, subset tuple, guaranteed)
        diagnostics = None
        for mask in range(1 << len(candidates)):
            subset = tuple(candidates[i] for i in range(len(candidates)) if mask & (1 << i))
            feasible, guaranteed = evaluate(subset)
            if not feasible:
                if not subset and diagnostics is None:
                    diagnostics = self._reopen_diagnostics(
                        worlds, adj, sources, critical_outlets, guarded
                    )
                continue
            weight = sum(weight_by_node[n] for n in guaranteed if n in weight_by_node)
            candidate_record = (weight, len(subset), subset, guaranteed)
            if best is None or (
                candidate_record[0] > best[0]
                or (candidate_record[0] == best[0] and candidate_record[1] < best[1])
                or (candidate_record[0] == best[0] and candidate_record[1] == best[1]
                    and candidate_record[2] < best[2])
            ):
                best = candidate_record

        if best is None:
            raise ApiError(
                409, "no_safe_reopen_option",
                "当前不存在任何安全的复水选项（含空批）：其他未决动作的某种结果会使"
                "持续供水中断，或使挂牌检修管段复水。请先等待未决指令结算。",
                details=diagnostics or {},
            )

        weight, _size, subset, guaranteed = best
        event_seq = self._insert_event(
            conn, "valve.reopen_batch", actor["actor_id"], request_no, "valves",
            {"valve_ids": list(subset),
             "guaranteed_outlets": [n for n in normal_outlets if n in guaranteed],
             "guaranteed_weight": weight},
        )
        now = utc_now_iso()
        commands: list[dict[str, Any]] = []
        for vid in subset:
            cur = conn.execute(
                """
                INSERT INTO valve_commands
                    (valve_id, action, status, request_no, accept_seq, created_at)
                VALUES (?, 'open', 'pending', ?, ?, ?)
                """,
                (vid, request_no, event_seq, now),
            )
            commands.append({
                "command_id": int(cur.lastrowid),
                "valve_id": vid,
                "action": "open",
                "status": "pending",
                "request_no": request_no,
                "accept_seq": event_seq,
            })
        guaranteed_outlets = [
            {"node_id": n, "weight": weight_by_node[n]}
            for n in normal_outlets if n in guaranteed
        ]
        status = 201 if commands else 200
        return status, {
            "request_no": request_no,
            "accept_seq": event_seq,
            "candidate_valve_ids": candidates,
            "options_considered": 1 << len(candidates),
            "selected_valve_ids": list(subset),
            "commands": commands,
            "guaranteed_wet_outlets": guaranteed_outlets,
            "guaranteed_weight": weight,
            "active_lockout_count": len(active),
        }

    def _reopen_diagnostics(self, worlds, adj, sources, critical_outlets,
                            guarded) -> dict[str, Any]:
        for index, world in enumerate(worlds):
            wet = net.wet_nodes(adj, sources, world)
            dry_critical = [c for c in critical_outlets if c not in wet]
            wet_guarded = sorted(ep for ep in guarded if ep in wet)
            if dry_critical or wet_guarded:
                return {"offending_world_index": index,
                        "world_assignment": world,
                        "dry_critical_outlets": dry_critical,
                        "wet_lockout_endpoints": wet_guarded}
        return {}

    # ------------------------------------------------------------- reads
    def _source_ids(self, loaded: dict[str, Any]) -> list[str]:
        return [n["node_id"] for n in loaded["nodes"] if n["kind"] == "source"]

    def network_payload(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            return self._network_payload_conn(conn)

    def _network_payload_conn(self, conn) -> dict[str, Any]:
        meta = conn.execute("SELECT * FROM network_meta WHERE id = 1").fetchone()
        if meta is None:
            return {"registered": False, "nodes": [], "pipes": [], "valves": [],
                    "water": None}
        loaded = self._load_network(conn)
        positions = self._confirmed_positions(loaded["valves"])
        sources = self._source_ids(loaded)
        wet = sorted(net.wet_nodes(loaded["adj"], sources, positions))
        pending = {c["valve_id"]: c for c in self._pending_commands(conn)}
        critical_outlets = [
            n["node_id"] for n in loaded["nodes"]
            if n["kind"] == "outlet" and n["critical"]
        ]
        return {
            "registered": True,
            "created_at": meta["created_at"],
            "register_accept_seq": meta["accept_seq"],
            "nodes": [
                {"node_id": n["node_id"], "kind": n["kind"],
                 "critical": bool(n["critical"]),
                 "weight": n["weight"]}
                for n in loaded["nodes"]
            ],
            "pipes": [
                {"pipe_id": p["pipe_id"], "a": p["node_a"], "b": p["node_b"],
                 "valve_id": p["valve_id"]}
                for p in loaded["pipes"]
            ],
            "valves": [
                {"valve_id": v["valve_id"], "pipe_id": v["pipe_id"],
                 "confirmed_state": v["confirmed_state"],
                 "pending_command": (
                     {"command_id": pending[v["valve_id"]]["id"],
                      "action": pending[v["valve_id"]]["action"]}
                     if v["valve_id"] in pending else None
                 )}
                for v in sorted(loaded["valves"], key=lambda x: x["idx"])
            ],
            "water": {
                "sources": sources,
                "wet_nodes": wet,
                "critical_outlets": critical_outlets,
                "critical_supply_ok": all(c in wet for c in critical_outlets),
            },
        }

    def commands_payload(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            self._require_network(conn)
            rows = conn.execute(
                "SELECT id FROM valve_commands ORDER BY id DESC"
            ).fetchall()
            return {"commands": [self._command_payload(conn, r["id"]) for r in rows]}

    def get_command(self, command_id: int) -> dict[str, Any]:
        with self._read_conn() as conn:
            self._require_network(conn)
            return self._command_payload(conn, command_id)

    def _command_payload(self, conn, command_id: int) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM valve_commands WHERE id = ?", (command_id,)
        ).fetchone()
        if row is None:  # pragma: no cover - internal callers always pass valid id
            raise ApiError(404, "command_not_found", f"指令 #{command_id} 不存在")
        valve = conn.execute(
            "SELECT confirmed_state FROM network_valves WHERE valve_id = ?",
            (row["valve_id"],),
        ).fetchone()
        return {
            "command_id": row["id"],
            "valve_id": row["valve_id"],
            "action": row["action"],
            "target_state": "closed" if row["action"] == "close" else "open",
            "status": row["status"],
            "request_no": row["request_no"],
            "accept_seq": row["accept_seq"],
            "created_at": row["created_at"],
            "settled_at": row["settled_at"],
            "settled_accept_seq": row["settled_accept_seq"],
            "valve_confirmed_state": valve["confirmed_state"],
        }

    def _lockout_payloads(self, conn, code: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM lockouts WHERE order_code = ? ORDER BY id", (code,)
        ).fetchall()
        out = []
        for r in rows:
            out.append({
                "lockout_id": r["id"],
                "order_code": r["order_code"],
                "pipe_id": r["pipe_id"],
                "active": r["released_at"] is None,
                "tagged_at": r["created_at"],
                "tag_accept_seq": r["accept_seq"],
                "released_at": r["released_at"],
                "released_accept_seq": r["released_accept_seq"],
            })
        return out
