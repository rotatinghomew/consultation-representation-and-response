"""JSON HTTP adapter for the consultation backend.

Run with:
    python3 -m office.server --port 8090
"""

from __future__ import annotations

import argparse
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .partner_client import PartnerGateway
from .service import DATA_DIR, OfficeError, OfficeService


class OfficeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], service: OfficeService):
        super().__init__(address, OfficeHandler)
        self.service = service


def create_server(
    host: str = "127.0.0.1",
    port: int = 8090,
    db_path: str | Path = ":memory:",
    *,
    data_dir: str | Path | None = DATA_DIR,
    partner_url: str | None = "http://127.0.0.1:8087",
    service: OfficeService | None = None,
) -> OfficeHTTPServer:
    if service is None:
        partner = PartnerGateway(partner_url) if partner_url else None
        service = OfficeService(db_path, data_dir=data_dir, partner=partner)
    return OfficeHTTPServer((host, port), service)


class OfficeHandler(BaseHTTPRequestHandler):
    server_version = "ConsultationOffice/1.0"

    @property
    def service(self) -> OfficeService:
        return self.server.service  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep unittest output readable.  Set OFFICE_HTTP_DEBUG=1 for access logs.
        import os

        if os.environ.get("OFFICE_HTTP_DEBUG"):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------- responses

    def send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,X-Actor,X-Actor-Role,X-View")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise OfficeError(400, "bad_length", "Content-Length 无效") from exc
        if length < 0 or length > 2_000_000:
            raise OfficeError(413, "body_too_large", "请求体过大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise OfficeError(400, "invalid_json", "请求体不是有效 UTF-8 JSON") from exc
        if not isinstance(payload, dict):
            raise OfficeError(400, "object_required", "请求体必须是 JSON 对象")
        return payload

    def query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {k: v[-1] for k, v in parse_qs(parsed.query).items() if v}

    def actor(self, q: dict[str, str], body: dict[str, Any] | None = None) -> str | None:
        body = body or {}
        return (
            self.headers.get("X-Actor")
            or body.get("actor")
            or body.get("approved_by")
            or q.get("actor")
        )

    def actor_role(self, q: dict[str, str] | None = None, default: str = "submitter") -> str:
        q = q or {}
        role = self.headers.get("X-Actor-Role") or q.get("role")
        if role:
            return role
        if self.headers.get("X-View") == "office" or q.get("view") == "office":
            return "office"
        return default

    def do_OPTIONS(self) -> None:
        self.send_json(204, {})

    # ------------------------------------------------------------------ GET

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            q = self.query()
            result, status = self.route_get(path, q)
            self.send_json(status, result)
        except OfficeError as exc:
            self.send_json(exc.status, {"error": exc.message, "code": exc.code, "details": exc.details})
        except Exception as exc:  # pragma: no cover - defensive HTTP boundary
            self.send_json(500, {"error": "服务器内部错误", "code": "internal_error", "detail": str(exc)})

    def route_get(self, path: str, q: dict[str, str]) -> tuple[Any, int]:
        if path in ("/health", "/api/health"):
            return {"ok": True, "service": "consultation-office"}, 200
        if path in ("/", "/api", "/api/index"):
            return self.api_index(), 200

        if path in ("/paragraphs", "/api/paragraphs"):
            return self.service.list_paragraphs(), 200
        if path in ("/mappings", "/api/mappings"):
            return self.service.list_mappings(), 200
        if path in ("/cases", "/api/cases"):
            return self.service.list_cases(), 200
        if path in ("/work-items", "/api/work-items"):
            return self.service.list_work_items(desk=q.get("desk"), status=q.get("status")), 200
        if path in ("/representation", "/api/representation"):
            return self.service.list_representation(group=q.get("group"), claim=q.get("claim")), 200
        if path in ("/representation/inbox", "/api/representation/inbox", "/claims/inbox", "/api/claims/inbox"):
            return self.service.representation_inbox(q.get("school", "")), 200
        if path in ("/events", "/api/events"):
            return self.service.list_events(aggregate_id=q.get("aggregate_id")), 200

        if path in ("/track", "/api/track"):
            receipt_id = q.get("receipt_id") or q.get("id")
            if not receipt_id:
                if q.get("submitter"):
                    return self.service.track_submitter(q["submitter"]), 200
                raise OfficeError(422, "receipt_id_required", "必须提供 receipt_id 或 submitter")
            actor = self.actor_role(q)
            return self.service.track_receipt(receipt_id, actor=actor, submitter=q.get("submitter")), 200

        m = re.fullmatch(r"/(?:api/)?submitters/([^/]+)/track", path)
        if m:
            return self.service.track_submitter(m.group(1)), 200

        m = re.fullmatch(r"/(?:api/)?receipts/([^/]+)", path)
        if m:
            return self.service.track_receipt(m.group(1), actor=self.actor_role(q, "office"), submitter=q.get("submitter")), 200

        m = re.fullmatch(r"/(?:api/)?track/([^/]+)", path)
        if m:
            actor = self.actor_role(q)
            return self.service.track_receipt(m.group(1), actor=actor, submitter=q.get("submitter")), 200

        m = re.fullmatch(r"/(?:api/)?submissions/([^/]+)", path)
        if m:
            actor = "office" if q.get("view") == "office" else "submitter"
            return self.service.get_submission(m.group(1), actor=actor), 200

        m = re.fullmatch(r"/(?:api/)?cases/([^/]+)", path)
        if m:
            return self.service.get_case(m.group(1)), 200

        m = re.fullmatch(r"/(?:api/)?operations/([^/]+)", path)
        if m:
            return self.service.get_operation(m.group(1), actor=self.actor_role(q, "office")), 200

        if path in ("/public/search", "/api/public/search"):
            return self.service.public_search(q.get("q", "")), 200
        if path in ("/public/replies", "/api/public/replies"):
            return self.service.public_search(q.get("q", "")), 200

        m = re.fullmatch(r"/(?:api/)?public/(?:replies|notices)/([^/]+)", path)
        if m:
            return self.service.public_notice(m.group(1)), 200

        m = re.fullmatch(r"/(?:api/)?(?:replies|public-replies|notices)/([^/]+)/history", path)
        if m:
            return self.service.get_reply_history(m.group(1), actor=self.actor_role(q, "office")), 200

        m = re.fullmatch(r"/(?:api/)?(?:replies|public-replies)/([^/]+)", path)
        if m:
            if q.get("view") == "office" or self.headers.get("X-View") == "office" or self.headers.get("X-Actor-Role") in ("office", "audit"):
                return self.service.get_reply_history(m.group(1), actor=self.actor_role(q, "office")), 200
            return self.service.public_notice(m.group(1)), 200

        raise OfficeError(404, "route_not_found", f"没有 GET {path} 接口")

    # ----------------------------------------------------------------- POST

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path.rstrip("/") or "/"
            body = self.read_json()
            result, status = self.route_post(path, body)
            self.send_json(status, result)
        except OfficeError as exc:
            self.send_json(exc.status, {"error": exc.message, "code": exc.code, "details": exc.details})
        except Exception as exc:  # pragma: no cover - defensive HTTP boundary
            self.send_json(500, {"error": "服务器内部错误", "code": "internal_error", "detail": str(exc)})

    def route_post(self, path: str, body: dict[str, Any]) -> tuple[Any, int]:
        if path in ("/paragraphs", "/api/paragraphs"):
            return self.service.add_paragraph(body), 201
        if path in ("/mappings", "/api/mappings"):
            return self.service.add_mapping(body), 201

        if path in ("/intake", "/api/intake", "/receipts", "/api/receipts", "/submissions", "/api/submissions"):
            return self.service.receive(body), 201

        if path in ("/representation", "/api/representation", "/representation/claims", "/api/representation/claims", "/claims/claim"):
            return self.service.claim_representation(body), 200

        if path in ("/consents/quote", "/api/consents/quote"):
            return self.service.set_quote_consent(body), 200
        if path in ("/consents/naming", "/api/consents/naming"):
            return self.service.set_naming_consent(body), 200

        if path in ("/cases/merge", "/api/cases/merge"):
            return self.service.merge_cases(body), 200

        if path in ("/replies", "/api/replies", "/public-replies", "/api/public-replies"):
            return self.service.create_reply(body), 201

        m = re.fullmatch(r"/(?:api/)?receipts/([^/]+)/route", path)
        if m:
            return self.service.route_receipt(m.group(1)), 200

        m = re.fullmatch(r"/(?:api/)?receipts/([^/]+)/complete", path)
        if m:
            body.setdefault("actor", self.actor({}, body))
            return self.service.complete_receipt(m.group(1), self.actor({}, body)), 200

        m = re.fullmatch(r"/(?:api/)?receipts/([^/]+)/scope-review", path)
        if m:
            return self.service.review_scope(m.group(1), body), 200
        m = re.fullmatch(r"/(?:api/)?receipts/([^/]+)/supplement", path)
        if m:
            body["mode"] = "direct_supplement"
            return self.service.review_scope(m.group(1), body), 200

        m = re.fullmatch(r"/(?:api/)?submissions/([^/]+)/route", path)
        if m:
            return {"routed": self.service.route_submission(m.group(1))}, 200

        m = re.fullmatch(r"/(?:api/)?submissions/([^/]+)/classify", path)
        if m:
            return self.service.classify_submission(m.group(1), body), 200

        m = re.fullmatch(r"/(?:api/)?(?:submissions|opinions)/([^/]+)/claim", path)
        if m:
            return self.service.classify_submission(m.group(1), body), 200

        m = re.fullmatch(r"/(?:api/)?(?:submissions|opinions)/([^/]+)/complete", path)
        if m:
            return self.service.complete_submission(m.group(1), self.actor({}, body)), 200

        m = re.fullmatch(r"/(?:api/)?work-items/([^/]+)/assign", path)
        if m:
            return self.service.assign_work_item(m.group(1), body), 200

        m = re.fullmatch(r"/(?:api/)?work-items/([^/]+)/complete", path)
        if m:
            return self.service.complete_work_item(m.group(1), body), 200

        m = re.fullmatch(r"/(?:api/)?cases/([^/]+)/research", path)
        if m:
            return self.service.add_case_research_note(m.group(1), body), 200
        m = re.fullmatch(r"/(?:api/)?cases/([^/]+)/apply-conclusions", path)
        if m:
            return self.service.apply_case_conclusions(m.group(1), body), 200

        m = re.fullmatch(r"/(?:api/)?replies/([^/]+)/versions", path)
        if m:
            return self.service.create_replacement(m.group(1), body), 201
        m = re.fullmatch(r"/(?:api/)?replies/([^/]+)/approve", path)
        if m:
            return self.service.approve_reply(m.group(1), body), 200
        m = re.fullmatch(r"/(?:api/)?replies/([^/]+)/publish", path)
        if m:
            return self.service.publish_reply(m.group(1), body), 202
        m = re.fullmatch(r"/(?:api/)?replies/([^/]+)/replace", path)
        if m:
            # /replace accepts the new version body directly for a compact workflow.
            if "new_version" in body or ("public_text" in body and "approved_version" not in body):
                version = body.get("approved_version") or body.get("new_version")
                self.service.create_replacement(m.group(1), {**body, "version": version, "send": False, "publish": False})
                return self.service.replace_reply(m.group(1), {**body, "version": version}), 202
            return self.service.replace_reply(m.group(1), body), 202

        m = re.fullmatch(r"/(?:api/)?operations/([^/]+)/poll", path)
        if m:
            return self.service.poll_operation(m.group(1)), 200
        m = re.fullmatch(r"/(?:api/)?operations/([^/]+)/retry", path)
        if m:
            return self.service.retry_operation(m.group(1)), 202

        raise OfficeError(404, "route_not_found", f"没有 POST {path} 接口")

    @staticmethod
    def api_index() -> dict[str, Any]:
        return {
            "name": "征询主张分办与公开答复后端",
            "endpoints": [
                "POST /intake",
                "GET /track/{receipt_id}",
                "GET /track?submitter={school}",
                "GET /representation/inbox?school={school}",
                "POST /mappings",
                "POST /submissions/{id}/classify",
                "POST /representation/claims",
                "POST /receipts/{id}/scope-review",
                "POST /work-items/{id}/complete",
                "POST /submissions/{id}/complete",
                "POST /receipts/{id}/complete",
                "POST /replies",
                "POST /replies/{notice}/approve",
                "POST /replies/{notice}/publish",
                "POST /consents/quote",
                "POST /replies/{notice}/versions",
                "POST /replies/{notice}/replace",
                "POST /operations/{operation_id}/poll",
                "GET /public/search?q=",
                "GET /public/replies/{notice}",
            ],
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="征询办公室一体化后端")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8090")))
    parser.add_argument("--db", default=os.environ.get("OFFICE_DB", "office_state.sqlite3"), help="SQLite 文件路径；内存演练可用 :memory:")
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument("--partner-url", default=os.environ.get("PARTNER_URL", "http://127.0.0.1:8087"))
    parser.add_argument("--no-partner", action="store_true", help="不连接公示伙伴，只记录待投递操作")
    args = parser.parse_args(argv)

    partner_url = None if args.no_partner else args.partner_url
    server = create_server(args.host, args.port, args.db, data_dir=args.data_dir, partner_url=partner_url)
    print(f"征询办公室后端运行在 http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.service.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
