#!/usr/bin/env python3
"""共耕园用水结算端到端演示（Python 标准库 + SQLite，无需第三方依赖）。

默认在本机临时数据库上内嵌启动真实 HTTP 服务，完整演示一套计费表的
结账、收款与更正闭环：

  1. 园方先登记固定管网（分表必须绑定到既有 kind='outlet' 用水点）；
  2. 一次启用一套计费表：统一 UTC 月初起算时刻、总表 + 三块分表的起始
     累计读数、各分表初始付费小组、全园单价（正整数分/升）；
  3. 补录 1 月各表月末抄表（累计升数 + UTC 整秒时刻，版本化记录）；
  4. 按 UTC 自然月顺序出 2026-01 账单：相邻读数等比插值、分表用量按
     交接归属小组、总表减分表余量归园方、精确费用 + 最大余数补分；
  5. 甲小组按账单缴款（金额不得超过办理时欠费）；
  6. 月底后收到更正抄表：引用当前记录版本提交整份补正，已出账月份重新
     核算并签出差额调整单；甲小组多缴的 1000 分变成预存余额；
  7. 2 月出账后，预存自动冲抵，甲小组只需补缴净额；
  8. 尝试把已出账的 1 月改成无法结算的状态 -> 整份补正拒绝、状态不变；
  9. 小组令牌只能查到本组账单/调整/缴款/余额；同请求号重放取原回执。

也可指向已运行的服务::

    python -m garden &
    python demo_water.py --base-url http://127.0.0.1:8000

退出码非 0 表示关键不变量被破坏。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from garden.httpapi import create_server  # noqa: E402
from garden.water_settle import allocate_fees  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ADMIN = "tok-admin-0001"
TEAM_A = "tok-team-a-0002"
TEAM_B = "tok-team-b-0003"

T0 = 1767225600          # 2026-01-01T00:00:00Z（UTC 月初）
DAY = 86400
JAN_END = T0 + 31 * DAY  # 2026-02-01T00:00:00Z
FEB_END = T0 + 59 * DAY  # 2026-03-01T00:00:00Z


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
                return (resp.status,
                        {k.lower(): v for k, v in resp.headers.items()},
                        json.loads(resp.read().decode("utf-8") or "{}"))
        except urllib.error.HTTPError as exc:
            return (exc.code,
                    {k.lower(): v for k, v in exc.headers.items()},
                    json.loads(exc.read().decode("utf-8") or "{}"))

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
    return f"demo-water-{name}-{uuid.uuid4().hex[:8]}"


def main() -> int:
    parser = argparse.ArgumentParser(description="共耕园用水结算端到端演示")
    parser.add_argument("--base-url", default=None,
                        help="指向已运行的 HTTP 服务；默认内嵌临时服务")
    args = parser.parse_args()

    tmpdir = None
    httpd = None
    thread = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        info(f"使用已运行服务：{base}")
    else:
        tmpdir = tempfile.mkdtemp(prefix="garden-water-demo-")
        db_path = str(Path(tmpdir) / "garden.db")
        httpd, _service = create_server(db_path, "127.0.0.1", 0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        info(f"内嵌临时服务：{base}（数据库 {db_path}）")

    http = Client(base)
    try:
        # ------------------------------------------------------------- 1. network
        title("1. 登记固定管网（分表绑定既有用水点 P-A / P-B / P-C）")
        st, _, body = http.post("/api/network", {
            "request_no": req("net"),
            "nodes": [
                {"node_id": "S", "kind": "source"},
                {"node_id": "C", "kind": "outlet", "critical": True},
                {"node_id": "P-A", "kind": "outlet", "weight": 10},
                {"node_id": "P-B", "kind": "outlet", "weight": 10},
                {"node_id": "P-C", "kind": "outlet", "weight": 10},
            ],
            "pipes": [
                {"a": "S", "b": "C"},
                {"a": "S", "b": "P-A"},
                {"a": "S", "b": "P-B"},
                {"a": "S", "b": "P-C"},
            ],
        })
        expect(st == 201, f"管网登记成功（HTTP {st}）", f"管网登记失败：{body}")

        # ------------------------------------------------------------- 2. scheme
        title("2. 园方一次启用一套计费表（起算 2026-01-01T00:00:00Z，单价 1 分/升）")
        st, _, body = http.post("/api/water/scheme", {
            "request_no": req("scheme"),
            "start_at": T0,
            "unit_price_fen": 1,
            "master_meter": {"meter_id": "M-TOTAL", "initial_reading": 0},
            "sub_meters": [
                {"meter_id": "M-A", "outlet_id": "P-A", "initial_reading": 0,
                 "initial_group_id": "team-a"},
                {"meter_id": "M-B", "outlet_id": "P-B", "initial_reading": 0,
                 "initial_group_id": "team-b"},
                {"meter_id": "M-C", "outlet_id": "P-C", "initial_reading": 0,
                 "initial_group_id": "team-c"},
            ],
        })
        expect(st == 201, "计费表启用成功：1 块总表 + 3 块分表",
               f"启用失败：{body}")
        scheme = body["scheme"]
        expect(scheme["scheme"]["start_month"] == "2026-01",
               f"统一起算月 {scheme['scheme']['start_month']}", "起算月不正确")

        # ------------------------------------------- 3. January readings
        title("3. 补录 1 月月末抄表（时刻 2026-02-01T00:00:00Z，累计升数）")
        st, _, body = http.post("/api/water/corrections", {
            "request_no": req("read-jan"),
            "readings": [
                {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 10000},
                {"meter_id": "M-A", "at": JAN_END, "reading": 4000},
                {"meter_id": "M-B", "at": JAN_END, "reading": 3000},
                {"meter_id": "M-C", "at": JAN_END, "reading": 2000},
            ],
        })
        expect(st == 201, "4 块表的 1 月读数整份受理（各为 version 1）",
               f"读数补录失败：{body}")

        # ------------------------------------------------------- 4. Jan bill
        title("4. 园方按 UTC 自然月顺序出 2026-01 账单（精确插值 + 整数分分配）")
        st, _, body = http.post("/api/water/bills", {
            "request_no": req("bill-jan"), "month": "2026-01"})
        expect(st == 201, f"账单 {body.get('bill', {}).get('bill_no')} 已出",
               f"1 月出账失败：{body}")
        bill = body["bill"]
        for p in bill["parties"]:
            who = p["group_id"] or "园方（余量）"
            info(f"  {who:<14} 用量 {p['usage_liters']['numerator']}/"
                 f"{p['usage_liters']['denominator']} L  "
                 f"精确费用 {p['exact_fee_fen']['numerator']}/"
                 f"{p['exact_fee_fen']['denominator']} 分  "
                 f"基础 {p['base_fen']} + 补分 {p['bonus_fen']} "
                 f"= {p['amount_fen']} 分")
        amounts = {(p["party_type"], p["group_id"]): p["amount_fen"]
                   for p in bill["parties"]}
        expect(amounts[("group", "team-a")] == 4000
               and amounts[("group", "team-b")] == 3000
               and amounts[("group", "team-c")] == 2000
               and amounts[("garden", None)] == 1000,
               "甲 4000 / 乙 3000 / 丙 2000 / 园方余量 1000（分）",
               f"1 月分配金额不符：{amounts}")
        expect(bill["master_fee_floor_fen"] == 10000
               and bill["allocated_total_fen"] == 10000,
               "总表费用向下取整 10000 分，各方分配合计 10000 分",
               "总表取整/分配总额不平")

        # ------------------------------------------------------- 5. payment
        title("5. 甲小组缴款 4000 分（不超过办理时欠费）")
        st, _, body = http.post("/api/water/payments", {
            "request_no": req("pay-a-jan"),
            "group_id": "team-a", "amount_fen": 4000})
        expect(st == 201, f"收款回执 {body['payment']['payment_no']} 已登记",
               f"缴款失败：{body}")
        expect(body["balance"]["balance_fen"] == 0,
               "甲小组 1 月账单结清（余额 0）", f"余额异常：{body['balance']}")
        st, _, body = http.post("/api/water/payments", {
            "request_no": req("pay-a-over"),
            "group_id": "team-a", "amount_fen": 1})
        expect(st == 409 and body["error"]["code"] == "payment_exceeds_arrears",
               "无欠费时再缴款被 409 payment_exceeds_arrears 拒绝",
               f"超额缴款未被拦截：{st} {body}")

        # ------------------------------------------- 6. late correction + adj
        title("6. 月底后收到更正抄表：M-A 1 月读数 4000 → 3000（引用当前版本 v1）")
        st, _, body = http.post("/api/water/corrections", {
            "request_no": req("wc-correct-a"),
            "readings": [
                {"meter_id": "M-A", "at": JAN_END, "reading": 3000,
                 "expected_version": 1},
            ],
        })
        expect(st == 201 and body["adjustment_count"] == 1,
               "整份补正成功，并对已出账的 2026-01 签出 1 张调整单",
               f"更正失败：{body}")
        adj = body["adjustments"][0]
        info(f"    调整单 {adj['adjustment_no']}（原账单 {adj['bill_no']}）")
        for line in adj["lines"]:
            who = line["group_id"] or "园方"
            info(f"      {who:<10} 此前净额 {line['previous_net_fen']} → "
                 f"重算 {line['recomputed_amount_fen']}，差额 "
                 f"{line['delta_fen']:+d} 分")
        expect(any(l["group_id"] == "team-a" and l["delta_fen"] == -1000
                   for l in adj["lines"]),
               "甲小组调整差额 -1000 分（多收款留作预存）",
               "甲小组调整差额不正确")

        st, _, my_a = http.get("/api/water/my/settlement", token=TEAM_A)
        expect(st == 200 and my_a["balance"]["credit_fen"] == 1000,
               "甲小组令牌自查：预存余额 1000 分，原账单 4000 分仍可查",
               f"甲小组结算视图异常：{my_a}")
        st, _, bill_jan = http.get("/api/water/bills/WB-2026-01")
        a_line = next(p for p in bill_jan["bill"]["parties"]
                      if p["group_id"] == "team-a")
        expect(a_line["amount_fen"] == 4000,
               "原账单金额冻结为 4000 分，读数版本 v1 快照保留可核对",
               "原账单被改动")

        # ------------------------------------------------------- 7. Feb bill
        title("7. 补录 2 月读数并出 2026-02 账单；预存自动冲抵")
        st, _, body = http.post("/api/water/corrections", {
            "request_no": req("read-feb"),
            "readings": [
                {"meter_id": "M-TOTAL", "at": FEB_END, "reading": 13000},
                {"meter_id": "M-A", "at": FEB_END, "reading": 4600},
                {"meter_id": "M-B", "at": FEB_END, "reading": 3600},
                {"meter_id": "M-C", "at": FEB_END, "reading": 2400},
            ],
        })
        expect(st == 201, "2 月读数受理", f"2 月读数失败：{body}")
        st, _, body = http.post("/api/water/bills", {
            "request_no": req("bill-feb"), "month": "2026-02"})
        expect(st == 201, f"账单 {body.get('bill', {}).get('bill_no')} 已出",
               f"2 月出账失败：{body}")
        feb = {(p["party_type"], p["group_id"]): p["amount_fen"]
               for p in body["bill"]["parties"]}
        expect(feb[("group", "team-a")] == 1600
               and feb[("group", "team-b")] == 600
               and feb[("group", "team-c")] == 400
               and feb[("garden", None)] == 400,
               "2 月分配：甲 1600 / 乙 600 / 丙 400 / 园方 400（分）",
               f"2 月分配不符：{feb}")
        st, _, bal = http.get("/api/water/balances")
        a_bal = next(g for g in bal["groups"] if g["group_id"] == "team-a")
        expect(a_bal["arrears_fen"] == 600,
               f"甲的 1000 分预存冲抵 1600 分后欠费 {a_bal['arrears_fen']} 分",
               f"冲抵后欠费异常：{a_bal}")
        st, _, body = http.post("/api/water/payments", {
            "request_no": req("pay-a-feb"),
            "group_id": "team-a", "amount_fen": 600})
        expect(st == 201 and body["balance"]["balance_fen"] == 0,
               "甲补缴净额 600 分，余额归零", f"补缴失败：{body}")

        # ------------------------------------------------- 8. illegal correction
        title("8. 会使已出账月份无法结算的更正被整份拒绝（同号重放原拒绝回执）")
        break_no = req("wc-break")
        st, headers, body = http.post("/api/water/corrections", {
            "request_no": break_no,
            "readings": [
                {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 7000,
                 "expected_version": 1},
            ],
        })
        expect(st == 409
               and body["error"]["code"] == "correction_breaks_billed_month",
               f"整份拒绝：{body['error']['details']['reason_code']}",
               f"非法更正未被拒绝：{st} {body}")
        st, _, scheme_now = http.get("/api/water/scheme")
        mt = next(m for m in scheme_now["meters"]
                  if m["meter_id"] == "M-TOTAL")
        jan_master = next(r for r in mt["current_readings"]
                          if r["at"] == JAN_END)
        expect((jan_master["version"], jan_master["reading"]) == (1, 10000),
               "拒绝后总表 1 月读数仍为 v1 / 10000，无部分写入",
               "拒绝后状态被污染")
        st, headers, replay = http.post("/api/water/corrections", {
            "request_no": break_no,
            "readings": [
                {"meter_id": "M-TOTAL", "at": JAN_END, "reading": 7000,
                 "expected_version": 1},
            ],
        })
        expect(st == 409
               and headers.get("x-idempotent-replay") == "true"
               and replay["error"]["code"] == "correction_breaks_billed_month",
               "同一请求号重放取回第一次的拒绝回执（X-Idempotent-Replay: true）",
               f"拒绝回执重放异常：{st} {headers} {replay}")

        # ------------------------------------------------- 9. group isolation
        title("9. 小组令牌只能查本组数据；写操作仅园方")
        st, _, my_b = http.get("/api/water/my/settlement", token=TEAM_B)
        expect(st == 200
               and [b["bill_no"] for b in my_b["bills"]]
               == ["WB-2026-01", "WB-2026-02"],
               "乙小组只看到自己的两张账单（1 月 3000 + 2 月 600 = 3600 欠费）",
               f"乙小组视图异常：{my_b}")
        expect(my_b["balance"]["arrears_fen"] == 3600,
               f"乙小组欠费 {my_b['balance']['arrears_fen']} 分",
               "乙小组余额不正确")
        st, _, _ = http.get("/api/water/balances", token=TEAM_A)
        expect(st == 403, "甲小组访问全园余额总览被 403 拒绝", "权限隔离失效")
        st, _, _ = http.post("/api/water/bills", {
            "request_no": req("forbidden"), "month": "2026-01"}, token=TEAM_A)
        expect(st == 403, "小组令牌出账被 403 拒绝", "小组越权出账")

        # ------------------------------------------- 10. rounding kernel demo
        title("10. 最大余数分配内核（精确 Fraction，无浮点）")
        demo_alloc = allocate_fees({
            ("group", "team-a"): Fraction(500, 3),   # 1666 + 2/3 分 @10 分/L
            ("group", "team-b"): Fraction(220, 3),   #  733 + 1/3 分
            ("garden", None): Fraction(60),         #  600 整
        }, 10)
        for key, p in demo_alloc["parties"].items():
            info(f"  {key}: floor={p['base_fen']} 余数={p['remainder']} "
                 f"补分={p['bonus_fen']} 最终={p['amount_fen']}")
        expect(demo_alloc["parties"][("group", "team-a")]["amount_fen"] == 1667
               and demo_alloc["allocated_total_fen"] == 3000,
               "余数 2/3 的甲补 1 分，合计等于总表向下取整 3000 分",
               "最大余数分配内核结果不符")

        title("演示完成：结账、收款、补正调整、预存冲抵、权限与持久化规则全部验证通过")
        info("自动化测试：python3 -m unittest tests.test_water -v（14 个端到端用例）")
        info("完整 HTTP 用法见 README.md「用水结算」一节。")
        return 0
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            if thread is not None:
                thread.join(timeout=10)
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
