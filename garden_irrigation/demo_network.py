#!/usr/bin/env python3
"""共耕园灌溉后端 —— 停水挂牌与分批复水端到端演示（仅用 Python 标准库）。

默认在本机临时数据库上内嵌启动真实 HTTP 服务，完整演示：

  1. 登记固定管网（水源、常开阀、持续供水点、带正权重的普通用水点），
     两张工单共用同一处水源隔离，各自挂牌、各自解除；
  2. 园方一次签发多条关阀指令，现场回报有“已到位 / 未动作”，重复回报取回
     原结果、冲突回报被拒；
  3. 共享隔离下的**分批复水**：服务在“本批只打开一部分、其他未决动作出现
     任何结果”仍保证挂牌检修管段断水与持续供水的选项中，按保证有水的普通
     用水点总权重择优；
  4. **现场回报延迟**时的办理结果：开阀指令未决期间再次办理复水只能得到空批，
     迟到的“未动作 / 已到位”独立结算后，用水点按实际阀位恢复。

也可指向已运行的服务::

    python -m garden &
    python demo_network.py --base-url http://127.0.0.1:8000

退出码非 0 表示演示中的关键不变量被破坏。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from garden.httpapi import create_server  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ADMIN = "tok-admin-0001"
TEAM_A = "tok-team-a-0002"
WANG = "tok-wang-0005"
RUN_TAG = uuid.uuid4().hex[:8]


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method, path, body=None, token=ADMIN):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}"), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}"), dict(exc.headers)

    def get(self, path, token=ADMIN):
        return self.call("GET", path, token=token)

    def post(self, path, body, token=ADMIN):
        return self.call("POST", path, body=body, token=token)


def title(text):
    print(f"\n\033[1m{'─' * 78}\n{text}\n{'─' * 78}\033[0m")


def step(text):
    print(f"  • {text}")


def ok(text):
    print(f"    \033[32m✓ {text}\033[0m")


def info(text):
    print(f"    {text}")


def expect(cond, good, bad):
    if cond:
        ok(good)
    else:
        print(f"    \033[31m✗ {bad}\033[0m")
        raise AssertionError(bad)


def network_payload():
    """Two branches off one source header H; C1 is the must-keep-wet outlet.

    支路甲: H --V1-- J1 --P1(权重10)
                      J1 --V2-- A1 --(无阀检修管 R1)-- O1(权重7)
    支路乙: H --V3-- J2 --P2(权重20)
                      J2 --V4-- A2 --(无阀检修管 R2)-- O2(权重9)
    """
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
            {"a": "S", "b": "H"},
            {"a": "H", "b": "C1"},
            {"a": "H", "b": "J1", "valve_id": "V1", "state": "open"},
            {"a": "J1", "b": "P1"},
            {"a": "J1", "b": "A1", "valve_id": "V2", "state": "open"},
            {"a": "A1", "b": "O1"},
            {"a": "H", "b": "J2", "valve_id": "V3", "state": "open"},
            {"a": "J2", "b": "P2"},
            {"a": "J2", "b": "A2", "valve_id": "V4", "state": "open"},
            {"a": "A2", "b": "O2"},
        ],
    }


def wet_nodes(c: Client):
    return set(c.get("/api/network")[1]["water"]["wet_nodes"])


def demo(c: Client) -> None:
    title("场景：共享隔离下的分批复水 + 现场回报延迟办理")

    # ---- 1. 登记管网 -----------------------------------------------------
    title("1. 园方登记固定管网（最多 14 阀；初始阀位须满足持续供水）")
    payload = network_payload()
    payload["request_no"] = f"demo-{RUN_TAG}-register"
    st, body, _ = c.post("/api/network", payload)
    expect(st == 201, f"管网登记成功：4 只阀、2 个水源支路、持续供水点 C1",
           f"登记失败: {body}")
    pipes = {p["pipe_id"]: (p["a"], p["b"], p["valve_id"]) for p in body["network"]["pipes"]}
    info("管段编号：" + "; ".join(f"#{pid} {a}-{b}" + (f"({v})" if v else " 无阀")
                                  for pid, (a, b, v) in sorted(pipes.items())))
    r1 = next(pid for pid, (a, b, v) in pipes.items() if (a, b) == ("A1", "O1"))
    r2 = next(pid for pid, (a, b, v) in pipes.items() if (a, b) == ("A2", "O2"))
    info(f"检修管段：R1=#{r1}（A1-O1，工单 WO-A）、R2=#{r2}（A2-O2，工单 WO-B）")
    expect(body["network"]["water"]["critical_supply_ok"],
           "初始状态 C1 持续供水成立，全部节点有水", "初始持续供水不成立")

    # ---- 2. 两张工单，共用同一处水源隔离 --------------------------------
    title("2. 两张工单各自登记须停水检修的无阀管段（共用 H 侧隔离）")
    for code, pid in [("WO-A", r1), ("WO-B", r2)]:
        st, body, _ = c.post("/api/orders", {
            "request_no": f"demo-{RUN_TAG}-order-{code}",
            "code": code,
            "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
            "pipe_ids": [pid],
        }, token=WANG)
        expect(st == 201, f"{code} 登记检修管段 #{pid}", f"工单登记失败: {body}")

    # 挂牌前置条件：尚有阀位世界让检修端点有水 -> 拒绝
    st, body, _ = c.post("/api/network/lockouts",
                         {"request_no": f"demo-{RUN_TAG}-tag-early",
                          "order_code": "WO-A"})
    expect(st == 409 and body["error"]["code"] == "lockout_not_achievable",
           "未隔离时挂牌被拒：仍存在可能阀位使检修端点与水源连通",
           f"应拒绝挂牌: {body}")

    # ---- 3. 一次签发多条关阀指令 ----------------------------------------
    title("3. 园方一次签发 4 条关阀指令（整批任意部分成功仍须维持 C1 供水）")
    st, body, _ = c.post("/api/network/valves/close-batch", {
        "request_no": f"demo-{RUN_TAG}-close-all",
        "valve_ids": ["V1", "V2", "V3", "V4"],
    })
    expect(st == 201, f"整批关阀指令已签发：{[x['command_id'] for x in body['commands']]}",
           f"关阀批次失败: {body}")
    close_cmds = {x["valve_id"]: x["command_id"] for x in body["commands"]}

    # 同一阀不能有两条未决指令
    st, body, _ = c.post("/api/network/valves/close-batch", {
        "request_no": f"demo-{RUN_TAG}-close-dup", "valve_ids": ["V1"]})
    expect(st == 409 and body["error"]["code"] == "valve_has_pending_command",
           "V1 已有未决指令，重复签发被拒", f"应拒绝: {body}")

    # 未决期间挂牌仍被拒（V 可能还在原位）
    st, body, _ = c.post("/api/network/lockouts",
                         {"request_no": f"demo-{RUN_TAG}-tag-pending",
                          "order_code": "WO-A"})
    expect(st == 409 and body["error"]["code"] == "lockout_not_achievable",
           "指令未决时挂牌仍被拒：阀可能尚未到位", f"应拒绝: {body}")

    # ---- 4. 现场回报：到位 / 未动作 / 重复 / 冲突 ------------------------
    title("4. 现场回报：V1 已到位、V2 未动作；重复取原结果、冲突被拒")
    cid_v1 = close_cmds["V1"]
    cid_v2 = close_cmds["V2"]
    st, body, _ = c.post(f"/api/network/commands/{cid_v1}/report",
                         {"request_no": f"demo-{RUN_TAG}-rep-v1", "result": "done"})
    expect(st == 200 and body["command"]["valve_confirmed_state"] == "closed",
           f"V1 回报已到位，确认阀位变 closed（指令 #{cid_v1}）", f"回报失败: {body}")
    st, body, _ = c.post(f"/api/network/commands/{cid_v2}/report",
                         {"request_no": f"demo-{RUN_TAG}-rep-v2-na", "result": "no_action"})
    expect(st == 200 and body["command"]["valve_confirmed_state"] == "open",
           f"V2 回报未动作，确认阀位仍为 open（指令 #{cid_v2}）", f"回报失败: {body}")
    # 冲突回报
    st, body, _ = c.post(f"/api/network/commands/{cid_v2}/report",
                         {"request_no": f"demo-{RUN_TAG}-rep-v2-conflict",
                          "result": "done"})
    expect(st == 409 and body["error"]["code"] == "command_result_conflict",
           "对已结算为 no_action 的指令再报 done，冲突回报被拒", f"应拒绝: {body}")
    # 重复同一回报（新请求号）取回原结果
    st, body, _ = c.post(f"/api/network/commands/{cid_v2}/report",
                         {"request_no": f"demo-{RUN_TAG}-rep-v2-repeat",
                          "result": "no_action"})
    expect(st == 200 and body.get("repeat") is True,
           "重复同一回报取回原结果（repeat=true）", f"重复回报异常: {body}")

    # V2 仍开着，R1 不具备挂牌条件；补一条关阀指令并落实
    st, body, _ = c.post("/api/network/valves/close-batch", {
        "request_no": f"demo-{RUN_TAG}-close-v2-again", "valve_ids": ["V2"]})
    expect(st == 201, "V2 恢复为可关后重新签发关阀指令", f"补签失败: {body}")
    cid_v2b = body["commands"][0]["command_id"]
    st, body, _ = c.post(f"/api/network/commands/{cid_v2b}/report",
                         {"request_no": f"demo-{RUN_TAG}-rep-v2b", "result": "done"})
    expect(body["command"]["valve_confirmed_state"] == "closed",
           "V2 本次回报已到位", f"回报失败: {body}")
    # V3/V4 也落实
    for vid in ("V3", "V4"):
        st, body, _ = c.post(f"/api/network/commands/{close_cmds[vid]}/report",
                             {"request_no": f"demo-{RUN_TAG}-rep-{vid}",
                              "result": "done"})
        expect(st == 200, f"{vid} 回报已到位", f"回报失败: {body}")

    wet = wet_nodes(c)
    expect({"A1", "O1", "A2", "O2", "P1", "P2", "J1", "J2"}.isdisjoint(wet)
           and "C1" in wet,
           "四阀全关后两支路内部全部断水，持续供水点 C1 仍有水",
           f"阀位/有水状态异常: {sorted(wet)}")

    # ---- 5. 两张工单各自挂牌 --------------------------------------------
    title("5. 两张工单各自挂牌（同一处隔离，独立挂牌、独立解除）")
    for code in ("WO-A", "WO-B"):
        st, body, _ = c.post("/api/network/lockouts",
                             {"request_no": f"demo-{RUN_TAG}-tag-{code}",
                              "order_code": code})
        expect(st == 201 and all(x["active"] for x in body["lockouts"]),
               f"{code} 挂牌成功，挂牌从受理起约束复水", f"挂牌失败: {body}")
    st, body, _ = c.post("/api/network/lockouts",
                         {"request_no": f"demo-{RUN_TAG}-tag-a-again",
                          "order_code": "WO-A"})
    expect(st == 200 and body.get("business_replay") is True,
           "WO-A 重复挂牌取回原挂牌（业务重放）", f"重放异常: {body}")

    # 申请人按原规则备齐同意；开工时须已挂牌
    for code in ("WO-A", "WO-B"):
        st, body, _ = c.post(f"/api/orders/{code}/consents",
                             {"request_no": f"demo-{RUN_TAG}-sign-{code}"},
                             token=TEAM_A)
        expect(st == 201, f"{code} 小组签字齐备", f"签字失败: {body}")
    st, body, _ = c.post("/api/orders/WO-A/start",
                         {"request_no": f"demo-{RUN_TAG}-start-a"}, token=WANG)
    expect(st == 200 and body["order"]["status"] == "in_progress",
           "WO-A 已挂牌且同意齐备，申请人开工成功", f"开工失败: {body}")

    # ---- 6. 分批复水（共享隔离，权重择优） -------------------------------
    title("6. 园方办理复水：在所有安全选项中按保证有水权重择优")
    st, body, _ = c.post("/api/network/valves/reopen-batch",
                         {"request_no": f"demo-{RUN_TAG}-reopen-1"})
    expect(st == 201, "复水批次办理成功", f"复水办理失败: {body}")
    info(f"候选阀（已确认关闭且无未决指令）：{body['candidate_valve_ids']}，"
         f"枚举选项数 {body['options_considered']}")
    info(f"选中开阀：{body['selected_valve_ids']}")
    info(f"能保证有水的普通用水点："
         f"{[(o['node_id'], o['weight']) for o in body['guaranteed_wet_outlets']]}，"
         f"总权重 {body['guaranteed_weight']}")
    expect(body["selected_valve_ids"] == ["V1", "V3"],
           "选中上游阀 V1、V3：恢复 P1/P2，下游阀 V2/V4 继续隔离检修段",
           f"选阀错误: {body['selected_valve_ids']}")
    expect(body["guaranteed_weight"] == 30
           and {o["node_id"] for o in body["guaranteed_wet_outlets"]} == {"P1", "P2"},
           "保证有水总权重 10+20=30（P1、P2），O1/O2 不在其中",
           f"保证供水计算错误: {body}")
    open_cmds = {x["valve_id"]: x["command_id"] for x in body["commands"]}

    # ---- 7. 现场回报延迟时的办理结果 ------------------------------------
    title("7. 现场回报延迟：开阀指令未决期间再次办理复水")
    st, body, _ = c.post("/api/network/valves/reopen-batch",
                         {"request_no": f"demo-{RUN_TAG}-reopen-while-pending"})
    expect(st == 200 and body["selected_valve_ids"] == [] and body["commands"] == [],
           "V1/V3 各有未决开阀指令，不再是候选；V2/V4 受挂牌约束，只能办理空批",
           f"延迟期间复水结果异常: {body}")
    info(f"空批的保证有水权重为 {body['guaranteed_weight']}（当前确认阀位下无普通用水点有水）")

    # 迟到回报独立发生：V1 未动作、V3 已到位
    st, body, _ = c.post(f"/api/network/commands/{open_cmds['V1']}/report",
                         {"request_no": f"demo-{RUN_TAG}-open-v1-na",
                          "result": "no_action"})
    expect(body["command"]["valve_confirmed_state"] == "closed",
           "迟到回报：V1 未动作，确认仍关闭", f"回报异常: {body}")
    st, body, _ = c.post(f"/api/network/commands/{open_cmds['V3']}/report",
                         {"request_no": f"demo-{RUN_TAG}-open-v3-done",
                          "result": "done"})
    expect(body["command"]["valve_confirmed_state"] == "open",
           "迟到回报：V3 已到位，确认打开", f"回报异常: {body}")
    wet = wet_nodes(c)
    expect("P2" in wet and "P1" not in wet and "O1" not in wet and "O2" not in wet
           and "C1" in wet,
           "实际阀位决定有水点：P2 恢复、P1 仍停、O1/O2 检修段保持断水、C1 持续供水",
           f"有水状态异常: {sorted(wet)}")

    # V1 现在重新成为候选，再办一次复水把 P1 也恢复（P2 已随 V3 到位而有水）
    st, body, _ = c.post("/api/network/valves/reopen-batch",
                         {"request_no": f"demo-{RUN_TAG}-reopen-v1-again"})
    expect(st == 201 and body["selected_valve_ids"] == ["V1"]
           and body["guaranteed_weight"] == 30
           and {o["node_id"] for o in body["guaranteed_wet_outlets"]} == {"P1", "P2"},
           "V1 结算后再次办理，单独选 V1；P2 已稳定有水，本次保证集合为 P1+P2（权重 30）",
           f"复水异常: {body}")
    cid = body["commands"][0]["command_id"]
    st, body, _ = c.post(f"/api/network/commands/{cid}/report",
                         {"request_no": f"demo-{RUN_TAG}-open-v1-done",
                          "result": "done"})
    expect(body["command"]["valve_confirmed_state"] == "open", "V1 开阀到位", str(body))

    # ---- 8. 完工解除各自挂牌，约束放开 ----------------------------------
    title("8. 完工解除本工单挂牌；另一工单的挂牌继续约束复水")
    st, body, _ = c.post("/api/orders/WO-A/complete",
                         {"request_no": f"demo-{RUN_TAG}-complete-a"}, token=WANG)
    expect(st == 200 and body["released_lockouts"] == 1,
           "WO-A 完工，解除它自己的 1 个挂牌", f"完工异常: {body}")
    order_b = c.get("/api/orders/WO-B", token=WANG)[1]["order"]
    expect(all(x["active"] for x in order_b["lockouts"]),
           "WO-B 的挂牌不受影响，仍约束 R2 复水", "挂牌隔离失效")

    st, body, _ = c.post("/api/network/valves/reopen-batch",
                         {"request_no": f"demo-{RUN_TAG}-reopen-b-locked"})
    expect("V4" not in body["selected_valve_ids"],
           "WO-B 仍挂牌：下游隔离阀 V4 绝不被打开（R2 两端保持断水）",
           f"选阀违反挂牌约束: {body['selected_valve_ids']}")

    st, body, _ = c.post("/api/orders/WO-B/start",
                         {"request_no": f"demo-{RUN_TAG}-start-b"}, token=WANG)
    expect(st == 200, "WO-B 开工", str(body))
    st, body, _ = c.post("/api/orders/WO-B/complete",
                         {"request_no": f"demo-{RUN_TAG}-complete-b"}, token=WANG)
    expect(st == 200 and body["released_lockouts"] == 1,
           "WO-B 完工并解除挂牌", str(body))
    st, body, _ = c.post("/api/network/valves/reopen-batch",
                         {"request_no": f"demo-{RUN_TAG}-reopen-final"})
    expect(st == 201 and body["selected_valve_ids"] == ["V4"]
           and {o["node_id"] for o in body["guaranteed_wet_outlets"]}
               == {"O2", "P1", "P2"},
           "全部挂牌解除后，仅剩的候选 V4 可开，末端 O2 恢复；保证集合 O2/P1/P2",
           f"最终复水异常: {body}")
    info(f"最终保证有水权重 {body['guaranteed_weight']}，用水点 "
         f"{[o['node_id'] for o in body['guaranteed_wet_outlets']]}")

    # 受理台账
    st, body, _ = c.get("/api/events?limit=12")
    info("最近受理台账（events.seq 即完整受理顺序，倒序）：")
    for e in body["events"][:12]:
        info(f"  seq={e['seq']:<3} {e['kind']:<20} {e.get('actor_id') or '-':<16} "
             f"{e.get('target') or ''}")


def main() -> int:
    parser = argparse.ArgumentParser(description="停水挂牌与分批复水演示")
    parser.add_argument("--base-url", help="指向已运行的 HTTP 服务；默认内嵌临时服务")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--db", help="内嵌服务 SQLite 路径（默认临时目录）")
    args = parser.parse_args()

    tmpdir = None
    httpd = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        c = Client(base)
        print(f"连接已有服务: {base}")
    else:
        db_path = args.db or os.path.join(tempfile.mkdtemp(prefix="garden-demo-net-"), "garden.db")
        if not args.db:
            tmpdir = os.path.dirname(db_path)
        httpd, _service = create_server(db_path, "127.0.0.1", args.port)
        threading.Thread(target=httpd.serve_forever, name="demo-net-server",
                         daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        c = Client(base)
        print(f"内嵌演示服务: {base}  (数据库 {db_path})")

    try:
        st, health, _ = c.get("/api/health")
        assert st == 200 and health["ok"], health
        print(f"健康检查通过：SQLite {health['sqlite']}")
        demo(c)
        title("演示完成：挂牌隔离、分批复水与延迟回报的全部不变量均通过")
        print("  并发受理、请求号幂等、重启持久化等另见 tests/test_network.py。")
        return 0
    except AssertionError as exc:
        print(f"\n\033[31m演示失败: {exc}\033[0m", file=sys.stderr)
        return 1
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            if tmpdir:
                import shutil
                shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
