"""HTTP frontend (Python standard library only) for the garden backend.

Run:  ``python -m garden``  (see README for environment variables).

Authentication is a deliberately simple local simulation: present a seeded
identity token via ``Authorization: Bearer <token>`` (or ``X-Actor-Token``),
or fall back to ``X-Actor-Id``.  The seeded identities and tokens are listed
at ``GET /api/actors`` and in the README.
"""

from __future__ import annotations

import json
import os
import re
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .service import GardenService
from .service_core import ApiError

ORDER_DETAIL_RE = re.compile(r"^/api/orders/([^/]+)$")
ORDER_CONSENT_RE = re.compile(r"^/api/orders/([^/]+)/consents$")
ORDER_START_RE = re.compile(r"^/api/orders/([^/]+)/start$")
ORDER_COMPLETE_RE = re.compile(r"^/api/orders/([^/]+)/complete$")
ORDER_INSTALL_RE = re.compile(r"^/api/orders/([^/]+)/parts/install$")
VERSION_DETAIL_RE = re.compile(r"^/api/map/versions/(\d+)$")
COMMAND_DETAIL_RE = re.compile(r"^/api/network/commands/(\d+)$")
COMMAND_REPORT_RE = re.compile(r"^/api/network/commands/(\d+)/report$")
BATCH_DETAIL_RE = re.compile(r"^/api/parts/batches/([^/]+)$")
WATER_BILL_DETAIL_RE = re.compile(r"^/api/water/bills/([^/]+)$")
WATER_ADJUSTMENT_DETAIL_RE = re.compile(r"^/api/water/adjustments/([^/]+)$")
WATER_PAYMENT_DETAIL_RE = re.compile(r"^/api/water/payments/([^/]+)$")

MAX_BODY_BYTES = 20 * 1024 * 1024


def make_handler(service: GardenService):
    class GardenHandler(BaseHTTPRequestHandler):
        server_version = "GardenIrrigation/1.0"

        # Quieter default logging; unexpected errors are traced explicitly.
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        # ------------------------------------------------------------ helpers
        def _send_json(self, status: int, obj: Any,
                       extra_headers: dict[str, str] | None = None) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Authorization, X-Actor-Token, X-Actor-Id")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _send_error(self, exc: ApiError) -> None:
            self._send_json(exc.status, exc.to_dict())

        def _read_json_object(self) -> dict[str, Any]:
            length_header = self.headers.get("Content-Length")
            try:
                length = int(length_header or "0")
            except ValueError:
                raise ApiError(400, "bad_content_length", "Content-Length 非法")
            if length <= 0:
                return {}
            if length > MAX_BODY_BYTES:
                raise ApiError(413, "body_too_large", "请求体过大")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApiError(400, "invalid_json", f"请求体不是合法 JSON：{exc}")
            if not isinstance(data, dict):
                raise ApiError(400, "invalid_body", "请求体必须是 JSON 对象")
            return data

        def _resolve_actor(self):
            token = None
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                token = auth[7:].strip()
            token = token or self.headers.get("X-Actor-Token")
            actor = self.service.get_actor_by_token(token) if token else None
            if actor is None:
                actor_id = self.headers.get("X-Actor-Id")
                if actor_id:
                    actor = self.service.get_actor(actor_id.strip())
            if actor is None:
                raise ApiError(
                    401, "unauthorized",
                    "缺少或无效的模拟身份；请使用 Authorization: Bearer <token>，"
                    "或 X-Actor-Id: <actor_id>",
                )
            return actor

        @staticmethod
        def _require_role(actor, role: str) -> None:
            if actor["role"] != role:
                raise ApiError(
                    403, "forbidden_role",
                    f"身份 {actor['actor_id']} 的角色是 {actor['role']}；"
                    f"该操作只允许 {role} 身份",
                )

        def _run_mutation(self, body: dict[str, Any], actor, op: str, handler):
            request_no = body.get("request_no")
            if not isinstance(request_no, str) or not request_no.strip():
                raise ApiError(
                    400, "missing_request_no",
                    "写请求必须在 JSON 中携带非空 request_no（客户端生成的请求号，"
                    "用于同号同内容重试取原回执）",
                )
            request_no = request_no.strip()
            payload = {k: v for k, v in body.items() if k != "request_no"}
            status, data, replayed = self.service.mutate(
                request_no=request_no,
                actor=actor,
                op=op,
                payload=payload,
                handler=handler,
            )
            headers = {"X-Idempotent-Replay": "true"} if replayed else None
            self._send_json(status, data, headers)

        # ------------------------------------------------------------- CORS
        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Authorization, X-Actor-Token, X-Actor-Id")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        # -------------------------------------------------------------- GET
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            try:
                if path == "/api/health":
                    self._send_json(200, self.service.health())
                    return
                if path == "/api/actors":
                    self._send_json(200, {"actors": self.service.list_actors()})
                    return
                if path in ("/", "/api", "/api/"):
                    self._send_json(200, {
                        "service": "garden-irrigation",
                        "endpoints": [
                            "GET /api/health", "GET /api/actors", "GET /api/me",
                            "GET /api/garden", "GET /api/map",
                            "GET /api/map/versions", "GET /api/map/versions/{seq}",
                            "POST /api/map/updates (admin)",
                            "GET /api/orders", "POST /api/orders (applicant)",
                            "GET /api/orders/{code}",
                            "POST /api/orders/{code}/consents (group)",
                            "POST /api/orders/{code}/start (owner applicant)",
                            "POST /api/orders/{code}/complete (owner applicant)",
                            "POST /api/network (admin, once)",
                            "GET /api/network", "GET /api/network/commands",
                            "POST /api/network/valves/close-batch (admin)",
                            "POST /api/network/commands/{id}/report (admin)",
                            "POST /api/network/lockouts (admin)",
                            "POST /api/network/valves/reopen-batch (admin)",
                            "POST /api/parts/categories (admin)",
                            "GET /api/parts/categories",
                            "POST /api/parts/batches/arrivals (admin)",
                            "GET /api/parts/batches",
                            "GET /api/parts/batches/{batch_no}",
                            "POST /api/parts/issue (admin)",
                            "POST /api/parts/return (admin)",
                            "POST /api/parts/recall (admin)",
                            "POST /api/orders/{code}/parts/install (owner applicant)",
                            "POST /api/water/scheme (admin, once)",
                            "GET /api/water/scheme (admin)",
                            "POST /api/water/corrections (admin, batch)",
                            "POST /api/water/bills (admin, monthly)",
                            "GET /api/water/bills",
                            "GET /api/water/bills/{bill_no}",
                            "GET /api/water/adjustments",
                            "GET /api/water/adjustments/{adjustment_no}",
                            "POST /api/water/payments (admin)",
                            "GET /api/water/payments",
                            "GET /api/water/payments/{payment_no}",
                            "GET /api/water/balances (admin)",
                            "GET /api/water/my/settlement (group)",
                            "GET /api/events",
                        ],
                    })
                    return

                actor = self._resolve_actor()
                if path == "/api/me":
                    self._send_json(200, {"actor": dict(actor)})
                elif path == "/api/garden":
                    self._send_json(200, self.service.garden_payload())
                elif path == "/api/map":
                    self._send_json(200, self.service.map_payload())
                elif path == "/api/map/versions":
                    self._send_json(200, self.service.list_map_versions())
                elif (m := VERSION_DETAIL_RE.match(path)):
                    self._send_json(200, self.service.map_payload(int(m.group(1))))
                elif path == "/api/network":
                    self._send_json(200, self.service.network_payload())
                elif path == "/api/network/commands":
                    self._send_json(200, self.service.commands_payload())
                elif (m := COMMAND_DETAIL_RE.match(path)):
                    self._send_json(
                        200,
                        {"command": self.service.get_command(int(m.group(1)))},
                    )
                elif path == "/api/orders":
                    self._send_json(
                        200,
                        self.service.list_orders(
                            status=query.get("status"),
                            applicant_id=query.get("applicant_id"),
                        ),
                    )
                elif (m := ORDER_DETAIL_RE.match(path)):
                    code = unquote(m.group(1))
                    self._send_json(200, {"order": self.service.get_order(code)})
                elif path == "/api/parts/categories":
                    self._send_json(200, self.service.list_categories())
                elif path == "/api/parts/batches":
                    recalled_param = query.get("recalled")
                    recalled = None
                    if recalled_param is not None:
                        if recalled_param not in ("true", "false"):
                            raise ApiError(
                                400, "invalid_query_param",
                                "recalled 查询参数只能是 true 或 false",
                            )
                        recalled = recalled_param == "true"
                    self._send_json(
                        200,
                        self.service.list_batches(
                            category_id=query.get("category_id"),
                            recalled=recalled,
                        ),
                    )
                elif (m := BATCH_DETAIL_RE.match(path)):
                    batch_no = unquote(m.group(1))
                    self._send_json(
                        200, {"batch": self.service.batch_payload(batch_no)}
                    )
                elif path == "/api/water/scheme":
                    if actor["role"] != "admin":
                        raise ApiError(403, "forbidden_role",
                                       "计费表方案仅园方 admin 可查；小组请用 "
                                       "GET /api/water/my/settlement")
                    self._send_json(200, self.service.scheme_payload())
                elif path == "/api/water/balances":
                    if actor["role"] != "admin":
                        raise ApiError(403, "forbidden_role",
                                       "各组欠费/预存总览仅园方 admin 可查；"
                                       "小组请用 GET /api/water/my/settlement")
                    self._send_json(200, self.service.balances_payload())
                elif path == "/api/water/my/settlement":
                    self._send_json(200, self.service.my_settlement(actor))
                elif path == "/api/water/bills":
                    self._send_json(200, self.service.list_bills(actor))
                elif (m := WATER_BILL_DETAIL_RE.match(path)):
                    bill_no = unquote(m.group(1))
                    self._send_json(200, self.service.get_bill(bill_no, actor))
                elif path == "/api/water/adjustments":
                    self._send_json(200, self.service.list_adjustments(actor))
                elif (m := WATER_ADJUSTMENT_DETAIL_RE.match(path)):
                    adj_no = unquote(m.group(1))
                    self._send_json(
                        200, self.service.get_adjustment(adj_no, actor))
                elif path == "/api/water/payments":
                    self._send_json(
                        200,
                        self.service.list_payments(actor, group_id=query.get("group_id")),
                    )
                elif (m := WATER_PAYMENT_DETAIL_RE.match(path)):
                    payment_no = unquote(m.group(1))
                    self._send_json(
                        200, self.service.get_payment(payment_no, actor))
                elif path == "/api/events":
                    self._send_json(
                        200, self.service.list_events(limit=query.get("limit", 200))
                    )
                else:
                    raise ApiError(404, "not_found", f"未知路径 {path}")
            except ApiError as exc:
                self._send_error(exc)
            except Exception:  # pragma: no cover - defensive 500
                traceback.print_exc()
                self._send_json(500, {"error": {
                    "code": "internal_error", "message": "服务器内部错误，详见服务端日志"}})

        # ------------------------------------------------------------- POST
        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json_object()

                if path == "/api/map/updates":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/map/updates",
                        lambda conn, payload: self.service.apply_map_update(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/network":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/network",
                        lambda conn, payload: self.service.apply_register_network(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/network/valves/close-batch":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/network/valves/close-batch",
                        lambda conn, payload: self.service.apply_close_batch(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/network/valves/reopen-batch":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/network/valves/reopen-batch",
                        lambda conn, payload: self.service.apply_reopen_batch(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/network/lockouts":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/network/lockouts",
                        lambda conn, payload: self.service.apply_tag_lockout(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                m = COMMAND_REPORT_RE.match(path)
                if m:
                    command_id = int(m.group(1))
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor,
                        f"POST /api/network/commands/{{id}}/report:{command_id}",
                        lambda conn, payload: self.service.apply_command_report(
                            conn, actor, body["request_no"].strip(),
                            {**payload, "command_id": command_id},
                        ),
                    )
                    return

                if path == "/api/parts/categories":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/parts/categories",
                        lambda conn, payload: self.service.apply_create_category(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/parts/batches/arrivals":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/parts/batches/arrivals",
                        lambda conn, payload: self.service.apply_batch_arrival(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/parts/issue":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/parts/issue",
                        lambda conn, payload: self.service.apply_issue_parts(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/parts/return":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/parts/return",
                        lambda conn, payload: self.service.apply_return_parts(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/parts/recall":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/parts/recall",
                        lambda conn, payload: self.service.apply_recall_batch(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                # ------------------------------------------------ water settle
                if path == "/api/water/scheme":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/water/scheme",
                        lambda conn, payload: self.service.apply_water_scheme(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/water/corrections":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/water/corrections",
                        lambda conn, payload: self.service.apply_water_correction(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/water/bills":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/water/bills",
                        lambda conn, payload: self.service.apply_issue_bill(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                if path == "/api/water/payments":
                    actor = self._resolve_actor()
                    self._require_role(actor, "admin")
                    self._run_mutation(
                        body, actor, "POST /api/water/payments",
                        lambda conn, payload: self.service.apply_register_payment(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                m = ORDER_INSTALL_RE.match(path)
                if m:
                    code = unquote(m.group(1))
                    actor = self._resolve_actor()
                    self._require_role(actor, "applicant")
                    # The path identifies the order; a mismatched body field
                    # is rejected rather than silently overriding it.
                    body_code = body.get("order_code")
                    if body_code is not None and body_code != code:
                        raise ApiError(
                            400, "order_code_mismatch",
                            "请求体中的 order_code 与路径工单编号不一致",
                        )
                    self._run_mutation(
                        body, actor, f"POST /api/orders/{{code}}/parts/install:{code}",
                        lambda conn, payload: self.service.apply_install_parts(
                            conn, actor, body["request_no"].strip(),
                            {**payload, "order_code": code},
                        ),
                    )
                    return

                if path == "/api/orders":
                    actor = self._resolve_actor()
                    self._require_role(actor, "applicant")
                    self._run_mutation(
                        body, actor, "POST /api/orders",
                        lambda conn, payload: self.service.apply_create_order(
                            conn, actor, body["request_no"].strip(), payload
                        ),
                    )
                    return

                m = ORDER_CONSENT_RE.match(path)
                if m:
                    code = unquote(m.group(1))
                    actor = self._resolve_actor()
                    self._require_role(actor, "group")
                    self._run_mutation(
                        body, actor, f"POST /api/orders/{{code}}/consents:{code}",
                        lambda conn, payload: self.service.apply_sign_consent(
                            conn, actor, body["request_no"].strip(), code, payload
                        ),
                    )
                    return

                m = ORDER_START_RE.match(path)
                if m:
                    code = unquote(m.group(1))
                    actor = self._resolve_actor()
                    self._require_role(actor, "applicant")
                    self._run_mutation(
                        body, actor, f"POST /api/orders/{{code}}/start:{code}",
                        lambda conn, payload: self.service.apply_start(
                            conn, actor, body["request_no"].strip(), code
                        ),
                    )
                    return

                m = ORDER_COMPLETE_RE.match(path)
                if m:
                    code = unquote(m.group(1))
                    actor = self._resolve_actor()
                    self._require_role(actor, "applicant")
                    self._run_mutation(
                        body, actor, f"POST /api/orders/{{code}}/complete:{code}",
                        lambda conn, payload: self.service.apply_complete(
                            conn, actor, body["request_no"].strip(), code
                        ),
                    )
                    return

                raise ApiError(404, "not_found", f"未知路径 {path}")
            except ApiError as exc:
                self._send_error(exc)
            except Exception:  # pragma: no cover - defensive 500
                traceback.print_exc()
                try:
                    self._send_json(500, {"error": {
                        "code": "internal_error",
                        "message": "服务器内部错误，详见服务端日志"}})
                except Exception:
                    pass

    GardenHandler.service = service
    return GardenHandler


def create_server(db_path: str | Path, host: str = "127.0.0.1",
                 port: int = 0) -> tuple[ThreadingHTTPServer, GardenService]:
    service = GardenService(db_path)
    handler = make_handler(service)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd, service


def main() -> None:
    host = os.environ.get("GARDEN_HOST", "127.0.0.1")
    port = int(os.environ.get("GARDEN_PORT", "8000"))
    default_db = Path(__file__).resolve().parent.parent / "data" / "garden.db"
    db_path = os.environ.get("GARDEN_DB", str(default_db))
    httpd, service = create_server(db_path, host, port)
    actual_port = httpd.server_address[1]
    print("=" * 72)
    print("共耕园灌溉维修协同后端已启动（Python 标准库 + SQLite）")
    print(f"  监听地址 : http://{host}:{actual_port}")
    print(f"  数据库   : {db_path}")
    print("  模拟身份 :")
    for a in service.list_actors():
        print(f"    - {a['actor_id']:<16} role={a['role']:<9} "
              f"token={a['token']}  ({a['name']})")
    print("  健康检查 : GET /api/health")
    print("  停止服务 : Ctrl+C")
    print("=" * 72)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭……")
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":  # pragma: no cover
    main()
