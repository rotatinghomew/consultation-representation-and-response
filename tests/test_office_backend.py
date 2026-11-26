"""End-to-end policy tests for the consultation office backend."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from office.server import create_server
from office.service import OfficeError, OfficeService


ROOT = Path(__file__).resolve().parents[1]


class FakePartner:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.query_count: dict[str, int] = {}

    def submit_operation(self, payload: dict) -> dict:
        self.requests.append(payload)
        return {
            "http_status": 202,
            "body": {"operation_id": payload["operation_id"], "state": "accepted"},
            "recovered": False,
        }

    def query_operation(self, operation_id: str) -> dict:
        self.query_count[operation_id] = self.query_count.get(operation_id, 0) + 1
        return {
            "operation_id": operation_id,
            "state": "completed",
            "receipt_id": "external-" + operation_id,
        }


class OfficeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.partner = FakePartner()
        self.office = OfficeService(":memory:", partner=self.partner)
        self.addCleanup(self.office.close)

    def _work_ids(self, receipt_id: str) -> list[str]:
        tracking = self.office.track_receipt(receipt_id)
        return [w["id"] for s in tracking["submissions"] for w in s["work_items"]]

    def test_original_receipt_preserves_text_and_split_routing(self) -> None:
        tracking = self.office.track_receipt("group-letter-1")
        self.assertEqual(2, len(tracking["submissions"]))
        self.assertEqual("培训中记录教龄和任教学科。", tracking["original_received_texts"][0]["text"])
        self.assertEqual("v1", tracking["original_received_texts"][0]["version"])

        by_claim = {s["claim"]: s for s in tracking["submissions"]}
        field_work = by_claim["字段最少范围"]["work_items"][0]
        permission_work = by_claim["权限与流转"]["work_items"][0]
        self.assertEqual("培训处", field_work["desk"])
        self.assertEqual("new-a1", field_work["current_paragraph"]["id"])
        self.assertEqual("档案处", permission_work["desk"])
        self.assertEqual("new-a2", permission_work["current_paragraph"]["id"])
        self.assertNotEqual(field_work["id"], permission_work["id"])

    def test_independent_representation_claims_and_direct_submission_survive_withdrawal(self) -> None:
        field = next(
            x for x in self.office.list_representation(group="group-g", claim="字段最少范围")
            if x["school"] == "s1"
        )
        self.assertTrue(field["active_claim"])
        self.assertTrue(field["can_name"])

        tracking = self.office.track_receipt("group-letter-1")
        by_claim = {s["claim"]: s for s in tracking["submissions"]}
        field_rep = by_claim["字段最少范围"]["representation"]
        self.assertEqual(["s1", "s2"], field_rep["active_schools"])
        self.assertEqual(["s1"], field_rep["named_schools"])
        self.assertFalse(field_rep["may_call_all_school_opinion"])
        self.assertIn("部分成员院校", field_rep["public_wording"])

        permission_rep = by_claim["权限与流转"]["representation"]
        self.assertIn("s1", permission_rep["withdrawn_schools"])
        self.assertEqual([], permission_rep["active_schools"])

        # A later naming-only change must not be inferred as an authorization change.
        updated = self.office.claim_representation({
            "group": "group-g", "school": "s2", "claim": "字段最少范围", "named": True,
        })
        state = updated["states"][0]
        self.assertEqual("confirm", state["decision"])
        self.assertTrue(state["can_name"])

        direct = self.office.track_receipt("file-3")
        direct_submission = direct["submissions"][0]
        self.assertEqual("school", direct_submission["representation"]["kind"])
        self.assertTrue(direct_submission["representation"]["active"])
        self.assertIn("不受影响", direct_submission["representation"]["independence_notice"])

    def test_same_claim_is_merged_but_authors_remain_separate(self) -> None:
        cases = self.office.list_cases()
        permission_case = next(c for c in cases if c["claim"] == "权限与流转")
        ids = {m["submission_id"] for m in permission_case["members"]}
        self.assertEqual({"file-2", "file-3"}, ids)
        ledger = {(x["submission_id"], x["sender"], x["supported_claim"]) for x in permission_case["author_claim_ledger"]}
        self.assertIn(("file-2", "group-g", "权限与流转"), ledger)
        self.assertIn(("file-3", "s1", "权限与流转"), ledger)

    def test_split_items_block_receipt_completion_until_every_claim_is_publishable(self) -> None:
        tracking = self.office.track_receipt("group-letter-1")
        w_field = next(s for s in tracking["submissions"] if s["claim"] == "字段最少范围")["work_items"][0]["id"]
        w_permission = next(s for s in tracking["submissions"] if s["claim"] == "权限与流转")["work_items"][0]["id"]

        self.office.complete_work_item(w_field, {
            "outcome": "adopted",
            "summary": "删除教龄项，培训记录只保留任教学科。",
            "publishable": True,
            "actor": "培训处",
        })
        with self.assertRaises(OfficeError) as ctx:
            self.office.complete_receipt("group-letter-1", actor="办公室")
        self.assertEqual("receipt_not_ready", ctx.exception.code)
        self.assertEqual(1, len(ctx.exception.details))
        self.assertEqual("work_pending", ctx.exception.details[0]["reason"])

        with self.assertRaises(OfficeError) as wrong_clause:
            self.office.complete_work_item(w_permission, {
                "outcome": "adopted",
                "summary": "误用了字段范围条款 new-a1 的结论。",
                "target_paragraph_id": "new-a1",
                "publishable": True,
            })
        self.assertEqual("wrong_clause_conclusion", wrong_clause.exception.code)

        self.office.complete_work_item(w_permission, {
            "outcome": "adopted",
            "summary": "教师信息改为分校保管，并明确流转权限。",
            "publishable": True,
            "actor": "档案处",
        })
        completed = self.office.complete_receipt("group-letter-1", actor="办公室")
        self.assertEqual("completed", completed["status"])
        self.assertIsNotNone(completed["closed_at"])

    def test_unconsented_experience_cannot_be_hidden_only_by_removing_name_field(self) -> None:
        tracking = self.office.track_receipt("file-4")
        work_id = tracking["submissions"][0]["work_items"][0]["id"]
        self.office.complete_work_item(work_id, {
            "outcome": "partially_adopted",
            "summary": "调整为使用学期结束时复核，时间安排采纳。",
            "publishable": True,
            "actor": "使用监测组",
        })
        with self.assertRaises(OfficeError) as ctx:
            self.office.create_reply({
                "receipt_id": "file-4",
                "approved_version": "bad-1",
                "approver": "发布员",
                "public_text": "经复核，时间调整为学期结束时。两轮使用情况复核的教务手记将作为附件公开。",
                "approve": True,
            })
        self.assertEqual("publication_preflight_failed", ctx.exception.code)
        codes = {v["code"] for v in ctx.exception.details["violations"]}
        self.assertIn("restricted_material_in_body", codes)

        with self.assertRaises(OfficeError):
            self.office.create_reply({
                "receipt_id": "file-4",
                "approved_version": "bad-2",
                "approver": "发布员",
                "public_text": "经复核，时间调整为学期结束时，并参考本校教务手记做法。",
                "citations": ["ev-2"],
                "approve": True,
            })

    def test_publish_withdraw_and_replace_keeps_basis_internal_and_public_search_clean(self) -> None:
        tracking = self.office.track_receipt("file-3")
        work_id = tracking["submissions"][0]["work_items"][0]["id"]
        self.office.complete_work_item(work_id, {
            "outcome": "adopted",
            "summary": "采纳分校隔离目录和最小授权做法。",
            "publishable": True,
        })
        created = self.office.create_reply({
            "receipt_id": "file-3",
            "approved_version": "revision-1",
            "approver": "发布人员甲",
            "public_text": (
                "经研究，教师信息须分校保管。院校经验表明班组目录和最小授权可行，"
                "“合成院校青泉校区的班组目录证明”可作为操作示例。"
            ),
            "citations": [{"subject_id": "ev-1"}],
            "approve": True,
            "publish": True,
            "operation_id": "op-publish-1",
        })
        notice = created["notice"]
        self.assertEqual("op-publish-1", self.partner.requests[-1]["operation_id"])
        self.assertEqual("publish", self.partner.requests[-1]["action"])

        polled = self.office.poll_operation("op-publish-1")
        self.assertEqual("completed", polled["partner_state"])
        public = self.office.public_notice(notice)
        self.assertTrue(public["citable"])
        self.assertEqual("revision-1", public["approved_version"])

        affected = self.office.set_quote_consent({
            "subject_id": "ev-1", "active": False, "reason": "发布前未完成的补充同意被撤回",
        })
        self.assertEqual(notice, affected["affected_notices"][0]["notice"])
        withdrawn = self.office.public_notice(notice)
        self.assertFalse(withdrawn["citable"])
        self.assertIsNone(withdrawn["public_text"])
        self.assertEqual("withdrawn_awaiting_replacement", withdrawn["revision_state"])

        replacement = self.office.create_replacement(notice, {
            "new_version": "revision-2",
            "approver": "发布人员甲",
            "public_text": "经研究，教师信息须分校保管，并按班组目录实施最小授权。",
            "replacement_note": "应院校要求删除其经验原文，改为不引用具体材料的说明。",
            "operation_id": "op-replace-1",
            "replaces_operation_id": "op-publish-1",
            "send": True,
        })
        self.assertEqual("replace", self.partner.requests[-1]["action"])
        self.assertEqual("op-publish-1", self.partner.requests[-1]["replaces_operation_id"])
        self.assertEqual("revision-2", self.partner.requests[-1]["approved_version"])

        self.office.poll_operation("op-replace-1")
        current = self.office.public_notice(notice)
        self.assertTrue(current["citable"])
        self.assertEqual("revision-2", current["approved_version"])
        self.assertNotIn("青泉", current["public_text"])
        self.assertEqual("completed", current["revision_progress"]["operations"][-1]["state"])

        search = self.office.public_search("青泉")
        self.assertEqual(0, len(search["results"]))
        all_public = self.office.public_search()
        self.assertFalse(any("青泉" in (r.get("public_text") or "") for r in all_public["results"]))

        history = self.office.get_reply_history(notice)
        old_version = next(v for v in history["versions"] if v["version"] == "revision-1")
        self.assertTrue(old_version["restricted"])
        old_operation = self.office.get_operation("op-publish-1", actor="office")
        self.assertEqual("internal_restricted", old_operation["visibility"])
        limited = self.office.get_operation("op-publish-1", actor="public")
        self.assertNotIn("request", limited)

    def test_supplement_can_issue_new_receipt_without_overwriting_original_case(self) -> None:
        tracking = self.office.track_receipt("group-letter-1")
        work_id = tracking["submissions"][0]["work_items"][0]["id"]
        self.office.complete_work_item(work_id, {
            "outcome": "adopted", "summary": "已有前半段结论，保留不覆盖。", "publishable": True,
        })
        before = self.office.track_receipt("group-letter-1")
        old_conclusion = before["submissions"][0]["work_items"][0]["conclusion"]["summary"]

        result = self.office.review_scope("group-letter-1", {
            "unit": "s4",
            "mode": "direct_supplement",
            "issue_separate_receipt": True,
            "claim": "后半段实训流转",
            "paragraph": "new-a2",
            "version": "v2",
            "text": "代表稿未包括后半段，现由本校直接补交实训流转意见。",
            "actor": "办公室值班员",
        })
        review = result["scope_review"]
        self.assertTrue(review["receipt_issued"])
        new_receipt = review["issued_receipt_id"]
        self.assertNotEqual("group-letter-1", new_receipt)
        self.assertEqual("group-letter-1", result["new_tracking"]["parent_receipt_id"])

        after_old = self.office.track_receipt("group-letter-1")
        self.assertEqual(
            old_conclusion,
            after_old["submissions"][0]["work_items"][0]["conclusion"]["summary"],
        )
        self.assertIn(work_id, review["preserved_work_items"])
        self.assertEqual(old_conclusion, review["preserved_conclusions"][0]["summary"])

        same_receipt = self.office.review_scope("group-letter-1", {
            "unit": "s5",
            "mode": "redivide_scope",
            "issue_separate_receipt": False,
            "accepted_claims": ["字段最少范围"],
            "excluded_claims": ["后半段实训流转"],
            "note": "后半段另案受理，原收件范围保留。",
        })
        self.assertFalse(same_receipt["scope_review"]["receipt_issued"])

    def test_delivery_failure_keeps_operation_for_same_payload_retry(self) -> None:
        from office.partner_client import PartnerUnavailable

        class FlakyPartner:
            def __init__(self) -> None:
                self.calls = 0

            def submit_operation(self, payload):
                self.calls += 1
                if self.calls == 1:
                    raise PartnerUnavailable("connection refused")
                return {"http_status": 202, "body": {"operation_id": payload["operation_id"], "state": "accepted"}}

            def query_operation(self, operation_id):
                return {"operation_id": operation_id, "state": "completed", "receipt_id": "retry-receipt"}

        tracking = self.office.track_receipt("file-4")
        work_id = tracking["submissions"][0]["work_items"][0]["id"]
        self.office.complete_work_item(work_id, {
            "outcome": "clarified", "summary": "复核时间已在新版条款中明确。", "publishable": True,
        })
        reply = self.office.create_reply({
            "receipt_id": "file-4", "approved_version": "rev-1", "approver": "发布员",
            "public_text": "复核时间已调整为使用学期结束时，便于汇总两轮使用情况。", "approve": True,
        })
        self.office.partner = FlakyPartner()
        with self.assertRaises(OfficeError) as ctx:
            self.office.publish_reply(reply["notice"], {"operation_id": "retry-op"})
        self.assertEqual("partner_delivery_failed", ctx.exception.code)
        failed = self.office.get_operation("retry-op")
        self.assertEqual("delivery_failed", failed["partner_state"])

        retried = self.office.retry_operation("retry-op")
        self.assertEqual("accepted", retried["partner_state"])
        completed = self.office.poll_operation("retry-op")
        self.assertEqual("completed", completed["partner_state"])

    def test_new_intake_accepts_version_paragraph_opinion_and_role(self) -> None:
        received = self.office.receive({
            "body_version": "v3",
            "paragraph": "future-1",
            "section": "20",
            "paragraph_text": "未来草案中的实训记录范围。",
            "opinion": "建议增加无障碍复核。",
            "submitter_role": "school",
            "sender": "s9",
            "named": False,
        })
        receipt_id = received["receipt_id"]
        submission_id = received["submission_id"]
        self.assertEqual("v3", received["submissions"][0]["original_target_paragraph"]["version"])
        self.assertEqual("未来草案中的实训记录范围。", received["original_received_texts"][0]["text"])
        self.assertEqual("claim_required", received["submissions"][0]["routing_status"])

        new_paragraph = self.office.add_paragraph({
            "id": "future-2", "version": "v3", "section": "21", "text": "无障碍复核条款。",
        })
        mapping = self.office.add_mapping({
            "earlier": "future-1", "later": new_paragraph["id"],
            "claim": "无障碍复核", "desk": "条件保障处",
        })
        self.assertEqual([], mapping["routed_work_items"])
        classified = self.office.classify_submission(submission_id, {"claim": "无障碍复核"})
        self.assertTrue(classified["routed"])
        tracked = self.office.track_receipt(receipt_id)
        self.assertEqual("条件保障处", tracked["submissions"][0]["work_items"][0]["desk"])

    def test_representative_intake_requires_represented_schools(self) -> None:
        with self.assertRaises(OfficeError) as ctx:
            self.office.receive({
                "version": "v1", "paragraph": "old-a", "opinion": "缺少被代表单位",
                "role": "representative", "sender": "group-x",
            })
        self.assertEqual("represented_required", ctx.exception.code)


class HttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.office = OfficeService(":memory:", partner=FakePartner())
        self.server = create_server("127.0.0.1", 0, service=self.office)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.base = "http://127.0.0.1:" + str(self.server.server_address[1])

    def request(self, method: str, path: str, payload: dict | None = None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = Request(self.base + path, data=data, method=method,
                      headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urlopen(req, timeout=3) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_health_track_intake_and_public_search(self) -> None:
        status, health = self.request("GET", "/health")
        self.assertEqual(200, status)
        self.assertTrue(health["ok"])

        status, tracking = self.request("GET", "/track/group-letter-1")
        self.assertEqual(200, status)
        self.assertEqual("group-letter-1", tracking["receipt_id"])
        self.assertIn("培训中记录教龄", tracking["original_received_texts"][0]["text"])

        status, created = self.request("POST", "/intake", {
            "version": "v1", "paragraph": "old-b", "role": "school", "sender": "s8",
            "opinion": "建议增加跨学期复核提醒。", "claim": "复核时间",
        })
        self.assertEqual(201, status, created)
        receipt_id = created["receipt_id"]
        status, fetched = self.request("GET", f"/track/{receipt_id}")
        self.assertEqual(200, status)
        self.assertEqual("使用监测组", fetched["submissions"][0]["work_items"][0]["desk"])

        status, results = self.request("GET", "/public/search?q=nothing")
        self.assertEqual(200, status)
        self.assertIn("results", results)

        status, error = self.request("GET", "/track/missing")
        self.assertEqual(404, status)
        self.assertEqual("receipt_not_found", error["code"])


class PartnerRecoveryTests(unittest.TestCase):
    def test_gateway_recovers_accepted_then_disconnected_operation(self) -> None:
        from partner.server import Partner
        from office.partner_client import PartnerGateway

        contract = json.loads((ROOT / "partner" / "exchange.json").read_text(encoding="utf-8"))
        partner_server = Partner(0, contract, disconnect=True)
        thread = Thread(target=partner_server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(partner_server.shutdown)
        self.addCleanup(partner_server.server_close)
        self.addCleanup(thread.join, 2)

        port = partner_server.server_address[1]
        gateway = PartnerGateway(f"http://127.0.0.1:{port}", timeout=2)
        payload = {
            "operation_id": "recovery-op",
            "action": "publish",
            "notice": "recovery-notice",
            "approved_version": "rev-1",
            "public_text": "连接中断后的同号重试",
        }
        result = gateway.submit_operation(payload)
        self.assertTrue(result["recovered"])
        self.assertEqual(202, result["http_status"])
        completed = gateway.query_operation("recovery-op")
        self.assertEqual("completed", completed["state"])
        self.assertEqual(payload, completed["request"])


if __name__ == "__main__":
    unittest.main()
