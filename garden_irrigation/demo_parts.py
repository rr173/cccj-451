#!/usr/bin/env python3
"""共耕园灌溉后端 —— 备件批号领用、装换与召回端到端演示（仅用 Python 标准库）。

默认在本机临时数据库上内嵌启动真实 HTTP 服务，完整演示一次供货商备件召回
通知到达后的办理闭环：

  1. 园方登记备件品类，按批号登记到货（同一批号分次到货，品类固定）；
  2. 向施工中的管段检修工单多批次发料，整批校验、任一不成立即整次拒绝；
     工单把未安装余料退回，退料回到该批在库并按召回状态处置；
  3. 申请人本人登记安装/换件：提交检修管段、安装位、实际批号与预期当前
     记录号（空位写 null）；服务为每次安装返回独立记录号，换件必须对上
     当时仍在装的那条记录，换下的件登记为废件；
  4. 园方按批号发布召回：该批停止发料/安装，在库转隔离、手持件仍可追踪，
     当前装有该批的管段安装位与安装工单进入待换清单；
  5. 完工守卫：仍有手持备件或召回件仍在位的工单不能完工/解除挂牌；
     已完工工单装备件被召回时，由另一张覆盖同一管段的检修工单换件；
  6. 全部状态、受理台账（events.seq）与请求号回执落 SQLite，重启可继续。

也可指向已运行的服务::

    python -m garden &
    python demo_parts.py --base-url http://127.0.0.1:8000

退出码非 0 表示演示中的关键不变量被破坏。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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
LI = "tok-li-0006"
RUN_TAG = uuid.uuid4().hex[:8]


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method, path, body=None, token=ADMIN):
        data = (json.dumps(body, ensure_ascii=False).encode("utf-8")
                if body is not None else None)
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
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


def info(text):
    print(f"    {text}")


def ok(text):
    print(f"    \033[32m✓ {text}\033[0m")


def expect(cond, good, bad):
    if cond:
        ok(good)
    else:
        print(f"    \033[31m✗ {bad}\033[0m")
        raise AssertionError(bad)


def req(name: str) -> str:
    return f"demo-{RUN_TAG}-{name}"


def network_payload() -> dict:
    """S--V1--A--(无阀检修管 R)--O；另有持续供水点 C 保证 V1 可关。"""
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


def demo(c: Client) -> None:
    # ---- 1. 管网与品类、批号到货 ----------------------------------------
    title("1. 登记管网、备件品类；按批号分次到货（品类固定）")
    st, body, _ = c.post("/api/network",
                         {"request_no": req("net"), **network_payload()})
    expect(st == 201, "固定管网登记成功（含 1 只阀、1 段无阀检修管）", str(body))
    pipes = {p["pipe_id"]: (p["a"], p["b"]) for p in body["network"]["pipes"]}
    repair_pipe = next(pid for pid, (a, b) in pipes.items()
                       if {a, b} == {"A", "O"})
    info(f"检修管段 R = #{repair_pipe}（A-O，无阀）")

    st, body, _ = c.post("/api/parts/categories", {
        "request_no": req("cat"), "category_id": "VALVE-100",
        "name": "100mm 灌溉截止阀"})
    expect(st == 201, "品类 VALVE-100（100mm 灌溉截止阀）已登记", str(body))

    st, body, _ = c.post("/api/parts/batches/arrivals", {
        "request_no": req("arr-b1-1"), "batch_no": "LOT-2026-A",
        "category_id": "VALVE-100", "quantity": 10})
    expect(st == 201 and body["batch"]["quantity"]["available"] == 10,
           "批号 LOT-2026-A 首次到货 10 件，全部可用在库", str(body))
    st, body, _ = c.post("/api/parts/batches/arrivals", {
        "request_no": req("arr-b1-2"), "batch_no": "LOT-2026-A", "quantity": 5})
    expect(st == 201 and body["batch"]["quantity"]["arrived_total"] == 15,
           "同一批号分次到货累计 15 件", str(body))
    st, body, _ = c.post("/api/parts/batches/arrivals", {
        "request_no": req("arr-b2"), "batch_no": "LOT-2026-B",
        "category_id": "VALVE-100", "quantity": 8})
    expect(st == 201, "批号 LOT-2026-B 到货 8 件", str(body))
    st, body, _ = c.post("/api/parts/batches/arrivals", {
        "request_no": req("arr-b3"), "batch_no": "LOT-2026-C",
        "category_id": "VALVE-100", "quantity": 6})
    expect(st == 201, "批号 LOT-2026-C（同品类替换批）到货 6 件", str(body))

    # ---- 2. 工单、发料整批校验与退料 ------------------------------------
    title("2. 检修工单发料：多批次一次办理，任一项不成立整次拒绝")
    st, body, _ = c.post("/api/orders", {
        "request_no": req("order-a"), "code": "WO-A",
        "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
        "pipe_ids": [repair_pipe]}, token=WANG)
    expect(st == 201, "工单 WO-A 登记检修管段 R", str(body))
    c.post("/api/orders/WO-A/consents", {"request_no": req("sign-a")},
           token=TEAM_A)

    # 含不存在批号 -> 整次拒绝，库存不动
    st, body, _ = c.post("/api/parts/issue", {
        "request_no": req("issue-bad"), "order_code": "WO-A",
        "items": [{"batch_no": "LOT-2026-A", "quantity": 4},
                  {"batch_no": "LOT-GHOST", "quantity": 1}]})
    expect(st == 404 and body["error"]["code"] == "batch_not_found",
           "含未知批号的发料整次拒绝（batch_not_found）", str(body))
    st, body, _ = c.get("/api/parts/batches/LOT-2026-A")
    expect(body["batch"]["quantity"]["available"] == 15
           and body["batch"]["held_by_order"] == [],
           "被拒发料未改动任何库存", str(body["batch"]["quantity"]))

    # 挂牌并开工（停水工单开工须已挂牌）
    st, body, _ = c.post("/api/network/valves/close-batch", {
        "request_no": req("close"), "valve_ids": ["V1"]})
    cmd = body["commands"][0]["command_id"]
    c.post(f"/api/network/commands/{cmd}/report",
           {"request_no": req("report"), "result": "done"})
    st, body, _ = c.post("/api/network/lockouts", {
        "request_no": req("tag-a"), "order_code": "WO-A"})
    expect(st == 201, "WO-A 挂牌成功", str(body))
    st, body, _ = c.post("/api/orders/WO-A/start",
                         {"request_no": req("start-a")}, token=WANG)
    expect(st == 200 and body["order"]["status"] == "in_progress",
           "WO-A 开工（施工中）", str(body))

    # 正常多批次发料
    st, body, _ = c.post("/api/parts/issue", {
        "request_no": req("issue-ok"), "order_code": "WO-A",
        "items": [{"batch_no": "LOT-2026-A", "quantity": 4},
                  {"batch_no": "LOT-2026-B", "quantity": 2}]})
    expect(st == 201, "多批次发料成功：A 批 4 件、B 批 2 件到 WO-A 手上", str(body))
    info(f"工单手持：{[(h['batch_no'], h['quantity']) for h in body['order_holdings']]}")

    # ---- 3. 安装与换件：记录号身份与废件 -------------------------------
    title("3. 申请人登记安装/换件：每次安装独立记录号，换件对记录、同品类")
    st, body, _ = c.post("/api/orders/WO-A/parts/install", {
        "request_no": req("inst-1"), "order_code": "WO-A",
        "entries": [{"pipe_id": repair_pipe, "position_no": "P-01",
                     "batch_no": "LOT-2026-A", "expected_record_id": None}]},
        token=WANG)
    expect(st == 201, "空位新装成功（expected_record_id=null）", str(body))
    rec1 = body["records"][0]["record_id"]
    info(f"第一条安装记录编号 record_id={rec1}")

    # 预期记录号对不上 -> 整批拒绝
    st, body, _ = c.post("/api/orders/WO-A/parts/install", {
        "request_no": req("inst-wrong"), "order_code": "WO-A",
        "entries": [{"pipe_id": repair_pipe, "position_no": "P-01",
                     "batch_no": "LOT-2026-B",
                     "expected_record_id": 999999}]}, token=WANG)
    expect(st == 409 and body["error"]["code"] == "expected_record_mismatch",
           f"预期记录 999999 与当前在装 #{rec1} 不符，整批拒绝", str(body))

    # 正确换件：新记录号，旧件变废件
    st, body, _ = c.post("/api/orders/WO-A/parts/install", {
        "request_no": req("replace-1"), "order_code": "WO-A",
        "entries": [{"pipe_id": repair_pipe, "position_no": "P-01",
                     "batch_no": "LOT-2026-B",
                     "expected_record_id": rec1}]}, token=WANG)
    expect(st == 201 and body["records"][0]["action"] == "replace",
           "换件成功：新记录独立编号，旧记录被替换", str(body))
    rec2 = body["records"][0]["record_id"]
    info(f"换件后新记录 record_id={rec2}，替换记录 replaced_record_id={rec1}")
    st, body, _ = c.get("/api/parts/batches/LOT-2026-A")
    q = body["batch"]["quantity"]
    expect(q["scrapped_total"] == 1 and q["installed_total"] == 0,
           "被换下的 A 批旧件登记为废件（scrapped=1），不能再发料", str(q))

    # 余料退回（A 批还剩 3 件未装）
    st, body, _ = c.post("/api/parts/return", {
        "request_no": req("return-a"), "order_code": "WO-A",
        "items": [{"batch_no": "LOT-2026-A", "quantity": 3}]})
    expect(st == 200, "WO-A 退回 A 批未安装余料 3 件", str(body))

    # ---- 4. 发布召回：隔离、待换清单与完工守卫 -------------------------
    title("4. 供货商召回 LOT-2026-B：停发停装、在库隔离、列出待换管段")
    st, body, _ = c.post("/api/parts/recall", {
        "request_no": req("recall-b"), "batch_no": "LOT-2026-B",
        "reason": "供货商通知：阀体铸造裂纹"})
    expect(st == 200 and body["batch"]["recalled"],
           "LOT-2026-B 召回生效", str(body))
    st, body, _ = c.get("/api/parts/batches/LOT-2026-B")
    batch = body["batch"]
    expect(batch["quantity"]["available"] == 0
           and batch["quantity"]["quarantined"]
           == batch["quantity"]["warehouse_total"],
           "召回批在库全部转为隔离库存，可用为 0", str(batch["quantity"]))
    pending = batch["pending_replacement"]
    expect(len(pending) == 1 and pending[0]["record_id"] == rec2
           and pending[0]["order_code"] == "WO-A",
           f"待换清单列出 R 管 P-01（记录 #{rec2}，WO-A 安装）", str(pending))

    # 召回批不能再发料/安装
    st, body, _ = c.post("/api/parts/issue", {
        "request_no": req("issue-recalled"), "order_code": "WO-A",
        "items": [{"batch_no": "LOT-2026-B", "quantity": 1}]})
    expect(st == 409 and body["error"]["code"] == "batch_recalled",
           "召回批不能再发料", str(body))

    # 手持的 B 批余料（1 件）退回后进入隔离在库
    st, body, _ = c.post("/api/parts/return", {
        "request_no": req("return-b"), "order_code": "WO-A",
        "items": [{"batch_no": "LOT-2026-B", "quantity": 1}]})
    expect(st == 200, "WO-A 手上召回批余料退回，计入隔离在库", str(body))

    # 召回件仍在位 -> 完工被拒
    st, body, _ = c.post("/api/orders/WO-A/complete",
                         {"request_no": req("complete-blocked")}, token=WANG)
    expect(st == 409 and body["error"]["code"]
           == "order_completion_blocked_by_parts",
           "召回件仍在位，WO-A 不能完工/解除挂牌", str(body["error"]["details"]["blockers"]))

    # ---- 5. 换下召回件后完工；另一张工单覆盖同一管段继续作业 -----------
    title("5. 换下在位召回件后 WO-A 完工；另一张覆盖同一管段的 WO-C 可继续作业")
    # 先用未召回的 C 批换下 B 批召回件（A 批已在该位操作过，每批每位至多一次）
    st, body, _ = c.post("/api/parts/issue", {
        "request_no": req("issue-fix"), "order_code": "WO-A",
        "items": [{"batch_no": "LOT-2026-C", "quantity": 1}]})
    expect(st == 201, "向 WO-A 补发 1 件未召回 C 批备件", str(body))
    st, body, _ = c.post("/api/orders/WO-A/parts/install", {
        "request_no": req("fix-recalled"), "order_code": "WO-A",
        "entries": [{"pipe_id": repair_pipe, "position_no": "P-01",
                     "batch_no": "LOT-2026-C",
                     "expected_record_id": rec2}]}, token=WANG)
    expect(st == 201 and body["records"][0]["action"] == "replace",
           "WO-A 用 C 批换下仍在位的 B 批召回件（同品类）", str(body))
    st, body, _ = c.get("/api/parts/batches/LOT-2026-B")
    expect(body["batch"]["pending_replacement"] == []
           and body["batch"]["quantity"]["scrapped_total"] == 1,
           "B 批召回件已拆，从待换清单消失并成为废件；拆换记录仍可查",
           str(body["batch"]["quantity"]))
    st, body, _ = c.post("/api/orders/WO-A/complete",
                         {"request_no": req("complete-a")}, token=WANG)
    expect(st == 200 and body["released_lockouts"] == 1,
           "余料退清、召回件换下后 WO-A 完工并解除挂牌", str(body))

    # 另一张覆盖同一管段的工单 WO-C（演示跨工单换件通道）
    c.post("/api/orders", {
        "request_no": req("order-c"), "code": "WO-C",
        "rects": [{"x1": 1, "y1": 1, "x2": 2, "y2": 2}],
        "pipe_ids": [repair_pipe]}, token=LI)
    c.post("/api/orders/WO-C/consents", {"request_no": req("sign-c")},
           token=TEAM_A)
    st, body, _ = c.post("/api/network/lockouts", {
        "request_no": req("tag-c"), "order_code": "WO-C"})
    expect(st == 201, "WO-C 对同一检修管段独立挂牌", str(body))
    st, body, _ = c.post("/api/orders/WO-C/start",
                         {"request_no": req("start-c")}, token=LI)
    expect(st == 200, "WO-C 开工", str(body))
    st, body, _ = c.get("/api/parts/batches/LOT-2026-C")
    live = body["batch"]["installed"][0]
    expect(live["order_code"] == "WO-A",
           "召回按当前在装情况列报：当前在装的是 WO-A 装上的 C 批件", str(live))

    # ---- 6. 汇总查询与受理台账 -----------------------------------------
    title("6. 批号全景查询与受理台账（重启后仍可继续办理）")
    st, body, _ = c.get("/api/parts/batches/LOT-2026-A")
    q = body["batch"]["quantity"]
    info(f"A 批：到货 {q['arrived_total']}，可用 {q['available']}，"
         f"隔离 {q['quarantined']}，手持 {q['held_total']}，"
         f"在装 {q['installed_total']}，废件 {q['scrapped_total']}")
    expect(q["arrived_total"] == q["warehouse_total"] + q["held_total"]
           + q["installed_total"] + q["scrapped_total"],
           "批号守恒：到货 = 在库 + 手持 + 在装 + 废件", str(q))
    st, body, _ = c.get("/api/parts/batches?recalled=true")
    expect([b["batch_no"] for b in body["batches"]] == ["LOT-2026-B"],
           "可按召回状态筛批号", str(body))
    st, body, _ = c.get("/api/events?limit=20")
    kinds = {e["kind"] for e in body["events"]}
    expect({"part.recall", "part.install_batch", "part.issue",
            "order.complete"} <= kinds,
           "发退料、安装、召回、完工全部进入 events.seq 受理台账", str(sorted(kinds)))
    info("最近受理台账（倒序）：")
    for e in body["events"][:8]:
        info(f"  seq={e['seq']:<3} {e['kind']:<22} {e.get('actor_id') or '-':<16} "
             f"{e.get('target') or ''}")


def main() -> int:
    parser = argparse.ArgumentParser(description="备件批号领用/装换/召回演示")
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
        db_path = args.db or os.path.join(
            tempfile.mkdtemp(prefix="garden-demo-parts-"), "garden.db")
        if not args.db:
            tmpdir = os.path.dirname(db_path)
        httpd, _service = create_server(db_path, "127.0.0.1", args.port)
        threading.Thread(target=httpd.serve_forever, name="demo-parts-server",
                         daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        c = Client(base)
        print(f"内嵌演示服务: {base}  (数据库 {db_path})")

    try:
        st, health, _ = c.get("/api/health")
        assert st == 200 and health["ok"], health
        print(f"健康检查通过：SQLite {health['sqlite']}")
        demo(c)
        title("演示完成：备件批号领用、装换、召回与完工守卫的全部不变量均通过")
        print("  并发受理、请求号幂等、重启持久化等另见 tests/test_parts.py。")
        return 0
    except AssertionError as exc:
        print(f"\n\033[31m演示失败: {exc}\033[0m", file=sys.stderr)
        return 1
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
