#!/usr/bin/env python3
"""共耕园灌溉维修协同后端 —— 端到端演示脚本（仅用 Python 标准库）。

默认在本机临时数据库上内嵌启动真实 HTTP 服务（随机端口），然后用 HTTP
请求完整走一遍：

  1. 一份小组同意跨越换界后仅部分有效；换界转回原小组也不会复活旧同意，
     小组重新签字补齐；
  2. 开工与换界相遇的两种确定受理顺序（换界先 / 开工先）及结果；
  3. 一次真实并发的“开工 vs 换界”，展示服务端给出的完整受理顺序与不变量。

也可以指向已经运行的服务：

    python -m garden &            # 另一个终端
    python demo.py --base-url http://127.0.0.1:8000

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
TEAM_B = "tok-team-b-0003"
WANG = "tok-wang-0005"

RUN_TAG = uuid.uuid4().hex[:8]


def m2(mm2: int) -> str:
    return f"{mm2 / 1_000_000:,.0f} 平方米（{mm2:,} mm²）"


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body=None, token: str | None = None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8") or "{}"), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                payload = {"_raw": raw.decode("utf-8", "replace")}
            return exc.code, payload, dict(exc.headers)

    def get(self, path, token=ADMIN):
        return self.call("GET", path, token=token)

    def post(self, path, body, token=ADMIN):
        return self.call("POST", path, body=body, token=token)


def title(text: str) -> None:
    print(f"\n\033[1m{'─' * 76}\n{text}\n{'─' * 76}\033[0m")


def step(text: str) -> None:
    print(f"  • {text}")


def ok(text: str) -> None:
    print(f"    \033[32m✓ {text}\033[0m")


def info(text: str) -> None:
    print(f"    {text}")


def expect(cond: bool, good: str, bad: str) -> None:
    if cond:
        ok(good)
    else:
        print(f"    \033[31m✗ {bad}\033[0m")
        raise AssertionError(bad)


def rect(x1, y1, x2, y2):
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}


def vertical_split(boundary: int):
    return [
        {"group_id": "team-a", "rect": rect(0, 0, boundary, 80_000)},
        {"group_id": "team-b", "rect": rect(boundary, 0, 120_000, 80_000)},
    ]


def map_update(c: Client, req: str, partitions, token=ADMIN):
    return c.post("/api/map/updates", {"request_no": req, "partitions": partitions}, token)


def create_order(c: Client, code: str, rects, req: str, token=WANG):
    return c.post("/api/orders", {
        "request_no": req, "code": code,
        "rects": [rect(*r) for r in rects],
    }, token)


def sign(c: Client, code: str, token: str, req: str, note=None):
    body = {"request_no": req}
    if note:
        body["note"] = note
    return c.post(f"/api/orders/{code}/consents", body, token)


def start(c: Client, code: str, req: str, token=WANG):
    return c.post(f"/api/orders/{code}/start", {"request_no": req}, token)


def complete(c: Client, code: str, req: str, token=WANG):
    return c.post(f"/api/orders/{code}/complete", {"request_no": req}, token)


def order(c: Client, code: str):
    st, body, _ = c.get(f"/api/orders/{code}", token=WANG)
    assert st == 200, body
    return body["order"]


# ---------------------------------------------------------------- scenario 1
def demo_partial_consent(c: Client) -> str:
    title("场景一：同意跨越换界后仅部分有效；转回原小组不复活旧同意")
    code = "WO-DEMO-PARTIAL"
    w = (20_000, 20_000, 80_000, 80_000)  # 中央 60m × 60m，跨过 x=60000 界线

    st, body, _ = map_update(c, f"demo-{RUN_TAG}-map-v2", vertical_split(60_000))
    expect(st == 201, f"园方整份更新地图到 v{body.get('map_version_seq')}（A|B 以 x=60000 为界）",
           f"地图更新失败: {body}")

    st, body, _ = create_order(c, code, [w], f"demo-{RUN_TAG}-create")
    expect(st == 201, f"申请人王师傅提交工单 {code}，作业面积 {m2(body['order']['scope']['area_mm2'])}（重叠按并集计）",
           f"工单创建失败: {body}")
    cov = order(c, code)["coverage"]
    info("提交后缺同意面积与负责小组：" +
         "; ".join(f"{g['group_id']} 缺 {m2(g['area_mm2'])}" for g in cov["missing_groups"]))

    st, body, _ = sign(c, code, TEAM_A, f"demo-{RUN_TAG}-sign-a1")
    expect(st == 201, f"甲小组签字：认可其在工单内管理的 {m2(body['consent']['signed_area_mm2'])}",
           f"甲组签字失败: {body}")
    st, body, _ = sign(c, code, TEAM_B, f"demo-{RUN_TAG}-sign-b1")
    expect(st == 201, f"乙小组签字：认可 {m2(body['consent']['signed_area_mm2'])}，全园作业范围同意齐备",
           f"乙组签字失败: {body}")
    expect(order(c, code)["coverage"]["consent_complete"], "当前每一处都有现时有效同意", "同意未齐备")

    step("园方把界线从 x=60000 调整到 x=50000（条带 [50000,60000) 由甲转给乙）……")
    st, body, _ = map_update(c, f"demo-{RUN_TAG}-map-v3", vertical_split(50_000))
    expect(st == 201, f"换界受理为地图 v{body['map_version_seq']}，产生 {body['change_fragment_count']} 个换手片段",
           f"换界失败: {body}")
    for inv in body["invalidations"]:
        if inv["order_code"] == code:
            info(f"审计联动：同意 #{inv['consent_id']} 的 {m2(inv['area_mm2'])} "
                 f"在 v{inv['map_version_seq']} 因 {inv['old_group_id']}→{inv['lost_to_group']} 换手而失效，"
                 f"片段 {inv['rect']}")

    o = order(c, code)
    cov = o["coverage"]
    a1 = next(x for x in o["consents"] if x["id"] == 1)
    expect(cov["missing_area_mm2"] == 600_000_000 and
           cov["missing_groups"][0]["group_id"] == "team-b",
           f"工单当前仍缺 {m2(cov['missing_area_mm2'])}，负责人为乙组（新划入的条带）",
           f"缺同意计算错误: {cov}")
    expect(a1["valid_area_mm2"] == 1_800_000_000,
           f"甲小组旧签字仍对西部 {m2(a1['valid_area_mm2'])} 有效（签字后始终由甲管理的部分）",
           f"甲组剩余有效面积错误: {a1['valid_area_mm2']}")
    expect(len(a1["invalidations"]) == 1, "甲签字的失效记录可事后核对（哪次换手、哪块面积）",
           "失效审计记录缺失")

    st, body, _ = sign(c, code, TEAM_B, f"demo-{RUN_TAG}-sign-b2",
                       note="补齐 v3 后乙新管理的作业面积")
    expect(st == 201, f"乙组重新签字，补齐当前管理面积 {m2(body['consent']['signed_area_mm2'])}",
           f"乙组补签失败: {body}")
    expect(order(c, code)["coverage"]["consent_complete"], "补签后同意再次齐备", "补签后仍缺同意")

    step("园方又把界线移回 x=60000（条带重新转回甲组）……")
    st, body, _ = map_update(c, f"demo-{RUN_TAG}-map-v4", vertical_split(60_000))
    expect(st == 201, f"转回换界受理为地图 v{body['map_version_seq']}", f"转回换界失败: {body}")
    a_new_invs = [i for i in body["invalidations"] if i["consent_id"] == 1]
    b2_invs = [i for i in body["invalidations"] if i["consent_id"] == 3]
    expect(a_new_invs == [],
           "甲小组最初那份签字在转回后并未“复活”：同一条带早已永久失效，不重复记失效",
           "旧同意被错误地重复处理")
    expect(len(b2_invs) == 1 and b2_invs[0]["lost_to_group"] == "team-a",
           f"乙组第二次签字中新覆盖的条带 {m2(b2_invs[0]['area_mm2'])} 首次因转甲而失效",
           "乙组二次签字失效记录错误")

    o = order(c, code)
    cov = o["coverage"]
    a1 = next(x for x in o["consents"] if x["id"] == 1)
    expect(cov["missing_groups"][0]["group_id"] == "team-a" and
           cov["missing_area_mm2"] == 600_000_000,
           f"当前缺 {m2(cov['missing_area_mm2'])}，负责小组变回甲", "转回后缺同意计算错误")
    expect(a1["valid_area_mm2"] == 1_800_000_000 and len(a1["invalidations"]) == 1,
           "甲的旧同意有效面积仍是 1800 m²、失效记录仍是 v3 那一条（转回不恢复）",
           "旧同意状态被转回改变")

    st, body, _ = sign(c, code, TEAM_A, f"demo-{RUN_TAG}-sign-a2")
    expect(st == 201, f"甲组就当前管理范围重新签字 {m2(body['consent']['signed_area_mm2'])}，覆盖转回条带",
           f"甲组重新签字失败: {body}")
    expect(order(c, code)["coverage"]["consent_complete"], "全部面积现时有效同意齐备", "重新签字后仍不齐")

    st, body, _ = start(c, code, f"demo-{RUN_TAG}-start")
    expect(st == 200 and body["order"]["status"] == "in_progress",
           "申请人王师傅确认开工，工单进入施工中（受理序号 "
           f"{body['accept_seq']}，开工时地图 v{body['order']['started_map_version']}）",
           f"开工失败: {body}")

    step("施工中园方试图把界线移到 x=55000（改动穿过本单范围）……")
    blocked = {"request_no": f"demo-{RUN_TAG}-blocked",
               "partitions": vertical_split(55_000)}
    st, body, headers = c.post("/api/map/updates", blocked, ADMIN)
    expect(st == 409 and body["error"]["code"] == "map_update_blocked_by_active_orders",
           "整份分区更新被拒绝：会改变在施工单范围内的管理人", f"应拒绝穿界更新，实际 {st}: {body}")
    st, body2, headers2 = c.post("/api/map/updates", blocked, ADMIN)
    expect(st == 409 and headers2.get("X-Idempotent-Replay") == "true" and body2 == body,
           "同请求号重试取回原拒绝回执（幂等）", "幂等重试行为错误")
    cur = c.get("/api/map")[1]
    expect(cur["version"]["seq"] == 4, "被拒更新没有推进地图版本（仍为 v4）", "地图版本被错误推进")

    step("园方改为只调整施工单之外的右下角（把 y<10000 的条带交给丙组）……")
    elsewhere = {"request_no": f"demo-{RUN_TAG}-map-v5-outside", "partitions": [
        {"group_id": "team-a", "rect": rect(0, 0, 60_000, 80_000)},
        {"group_id": "team-b", "rect": rect(60_000, 10_000, 120_000, 80_000)},
        {"group_id": "team-c", "rect": rect(60_000, 0, 120_000, 10_000)},
    ]}
    st, body, _ = c.post("/api/map/updates", elsewhere, ADMIN)
    expect(st == 201 and body["map_version_seq"] == 5, "范围外调整照常受理为 v5", f"范围外更新失败: {body}")

    st, body, _ = complete(c, code, f"demo-{RUN_TAG}-complete")
    expect(st == 200 and body["order"]["status"] == "completed", "王师傅办理完工，限制解除", f"完工失败: {body}")

    st, body, _ = map_update(c, f"demo-{RUN_TAG}-map-v6-after", vertical_split(50_000))
    expect(st == 201 and body["map_version_seq"] == 6, "完工后穿过原范围的换界更新被允许（v6）",
           f"完工后更新应被允许: {body}")
    o = order(c, code)
    snap = o["start_snapshot"]
    expect(snap["map_version_seq"] == 4 and len(o["consents"]) == 4 and
           sum(len(x["invalidations"]) for x in o["consents"]) == 2,
           "已完成工单保留开工时认可的范围、v4 管理人及 4 份签字/2 条失效审计",
           "完工冻结记录被后续地图调整改动")
    return code


# --------------------------------------------------------- scenario 2/3 race
def demo_encounter_orders(c: Client) -> None:
    title("场景二：开工与换界相遇 —— 两种完整受理顺序的确定结果")
    w = (20_000, 20_000, 80_000, 60_000)  # 60m × 40m，跨 @50 界线

    # 先把地图显式重置为 @50（上一场景结束时已是 @50，这里再受理一次无变化整份更新）
    st, body, _ = map_update(c, f"demo-{RUN_TAG}-meet-reset-50", vertical_split(50_000))
    expect(st == 201, f"地图基准重置为 A|B@x=50000（v{body['map_version_seq']}）", str(body))

    # ---- 顺序 A：换界先受理 ----
    code_b = "WO-DEMO-MEET-BOUNDARY-FIRST"
    st, body, _ = create_order(c, code_b, [w], f"demo-{RUN_TAG}-eb-create")
    expect(st == 201, f"提交工单 {code_b}", str(body))
    expect(sign(c, code_b, TEAM_A, f"demo-{RUN_TAG}-eb-a")[0] == 201, "甲签字", "甲签字失败")
    expect(sign(c, code_b, TEAM_B, f"demo-{RUN_TAG}-eb-b")[0] == 201, "乙签字且同意齐备", "乙签字失败")

    move40 = {"request_no": f"demo-{RUN_TAG}-eb-move40", "partitions": vertical_split(40_000)}
    st, body, _ = c.post("/api/map/updates", move40, ADMIN)
    expect(st == 201, "换界请求先被受理：界线移到 x=40000，条带 [40000,50000) 甲→乙", str(body))

    st, body, _ = c.post(f"/api/orders/{code_b}/start",
                          {"request_no": f"demo-{RUN_TAG}-eb-start"}, WANG)
    expect(st == 409 and body["error"]["code"] == "consent_incomplete",
           "随后的开工被拒绝：换界使甲在 [40000,50000)×[20000,60000) 的同意失效，缺 400 m²（负责乙）",
           f"换界先时开工应失败: {st} {body}")
    missing = body["error"]["details"]["coverage"]["missing_groups"]
    info("服务端返回的缺同意负责小组：" +
         "; ".join(f"{g['group_id']} {m2(g['area_mm2'])}" for g in missing))
    expect(sign(c, code_b, TEAM_B, f"demo-{RUN_TAG}-eb-resign")[0] == 201,
           "乙就新划入条带重新签字", "乙补签失败")
    st, body, _ = start(c, code_b, f"demo-{RUN_TAG}-eb-start-2")
    expect(st == 200, "补齐后开工成功", f"补齐后开工失败: {body}")
    expect(complete(c, code_b, f"demo-{RUN_TAG}-eb-complete")[0] == 200,
           "完工以解除地图调整限制", "完工失败")

    # ---- 顺序 B：开工先受理 ----
    st, _, _ = map_update(c, f"demo-{RUN_TAG}-meet-reset-50b", vertical_split(50_000))
    expect(st == 201, "完工后地图可再次调整回 @50", "重置地图失败")
    code_s = "WO-DEMO-MEET-START-FIRST"
    expect(create_order(c, code_s, [w], f"demo-{RUN_TAG}-es-create")[0] == 201,
           f"提交工单 {code_s}", "工单创建失败")
    expect(sign(c, code_s, TEAM_A, f"demo-{RUN_TAG}-es-a")[0] == 201, "甲签字", "甲签字失败")
    expect(sign(c, code_s, TEAM_B, f"demo-{RUN_TAG}-es-b")[0] == 201, "乙签字", "乙签字失败")
    st, body, _ = start(c, code_s, f"demo-{RUN_TAG}-es-start")
    expect(st == 200, "开工请求先被受理：工单进入施工中", f"开工失败: {body}")

    st, body, _ = c.post("/api/map/updates", move40 | {"request_no": f"demo-{RUN_TAG}-es-move40"}, ADMIN)
    # 上面用新请求号；move40 的内容相同但请求号不同，内容哈希一致、请求号不同 -> 正常处理
    expect(st == 409 and body["error"]["code"] == "map_update_blocked_by_active_orders",
           "随后到达的换界被整份拒绝：施工单范围内管理人不得变更",
           f"开工先时换界应被阻止: {st} {body}")
    expect(complete(c, code_s, f"demo-{RUN_TAG}-es-complete")[0] == 200, "演示工单完工", "完工失败")


def demo_concurrent_race(c: Client) -> None:
    title("场景三：真实并发 —— 开工与换界同时发出，服务端只承认一个完整受理顺序")
    code = "WO-DEMO-RACE"
    w = (20_000, 20_000, 80_000, 60_000)
    expect(map_update(c, f"demo-{RUN_TAG}-race-map50", vertical_split(50_000))[0] == 201,
           "地图基准 @50", "地图准备失败")
    expect(create_order(c, code, [w], f"demo-{RUN_TAG}-race-create")[0] == 201,
           f"提交并发竞赛工单 {code}", "创建失败")
    expect(sign(c, code, TEAM_A, f"demo-{RUN_TAG}-race-a")[0] == 201, "甲签字", "甲签字失败")
    expect(sign(c, code, TEAM_B, f"demo-{RUN_TAG}-race-b")[0] == 201, "乙签字", "乙签字失败")

    move = {"request_no": f"demo-{RUN_TAG}-race-move40",
            "partitions": vertical_split(40_000)}
    barrier = threading.Barrier(2)
    results: dict[str, tuple[int, dict]] = {}

    def do_start():
        barrier.wait()
        st, body, _ = start(c, code, f"demo-{RUN_TAG}-race-start")
        results["start"] = (st, body)

    def do_map():
        barrier.wait()
        st, body, _ = c.post("/api/map/updates", move, ADMIN)
        results["map"] = (st, body)

    t1 = threading.Thread(target=do_start)
    t2 = threading.Thread(target=do_map)
    t1.start(); t2.start()
    t1.join(30); t2.join(30)
    expect(not t1.is_alive() and not t2.is_alive(), "两个并发请求均已返回", "并发请求超时")

    s_st, s_body = results["start"]
    m_st, m_body = results["map"]
    start_won = s_st == 200 and m_st == 409 and \
        m_body["error"]["code"] == "map_update_blocked_by_active_orders"
    map_won = m_st == 201 and s_st == 409 and \
        s_body["error"]["code"] == "consent_incomplete"
    expect(start_won or map_won,
           "并发结果满足线性化不变量：开工成功则换界被拒；换界成功则开工因缺同意被拒",
           f"并发结果不一致: start={s_st} {s_body}, map={m_st} {m_body}")

    if start_won:
        info("本次观测到的受理顺序：开工先于换界（开工受理序号 "
             f"{s_body['accept_seq']}），换界返回 409。")
        expect(complete(c, code, f"demo-{RUN_TAG}-race-complete")[0] == 200,
               "竞赛工单完工收尾", "完工失败")
    else:
        info(f"本次观测到的受理顺序：换界先于开工（地图 v{m_body['map_version_seq']}，"
             f"受理序号 {m_body['accept_seq']}），开工返回 409 consent_incomplete。")
        expect(sign(c, code, TEAM_B, f"demo-{RUN_TAG}-race-resign")[0] == 201,
               "乙补签", "补签失败")
        expect(start(c, code, f"demo-{RUN_TAG}-race-start2")[0] == 200, "补齐后开工", "开工失败")
        expect(complete(c, code, f"demo-{RUN_TAG}-race-complete")[0] == 200, "竞赛工单完工", "完工失败")

    st, body, _ = c.get("/api/events?limit=8", token=WANG)
    info("最近受理台账（events.seq 即全局完整受理顺序，倒序）：")
    for e in body["events"][:8]:
        target = e.get("target") or ""
        info(f"  seq={e['seq']:<3} {e['kind']:<18} {e['actor_id']:<16} {target}")


def main() -> int:
    parser = argparse.ArgumentParser(description="共耕园灌溉协同后端演示")
    parser.add_argument("--base-url", help="指向已运行的 HTTP 服务；默认内嵌启动临时服务")
    parser.add_argument("--port", type=int, default=0, help="内嵌服务端口（默认随机）")
    parser.add_argument("--db", help="内嵌服务使用的 SQLite 路径（默认临时目录）")
    args = parser.parse_args()

    tmpdir = None
    httpd = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        info(f"连接已有服务: {base}")
        c = Client(base)
    else:
        if args.db:
            db_path = args.db
        else:
            tmpdir = tempfile.mkdtemp(prefix="garden-demo-")
            db_path = os.path.join(tmpdir, "garden.db")
        httpd, service = create_server(db_path, "127.0.0.1", args.port)
        threading.Thread(target=httpd.serve_forever, name="demo-server", daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        c = Client(base)
        print(f"内嵌演示服务: {base}  (数据库 {db_path})")

    try:
        st, health, _ = c.get("/api/health", token=ADMIN)
        assert st == 200 and health["ok"], health
        print(f"健康检查通过：SQLite {health['sqlite']}")
        demo_partial_consent(c)
        demo_encounter_orders(c)
        demo_concurrent_race(c)
        title("演示完成：所有关键不变量均通过")
        print("  重启持久化、幂等重试、权限隔离等另见 tests/test_api.py 与 README.md。")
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
