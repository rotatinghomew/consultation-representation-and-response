"""Core backend for consultation intake, routing, claims and public replies.

The service is intentionally framework-free.  HTTP adapters and tests can call
these methods directly, while all state remains in SQLite so an office can run
it as one persistent backend.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .partner_client import PartnerError


DATA_DIR = Path(__file__).resolve().parents[1] / "data"

SCHOOL_ROLES = {"school", "direct", "unit", "institution", "院校", "学校"}
REPRESENTATIVE_ROLES = {
    "representative",
    "group",
    "consortium",
    "joint",
    "community",
    "代表",
    "教研共同体",
    "共同体",
}
DECISION_ALIASES = {
    "confirm": "confirm",
    "confirmed": "confirm",
    "claim": "confirm",
    "claimed": "confirm",
    "accept": "confirm",
    "accepted": "confirm",
    "认领": "confirm",
    "确认": "confirm",
    "同意": "confirm",
    "decline": "decline",
    "declined": "decline",
    "reject": "decline",
    "rejected": "decline",
    "disclaim": "decline",
    "不认领": "decline",
    "拒绝": "decline",
    "withdraw": "withdraw",
    "withdrawn": "withdraw",
    "retract": "withdraw",
    "retracted": "withdraw",
    "revoke": "withdraw",
    "revoked": "withdraw",
    "撤回": "withdraw",
    "撤销": "withdraw",
}
OUTCOMES = {"adopted", "partially_adopted", "not_adopted", "clarified"}
OUTCOME_LABELS = {
    "adopted": "采纳",
    "partially_adopted": "部分采纳",
    "not_adopted": "未采纳",
    "clarified": "作说明",
}


class OfficeError(Exception):
    def __init__(
        self,
        status: int = 400,
        code: str = "bad_request",
        message: str = "请求无法处理",
        details: dict[str, Any] | list[Any] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value: str | None, default: Any = None) -> Any:
    if value is None:
        return default
    return json.loads(value)


def pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None and data[key] != "":
            return data[key]
    return default


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def normalize_decision(value: Any) -> str:
    if not isinstance(value, str):
        raise OfficeError(400, "invalid_decision", "认领决定必须是 confirm、decline 或 withdraw")
    key = value.strip().lower()
    if key not in DECISION_ALIASES:
        raise OfficeError(400, "invalid_decision", f"不支持的认领决定：{value}")
    return DECISION_ALIASES[key]


def normalize_role(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OfficeError(422, "role_required", "必须说明提交者角色")
    role = value.strip().lower()
    if role in SCHOOL_ROLES:
        return "school"
    if role in REPRESENTATIVE_ROLES:
        return "representative"
    raise OfficeError(422, "invalid_role", "提交者角色必须是 school 或 representative")


class OfficeService:
    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        data_dir: str | Path | None = DATA_DIR,
        partner: Any | None = None,
        seed: bool = True,
    ):
        self.db_path = str(db_path)
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self._lock = threading.RLock()
        self.partner = partner
        self._init_schema()
        if seed and data_dir is not None and self._is_empty():
            self.seed_data(Path(data_dir))

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "OfficeService":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ schema

    def _init_schema(self) -> None:
        with self._lock, self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS paragraphs (
                    id TEXT PRIMARY KEY,
                    version TEXT NOT NULL,
                    section TEXT,
                    text TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mappings (
                    id TEXT PRIMARY KEY,
                    earlier TEXT NOT NULL,
                    later TEXT NOT NULL,
                    issue TEXT NOT NULL,
                    desk TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS submissions (
                    id TEXT PRIMARY KEY,
                    receipt_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    role TEXT NOT NULL,
                    claim TEXT,
                    paragraph_id TEXT,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rep_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT,
                    source_id TEXT,
                    group_id TEXT NOT NULL,
                    school TEXT NOT NULL,
                    claim TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    named INTEGER NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    id TEXT PRIMARY KEY,
                    owner TEXT,
                    submission_id TEXT,
                    text TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS consent_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT,
                    kind TEXT NOT NULL,
                    subject_type TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    claim TEXT,
                    active INTEGER NOT NULL,
                    reason TEXT,
                    actor TEXT,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cases (
                    id TEXT PRIMARY KEY,
                    claim TEXT NOT NULL,
                    status TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS case_members (
                    case_id TEXT NOT NULL,
                    submission_id TEXT NOT NULL,
                    PRIMARY KEY (case_id, submission_id)
                );
                CREATE TABLE IF NOT EXISTS work_items (
                    id TEXT PRIMARY KEY,
                    submission_id TEXT NOT NULL,
                    case_id TEXT,
                    mapping_id TEXT,
                    desk TEXT,
                    paragraph_id TEXT,
                    status TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scope_reviews (
                    id TEXT PRIMARY KEY,
                    receipt_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replies (
                    notice TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    current_version TEXT,
                    public_version TEXT,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reply_versions (
                    notice TEXT NOT NULL,
                    version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    restricted INTEGER NOT NULL DEFAULT 0,
                    public_text TEXT,
                    data TEXT NOT NULL,
                    PRIMARY KEY (notice, version)
                );
                CREATE TABLE IF NOT EXISTS reply_links (
                    notice TEXT NOT NULL,
                    version TEXT NOT NULL,
                    submission_id TEXT,
                    work_item_id TEXT
                );
                CREATE TABLE IF NOT EXISTS operations (
                    operation_id TEXT PRIMARY KEY,
                    notice TEXT NOT NULL,
                    action TEXT NOT NULL,
                    replaces_operation_id TEXT,
                    partner_state TEXT,
                    external_receipt_id TEXT,
                    visibility TEXT NOT NULL,
                    request TEXT NOT NULL,
                    response TEXT,
                    last_error TEXT,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    at TEXT NOT NULL,
                    actor TEXT,
                    event_type TEXT NOT NULL,
                    aggregate_type TEXT NOT NULL,
                    aggregate_id TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_submissions_receipt ON submissions(receipt_id);
                CREATE INDEX IF NOT EXISTS idx_work_submission ON work_items(submission_id);
                CREATE INDEX IF NOT EXISTS idx_links_notice ON reply_links(notice, version);
                CREATE INDEX IF NOT EXISTS idx_operations_notice ON operations(notice);
                """
            )

    def _is_empty(self) -> bool:
        row = self.db.execute("SELECT COUNT(*) AS n FROM paragraphs").fetchone()
        return row["n"] == 0

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:10]}"

    def _event(
        self,
        event_type: str,
        aggregate_type: str,
        aggregate_id: str,
        data: dict[str, Any] | None = None,
        actor: str | None = None,
    ) -> None:
        self.db.execute(
            "INSERT INTO events(at, actor, event_type, aggregate_type, aggregate_id, data) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (now_iso(), actor, event_type, aggregate_type, aggregate_id, dumps(data or {})),
        )

    # ------------------------------------------------------------------- seed

    def seed_data(self, data_dir: Path) -> None:
        def read(name: str) -> list[dict[str, Any]]:
            return json.loads((data_dir / f"{name}.json").read_text(encoding="utf-8"))

        with self._lock, self.db:
            paragraphs = read("paragraphs")
            mappings = read("mapping")
            submissions = read("submissions")
            representations = read("representation")
            evidence = read("evidence")

            for row in paragraphs:
                self.db.execute(
                    "INSERT INTO paragraphs(id, version, section, text, data) VALUES (?,?,?,?,?)",
                    (row["id"], row["version"], row.get("section"), row["text"], dumps(row)),
                )
            for row in mappings:
                self.db.execute(
                    "INSERT INTO mappings(id, earlier, later, issue, desk, data) VALUES (?,?,?,?,?,?)",
                    (row["id"], row["earlier"], row["later"], row["issue"], row["desk"], dumps(row)),
                )
            receipt_ids: set[str] = set()
            for row in submissions:
                receipt_id = row["filing"]
                if receipt_id not in receipt_ids:
                    receipt_ids.add(receipt_id)
                    receipt = {
                        "id": receipt_id,
                        "status": "received",
                        "sender": row["sender"],
                        "submitter_role": "representative" if len(row["represented"]) > 1 or row["sender"] not in row["represented"] else "school",
                        "represented": row["represented"],
                        "created_at": now_iso(),
                        "submission_ids": [],
                        "seed": True,
                    }
                    self.db.execute(
                        "INSERT INTO receipts(id,status,data) VALUES (?,?,?)",
                        (receipt_id, "received", dumps(receipt)),
                    )
                role = "representative" if len(row["represented"]) > 1 or row["sender"] not in row["represented"] else "school"
                target = self._paragraph_snapshot(row["paragraph"])
                data = dict(row)
                data["submitter_role"] = role
                data["target_paragraph"] = target
                data["received_at"] = now_iso()
                self.db.execute(
                    "INSERT INTO submissions(id,receipt_id,sender,role,claim,paragraph_id,data) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (row["id"], receipt_id, row["sender"], role, row.get("claim"), row["paragraph"], dumps(data)),
                )
                self.db.execute(
                    "INSERT INTO consent_events(id,kind,subject_type,subject_id,claim,active,reason,actor,data) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        self._new_id("consent"),
                        "quote",
                        "submission_quote",
                        row["id"],
                        row.get("claim"),
                        1 if row.get("public_quote") else 0,
                        "来件中的 public_quote 初始意愿",
                        row["sender"],
                        dumps({"initial": True, "public_quote": row.get("public_quote", False)}),
                    ),
                )
                self.db.execute(
                    "INSERT INTO consent_events(id,kind,subject_type,subject_id,claim,active,reason,actor,data) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        self._new_id("consent"),
                        "naming",
                        "school",
                        row["sender"] if role == "school" else row["sender"],
                        row.get("claim"),
                        0,
                        "直接来件未单独记录署名同意，默认不公开署名",
                        "system",
                        dumps({"initial": True}),
                    ),
                )

            for source in representations:
                for claim in as_list(source.get("scope")):
                    data = dict(source)
                    data["scope_claim"] = claim
                    self.db.execute(
                        "INSERT INTO rep_events(id,source_id,group_id,school,claim,decision,named,data) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (
                            self._new_id("rep"),
                            source["id"],
                            source["group"],
                            source["school"],
                            claim,
                            normalize_decision(source["decision"]),
                            1 if source.get("named") else 0,
                            dumps(data),
                        ),
                    )

            for row in evidence:
                sub = self.db.execute(
                    "SELECT data FROM submissions WHERE id=?", (row["submission"],)
                ).fetchone()
                allowed = bool(loads(sub["data"]).get("public_quote")) if sub else False
                self.db.execute(
                    "INSERT INTO evidence(id,owner,submission_id,text,data) VALUES (?,?,?,?,?)",
                    (row["id"], row.get("owner"), row.get("submission"), row["text"], dumps(row)),
                )
                self.db.execute(
                    "INSERT INTO consent_events(id,kind,subject_type,subject_id,claim,active,reason,actor,data) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        self._new_id("consent"),
                        "quote",
                        "evidence",
                        row["id"],
                        None,
                        1 if allowed else 0,
                        "按关联来件的 public_quote 初始化材料引用意愿",
                        row.get("owner"),
                        dumps({"initial": True, "derived_from": row["submission"]}),
                    ),
                )

            for submission in self.db.execute("SELECT id FROM submissions").fetchall():
                self._route_submission(submission["id"])
            for receipt in self.db.execute("SELECT id FROM receipts").fetchall():
                self._refresh_receipt_state(receipt["id"])
            self._event("seed_loaded", "system", "data", {"data_dir": str(data_dir)})

    # ------------------------------------------------------------- paragraphs

    def _paragraph_snapshot(self, paragraph_id: str, version: str | None = None) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM paragraphs WHERE id=?", (paragraph_id,)).fetchone()
        if row is None:
            raise OfficeError(422, "paragraph_not_found", f"找不到段落 {paragraph_id}，且未提供可留存的段落正文")
        snapshot = loads(row["data"])
        if version and row["version"] != version:
            raise OfficeError(
                422,
                "version_mismatch",
                "收件正文版本与段落记录不一致；段号只对当时版次有意义",
                {"paragraph_id": paragraph_id, "expected": row["version"], "received": version},
            )
        return {
            "id": row["id"],
            "version": row["version"],
            "section": row["section"],
            "text": row["text"],
        }

    def add_paragraph(self, payload: dict[str, Any]) -> dict[str, Any]:
        paragraph_id = pick(payload, "id", "paragraph_id", "paragraph")
        version = pick(payload, "version", "body_version", "draft_version")
        text = pick(payload, "text", "paragraph_text", "content")
        section = pick(payload, "section", "section_number", "number")
        if not paragraph_id or not version or text is None:
            raise OfficeError(422, "paragraph_required", "段落必须包含 id/paragraph、version 和 text")
        with self._lock, self.db:
            if self.db.execute("SELECT 1 FROM paragraphs WHERE id=?", (paragraph_id,)).fetchone():
                raise OfficeError(409, "paragraph_exists", f"段落 {paragraph_id} 已存在；新版次应使用新段落编号")
            record = {"id": paragraph_id, "version": version, "section": section, "text": text}
            self.db.execute(
                "INSERT INTO paragraphs(id,version,section,text,data) VALUES (?,?,?,?,?)",
                (paragraph_id, version, section, text, dumps(record)),
            )
            self._event("paragraph_added", "paragraph", paragraph_id, record)
            return record

    def list_paragraphs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [loads(row["data"]) for row in self.db.execute("SELECT data FROM paragraphs ORDER BY id")]

    # ---------------------------------------------------------------- mapping

    def add_mapping(self, payload: dict[str, Any]) -> dict[str, Any]:
        earlier = pick(payload, "earlier", "earlier_paragraph_id", "old_paragraph", "from_paragraph")
        later = pick(payload, "later", "later_paragraph_id", "new_paragraph", "to_paragraph")
        issue = pick(payload, "issue", "claim", "主张")
        desk = pick(payload, "desk", "department", "owner_desk", "经办部门")
        mapping_id = pick(payload, "id", "mapping_id") or self._new_id("map")
        if not all([earlier, later, issue, desk]):
            raise OfficeError(422, "mapping_required", "新旧条款对应必须包含 earlier、later、issue/claim 和 desk")
        with self._lock, self.db:
            old = self.db.execute("SELECT 1 FROM paragraphs WHERE id=?", (earlier,)).fetchone()
            new = self.db.execute("SELECT 1 FROM paragraphs WHERE id=?", (later,)).fetchone()
            if not old or not new:
                raise OfficeError(422, "mapping_paragraph_not_found", "对应关系引用了不存在的段落")
            if self.db.execute("SELECT 1 FROM mappings WHERE id=?", (mapping_id,)).fetchone():
                raise OfficeError(409, "mapping_exists", f"对应关系 {mapping_id} 已存在")
            record = {
                "id": mapping_id,
                "earlier": earlier,
                "later": later,
                "issue": issue,
                "desk": desk,
                "confirmed_by": pick(payload, "confirmed_by", "actor", default="办公室"),
                "confirmed_at": now_iso(),
            }
            self.db.execute(
                "INSERT INTO mappings(id,earlier,later,issue,desk,data) VALUES (?,?,?,?,?,?)",
                (mapping_id, earlier, later, issue, desk, dumps(record)),
            )
            self._event("mapping_confirmed", "mapping", mapping_id, record)
            routed = []
            for sub in self.db.execute(
                "SELECT id FROM submissions WHERE paragraph_id=? AND claim=?", (earlier, issue)
            ).fetchall():
                routed.extend(self._route_submission(sub["id"]))
            record["routed_work_items"] = routed
            return record

    def list_mappings(self) -> list[dict[str, Any]]:
        with self._lock:
            return [loads(row["data"]) for row in self.db.execute("SELECT data FROM mappings ORDER BY id")]

    # --------------------------------------------------------------- intake

    def receive(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise OfficeError(400, "object_required", "请求体必须是 JSON 对象")
        version = pick(payload, "version", "body_version", "draft_version", "doc_version")
        sender = pick(payload, "sender", "submitter", "sender_id", "submitter_id", "单位")
        role_value = pick(payload, "role", "submitter_role", "sender_role")
        if not version:
            raise OfficeError(422, "version_required", "必须提供正文版本")
        if not sender:
            raise OfficeError(422, "sender_required", "必须提供提交者")
        role = normalize_role(role_value)
        represented = as_list(pick(payload, "represented", "schools", "represented_schools", default=[]))
        if role == "school" and not represented:
            represented = [sender]
        if role == "representative":
            if not represented:
                raise OfficeError(422, "represented_required", "代表提交必须列出被代表单位")
            if sender not in represented:
                # The group is the sender; represented schools need not include sender.
                pass

        raw_items = pick(payload, "claims", "items", "opinions", "submissions", default=None)
        if raw_items is None:
            raw_items = [payload]
        if not isinstance(raw_items, list) or not raw_items:
            raise OfficeError(422, "opinion_required", "至少要接收一条正文意见")

        receipt_id = pick(payload, "receipt_id", "filing", "original_receipt_id", "收件号") or self._new_id("rcpt")
        parent_receipt_id = pick(payload, "parent_receipt_id", "supplement_to")
        actor = pick(payload, "actor", "received_by")

        with self._lock, self.db:
            if self.db.execute("SELECT 1 FROM receipts WHERE id=?", (receipt_id,)).fetchone():
                raise OfficeError(409, "receipt_exists", f"收件号 {receipt_id} 已存在；补交应使用 scope-review 或新收件号")
            receipt = {
                "id": receipt_id,
                "status": "received",
                "sender": sender,
                "submitter_role": role,
                "represented": represented,
                "draft_version": version,
                "parent_receipt_id": parent_receipt_id,
                "created_at": now_iso(),
                "received_by": actor,
                "submission_ids": [],
            }
            self.db.execute("INSERT INTO receipts(id,status,data) VALUES (?,?,?)", (receipt_id, "received", dumps(receipt)))
            created: list[dict[str, Any]] = []
            for index, raw in enumerate(raw_items):
                if isinstance(raw, str):
                    raw = {"text": raw}
                if not isinstance(raw, dict):
                    raise OfficeError(422, "invalid_opinion", "正文意见必须是字符串或对象")
                item_version = pick(raw, "version", "body_version", "draft_version", default=version)
                paragraph_ref = pick(raw, "paragraph", "paragraph_id", "target_paragraph", "paragraph_ref")
                if isinstance(paragraph_ref, dict):
                    paragraph_object = paragraph_ref
                    paragraph_ref = pick(paragraph_object, "id", "paragraph_id")
                    for key in ("version", "section", "text", "paragraph_text"):
                        raw.setdefault(key, paragraph_object.get(key))
                if not paragraph_ref or not isinstance(paragraph_ref, str):
                    raise OfficeError(422, "paragraph_required", "每条意见必须提供对应段落编号或段落对象")
                opinion = pick(raw, "opinion", "text", "content", "body", "body_opinion", "意见")
                if opinion is None or not str(opinion).strip():
                    raise OfficeError(422, "opinion_required", "必须提供正文意见 text/opinion")
                claim = pick(raw, "claim", "issue", "主张")
                target = self._resolve_or_create_paragraph(raw, paragraph_ref, item_version)
                submission_id = pick(raw, "id", "submission_id") or self._new_id("file")
                if self.db.execute("SELECT 1 FROM submissions WHERE id=?", (submission_id,)).fetchone():
                    raise OfficeError(409, "submission_exists", f"意见编号 {submission_id} 已存在")
                public_quote = bool(pick(raw, "public_quote", "quote_consent", default=False))
                direct_named = bool(pick(raw, "named", "allow_naming", "public_naming_consent", default=False))
                sub_role = normalize_role(pick(raw, "role", "submitter_role", default=role_value)) if pick(raw, "role", "submitter_role") else role
                sub_sender = pick(raw, "sender", "submitter", default=sender)
                sub_represented = as_list(pick(raw, "represented", "schools", default=represented))
                if sub_role == "school" and not sub_represented:
                    sub_represented = [sub_sender]
                record = {
                    "id": submission_id,
                    "sender": sub_sender,
                    "represented": sub_represented,
                    "paragraph": target["id"],
                    "claim": claim,
                    "public_quote": public_quote,
                    "text": opinion,
                    "filing": receipt_id,
                    "submitter_role": sub_role,
                    "target_paragraph": target,
                    "received_at": now_iso(),
                    "source_index": index,
                }
                self.db.execute(
                    "INSERT INTO submissions(id,receipt_id,sender,role,claim,paragraph_id,data) VALUES (?,?,?,?,?,?,?)",
                    (submission_id, receipt_id, sub_sender, sub_role, claim, target["id"], dumps(record)),
                )
                self.db.execute(
                    "INSERT INTO consent_events(id,kind,subject_type,subject_id,claim,active,reason,actor,data) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (self._new_id("consent"), "quote", "submission_quote", submission_id, claim, int(public_quote),
                     "收件时提交者表达的引用意愿", sub_sender, dumps({"initial": True})),
                )
                self.db.execute(
                    "INSERT INTO consent_events(id,kind,subject_type,subject_id,claim,active,reason,actor,data) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (self._new_id("consent"), "naming", "school", sub_sender, claim, int(direct_named),
                     "收件时记录的直接来件署名意愿", sub_sender, dumps({"initial": True})),
                )
                work_items = self._route_submission(submission_id)
                record["work_item_ids"] = [w["id"] for w in work_items]
                created.append(record)
            receipt["submission_ids"] = [r["id"] for r in created]
            self.db.execute("UPDATE receipts SET data=? WHERE id=?", (dumps(receipt), receipt_id))
            self._refresh_receipt_state(receipt_id)
            self._event("receipt_received", "receipt", receipt_id, {"submission_ids": receipt["submission_ids"]}, actor)
            tracking = self.track_receipt(receipt_id, actor="office")
            tracking["created_submission_ids"] = [item["id"] for item in created]
            if len(created) == 1:
                tracking["submission_id"] = created[0]["id"]
                tracking["created"] = created[0]
            return tracking

    def _resolve_or_create_paragraph(self, raw: dict[str, Any], paragraph_ref: Any, version: str) -> dict[str, Any]:
        if not isinstance(paragraph_ref, str):
            raise OfficeError(422, "invalid_paragraph", "paragraph 应为段落编号")
        row = self.db.execute("SELECT * FROM paragraphs WHERE id=?", (paragraph_ref,)).fetchone()
        if row:
            return self._paragraph_snapshot(paragraph_ref, version)
        text = pick(raw, "paragraph_text", "target_text", "original_paragraph_text")
        if text is None:
            raise OfficeError(422, "paragraph_snapshot_required", f"未知段落 {paragraph_ref} 必须同时提供 paragraph_text")
        section = pick(raw, "section", "section_number")
        record = {"id": paragraph_ref, "version": version, "section": section, "text": text}
        self.db.execute(
            "INSERT INTO paragraphs(id,version,section,text,data) VALUES (?,?,?,?,?)",
            (paragraph_ref, version, section, text, dumps(record)),
        )
        return record

    # ---------------------------------------------------------------- routing

    def route_receipt(self, receipt_id: str) -> dict[str, Any]:
        with self._lock, self.db:
            self._require_receipt(receipt_id)
            routed = []
            for row in self.db.execute("SELECT id FROM submissions WHERE receipt_id=?", (receipt_id,)):
                routed.extend(self._route_submission(row["id"]))
            self._refresh_receipt_state(receipt_id)
            return {"receipt_id": receipt_id, "routed": routed}

    def route_submission(self, submission_id: str) -> list[dict[str, Any]]:
        with self._lock, self.db:
            self._require_submission_row(submission_id)
            return self._route_submission(submission_id)

    def classify_submission(self, submission_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Office labels an intake opinion with the claim/issue used by confirmed mapping."""
        claim = pick(payload, "claim", "issue", "主张")
        if not claim:
            raise OfficeError(422, "claim_required", "必须给出办公室确认的主张/issue 标签")
        actor = pick(payload, "actor", "classified_by", default="征询办公室")
        with self._lock, self.db:
            row = self._require_submission_row(submission_id)
            existing = self.db.execute(
                "SELECT id,status FROM work_items WHERE submission_id=? AND status!='superseded_claim'",
                (submission_id,),
            ).fetchall()
            if existing and not pick(payload, "reroute", "supersede_existing", default=False):
                raise OfficeError(409, "already_routed", "该意见已有经办事项；如主张改判，必须显式 reroute 并保留旧事项")
            sub = loads(row["data"])
            old_claim = row["claim"]
            sub["claim"] = claim
            sub["claim_classification"] = {"from": old_claim, "to": claim, "by": actor, "at": now_iso()}
            self.db.execute("UPDATE submissions SET claim=?,data=? WHERE id=?", (claim, dumps(sub), submission_id))
            if existing:
                for wi_row in existing:
                    wi = loads(self.db.execute("SELECT data FROM work_items WHERE id=?", (wi_row["id"],)).fetchone()["data"])
                    wi["status"] = "superseded_claim"
                    wi["superseded_reason"] = f"主张由 {old_claim} 改判为 {claim}"
                    self.db.execute("UPDATE work_items SET status='superseded_claim',data=? WHERE id=?", (dumps(wi), wi_row["id"]))
            routed = self._route_submission(submission_id)
            self._refresh_receipt_state(row["receipt_id"])
            self._event("submission_classified", "submission", submission_id, {"from": old_claim, "claim": claim, "rerouted": bool(existing)}, actor)
            return {"submission_id": submission_id, "claim": claim, "routed": routed}

    def _route_submission(self, submission_id: str) -> list[dict[str, Any]]:
        sub_row = self._require_submission_row(submission_id)
        sub = loads(sub_row["data"])
        claim = sub_row["claim"]
        if not claim:
            sub["routing_status"] = "claim_required"
            self.db.execute("UPDATE submissions SET data=? WHERE id=?", (dumps(sub), submission_id))
            return []
        mappings = self.db.execute(
            "SELECT * FROM mappings WHERE earlier=? AND issue=? ORDER BY id",
            (sub_row["paragraph_id"], claim),
        ).fetchall()
        if not mappings:
            sub["routing_status"] = "mapping_unconfirmed"
            self.db.execute("UPDATE submissions SET data=? WHERE id=?", (dumps(sub), submission_id))
            return []

        case_id = self._case_for_claim(claim, submission_id)
        results: list[dict[str, Any]] = []
        for mapping_row in mappings:
            existing = self.db.execute(
                "SELECT * FROM work_items WHERE submission_id=? AND mapping_id=?",
                (submission_id, mapping_row["id"]),
            ).fetchone()
            if existing:
                results.append(loads(existing["data"]))
                continue
            mapping = loads(mapping_row["data"])
            target = self._paragraph_snapshot(mapping_row["later"])
            work_id = self._new_id("work")
            work = {
                "id": work_id,
                "submission_id": submission_id,
                "case_id": case_id,
                "mapping_id": mapping_row["id"],
                "desk": mapping_row["desk"],
                "current_paragraph": target,
                "claim": claim,
                "status": "pending",
                "created_at": now_iso(),
                "conclusions": [],
            }
            self.db.execute(
                "INSERT INTO work_items(id,submission_id,case_id,mapping_id,desk,paragraph_id,status,data) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (work_id, submission_id, case_id, mapping_row["id"], mapping_row["desk"],
                 mapping_row["later"], "pending", dumps(work)),
            )
            self._event("work_assigned", "work_item", work_id, {"desk": mapping_row["desk"], "mapping_id": mapping_row["id"]})
            results.append(work)
        sub["routing_status"] = "routed"
        sub["case_id"] = case_id
        self.db.execute("UPDATE submissions SET data=? WHERE id=?", (dumps(sub), submission_id))
        return results

    def _case_for_claim(self, claim: str, submission_id: str) -> str:
        existing = None
        for row in self.db.execute("SELECT * FROM cases ORDER BY id"):
            data = loads(row["data"])
            if data.get("claim") == claim and data.get("status") != "merged":
                existing = row
                break
        if existing is not None:
            case_id = existing["id"]
        else:
            case_id = self._new_id("case")
            data = {"id": case_id, "claim": claim, "status": "researching", "created_at": now_iso(), "research_notes": []}
            self.db.execute("INSERT INTO cases(id,claim,status,data) VALUES (?,?,?,?)", (case_id, claim, "researching", dumps(data)))
        if not self.db.execute(
            "SELECT 1 FROM case_members WHERE case_id=? AND submission_id=?", (case_id, submission_id)
        ).fetchone():
            self.db.execute("INSERT INTO case_members(case_id,submission_id) VALUES (?,?)", (case_id, submission_id))
        return case_id

    def merge_cases(self, payload: dict[str, Any]) -> dict[str, Any]:
        submission_ids = [str(x) for x in as_list(pick(payload, "submission_ids", default=[]))]
        source_case_ids = [str(x) for x in as_list(pick(payload, "case_ids", "merge_case_ids", default=[]))]
        target_case_id = pick(payload, "case_id", "target_case_id") or self._new_id("case")
        claim = pick(payload, "claim", "issue")
        with self._lock, self.db:
            if target_case_id and self.db.execute("SELECT 1 FROM cases WHERE id=?", (target_case_id,)).fetchone():
                target_row = self.db.execute("SELECT * FROM cases WHERE id=?", (target_case_id,)).fetchone()
                target = loads(target_row["data"])
                if claim and target.get("claim") != claim:
                    raise OfficeError(409, "case_claim_mismatch", "目标并案的主张不一致")
            else:
                if not claim and submission_ids:
                    row = self._require_submission_row(submission_ids[0])
                    claim = row["claim"]
                if not claim:
                    raise OfficeError(422, "claim_required", "并案必须确定相同主张 claim")
                target = {"id": target_case_id, "claim": claim, "status": "researching", "created_at": now_iso(), "research_notes": []}
                self.db.execute("INSERT INTO cases(id,claim,status,data) VALUES (?,?,?,?)", (target_case_id, claim, "researching", dumps(target)))
            all_ids = set(submission_ids)
            for cid in source_case_ids:
                for member in self.db.execute("SELECT submission_id FROM case_members WHERE case_id=?", (cid,)):
                    all_ids.add(member["submission_id"])
            for sid in all_ids:
                row = self._require_submission_row(sid)
                if row["claim"] != claim and not pick(payload, "confirm_same_claim_override", default=False):
                    raise OfficeError(422, "different_claim", f"{sid} 的主张与并案主张不同；办公室确认同一主张后可显式覆盖")
                self.db.execute("INSERT OR IGNORE INTO case_members(case_id,submission_id) VALUES (?,?)", (target_case_id, sid))
                for wi in self.db.execute("SELECT * FROM work_items WHERE submission_id=?", (sid,)):
                    self.db.execute("UPDATE work_items SET case_id=? WHERE id=?", (target_case_id, wi["id"]))
                    data = loads(wi["data"])
                    data["case_id"] = target_case_id
                    self.db.execute("UPDATE work_items SET data=? WHERE id=?", (dumps(data), wi["id"]))
            for cid in source_case_ids:
                if cid == target_case_id:
                    continue
                row = self.db.execute("SELECT * FROM cases WHERE id=?", (cid,)).fetchone()
                if row:
                    data = loads(row["data"])
                    data["status"] = "merged"
                    data["merged_into"] = target_case_id
                    self.db.execute("UPDATE cases SET status='merged',data=? WHERE id=?", (dumps(data), cid))
            self._event("cases_merged", "case", target_case_id, {"submission_ids": sorted(all_ids), "source_cases": source_case_ids})
            return self.get_case(target_case_id, actor="office")

    def add_case_research_note(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        note = pick(payload, "note", "research_note", "content")
        author = pick(payload, "author", "actor", "desk")
        if not note:
            raise OfficeError(422, "note_required", "必须提供并案研究记录")
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
            if not row:
                raise OfficeError(404, "case_not_found", f"找不到并案 {case_id}")
            data = loads(row["data"])
            data.setdefault("research_notes", []).append({"at": now_iso(), "author": author, "note": note})
            self.db.execute("UPDATE cases SET data=? WHERE id=?", (dumps(data), case_id))
            self._event("case_research_noted", "case", case_id, {"note": note}, author)
            return self.get_case(case_id, actor="office")

    def get_case(self, case_id: str, actor: str = "office") -> dict[str, Any]:
        with self._lock:
            row = self.db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
            if not row:
                raise OfficeError(404, "case_not_found", f"找不到并案 {case_id}")
            data = loads(row["data"])
            members = []
            for member in self.db.execute("SELECT submission_id FROM case_members WHERE case_id=? ORDER BY submission_id", (case_id,)):
                sub_row = self._require_submission_row(member["submission_id"])
                sub = loads(sub_row["data"])
                work = [self._work_item_view(r, actor=actor) for r in self.db.execute("SELECT * FROM work_items WHERE submission_id=? ORDER BY id", (sub_row["id"],))]
                members.append({
                    "submission_id": sub_row["id"],
                    "sender": sub["sender"],
                    "represented": sub.get("represented", []),
                    "claim": sub.get("claim"),
                    "text": sub.get("text"),
                    "filing": sub.get("filing"),
                    "representation": self._representation_for_submission(sub_row, sub),
                    "work_items": work,
                })
            data["members"] = members
            data["author_claim_ledger"] = [
                {"submission_id": m["submission_id"], "sender": m["sender"], "represented": m["represented"], "supported_claim": m["claim"]}
                for m in members
            ]
            return data

    def list_cases(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self.get_case(row["id"]) for row in self.db.execute("SELECT id FROM cases WHERE status != 'merged' ORDER BY id")]

    # ---------------------------------------------------------- representation

    def claim_representation(self, payload: dict[str, Any]) -> dict[str, Any]:
        group = pick(payload, "group", "group_id", "consortium", "sender")
        school = pick(payload, "school", "unit", "school_id")
        if not group or not school:
            raise OfficeError(422, "group_school_required", "认领必须提供 group 和 school")
        decision_value = pick(payload, "decision", "action")
        decision = normalize_decision(decision_value) if decision_value is not None else None
        named_value = pick(payload, "named", "allow_naming", "public_name_consent", default=None)
        named = None if named_value is None else bool(named_value)
        if decision is None and named is None:
            raise OfficeError(422, "decision_or_named_required", "至少要更新认领决定或署名意愿之一")

        claims = [str(x) for x in as_list(pick(payload, "scope", "claims", "claim", default=[])) if x]
        submission_id = pick(payload, "submission_id")
        receipt_id = pick(payload, "receipt_id")
        with self._lock, self.db:
            if submission_id:
                row = self._require_submission_row(submission_id)
                claims.append(row["claim"])
                group = group or row["sender"]
            if receipt_id:
                self._require_receipt(receipt_id)
                for row in self.db.execute("SELECT claim,sender FROM submissions WHERE receipt_id=?", (receipt_id,)):
                    if not group or row["sender"] == group:
                        if row["claim"]:
                            claims.append(row["claim"])
            claims = list(dict.fromkeys(c for c in claims if c))
            if not claims:
                raise OfficeError(422, "scope_required", "认领必须提供 scope/claim，或指定 submission_id/receipt_id")
            event_id = pick(payload, "id", "response_id") or self._new_id("rep")
            actor = pick(payload, "actor", "acted_by", default=school)
            for claim in claims:
                previous = self._effective_rep(group, school, claim)
                final_decision = decision or (previous or {}).get("decision")
                if final_decision is None:
                    raise OfficeError(422, "decision_required", f"{school} 对 {claim} 的首次记录必须包含 decision")
                final_named = named if named is not None else bool((previous or {}).get("named"))
                record = {
                    "id": event_id,
                    "group": group,
                    "school": school,
                    "scope": [claim],
                    "decision": final_decision,
                    "named": final_named,
                    "changed_fields": {"decision": decision is not None, "named": named is not None},
                    "at": now_iso(),
                    "actor": actor,
                    "reason": pick(payload, "reason", "note"),
                }
                self.db.execute(
                    "INSERT INTO rep_events(id,source_id,group_id,school,claim,decision,named,data) VALUES (?,?,?,?,?,?,?,?)",
                    (self._new_id("rep-event"), event_id, group, school, claim, final_decision, int(final_named), dumps(record)),
                )
                self._event("representation_updated", "representation", f"{group}:{school}:{claim}", record, actor)
            return {"group": group, "school": school, "claims": claims, "states": [self._effective_rep(group, school, c) for c in claims]}

    def list_representation(self, group: str | None = None, claim: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT group_id,school,claim FROM rep_events WHERE 1=1"
            params: list[Any] = []
            if group:
                sql += " AND group_id=?"
                params.append(group)
            if claim:
                sql += " AND claim=?"
                params.append(claim)
            keys = self.db.execute(sql + " GROUP BY group_id,school,claim ORDER BY group_id,school,claim", params).fetchall()
            return [self._effective_rep(r["group_id"], r["school"], r["claim"]) for r in keys]

    def representation_inbox(self, school: str) -> list[dict[str, Any]]:
        if not school:
            raise OfficeError(422, "school_required", "必须提供 school")
        with self._lock:
            items = []
            for row in self.db.execute("SELECT * FROM submissions WHERE role='representative' ORDER BY id"):
                sub = loads(row["data"])
                if school not in sub.get("represented", []):
                    continue
                state = self._effective_rep(row["sender"], school, row["claim"]) or {
                    "decision": "unclaimed", "active_claim": False, "can_name": False,
                }
                items.append({
                    "receipt_id": row["receipt_id"],
                    "submission_id": row["id"],
                    "group": row["sender"],
                    "school": school,
                    "claim": row["claim"],
                    "text": sub.get("text"),
                    "original_target_paragraph": sub.get("target_paragraph"),
                    "current_state": state,
                    "available_actions": ["confirm", "decline", "withdraw"],
                })
            return items

    def _effective_rep(self, group: str, school: str, claim: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM rep_events WHERE group_id=? AND school=? AND claim=? ORDER BY seq DESC LIMIT 1",
            (group, school, claim),
        ).fetchone()
        if not row:
            return None
        data = loads(row["data"])
        return {
            "group": group,
            "school": school,
            "claim": claim,
            "decision": row["decision"],
            "named": bool(row["named"]),
            "active_claim": row["decision"] == "confirm",
            "can_name": row["decision"] == "confirm" and bool(row["named"]),
            "source_id": row["source_id"],
            "updated_at": data.get("at") or data.get("seed"),
            "reason": data.get("reason"),
        }

    def _representation_for_submission(self, sub_row: sqlite3.Row, sub: dict[str, Any]) -> dict[str, Any]:
        claim = sub_row["claim"]
        if sub_row["role"] == "school":
            naming = self._active_consent("naming", "school", sub_row["sender"], claim)
            return {
                "kind": "school",
                "direct_kind": "direct_submission",
                "active": True,
                "authorization": "school_direct_submission",
                "can_name": bool(naming),
                "naming_consent": bool(naming),
                "independence_notice": "代表授权撤回时，本校直接提交的意见仍然有效、不受影响。",
            }
        schools = sub.get("represented", [])
        states = []
        for school in schools:
            state = self._effective_rep(sub_row["sender"], school, claim) or {
                "school": school,
                "decision": "unclaimed",
                "named": False,
                "active_claim": False,
                "can_name": False,
            }
            states.append(state)
        active = [s["school"] for s in states if s.get("active_claim")]
        named = [s["school"] for s in states if s.get("can_name")]
        declined = [s["school"] for s in states if s.get("decision") == "decline"]
        withdrawn = [s["school"] for s in states if s.get("decision") == "withdraw"]
        unclaimed = [s["school"] for s in states if s.get("decision") in (None, "unclaimed")]
        return {
            "kind": "representative",
            "group": sub_row["sender"],
            "schools": states,
            "active_schools": active,
            "named_schools": named,
            "declined_schools": declined,
            "withdrawn_schools": withdrawn,
            "unclaimed_schools": unclaimed,
            "all_represented_active": len(active) == len(schools) and bool(schools),
            "may_call_all_school_opinion": len(active) == len(schools) and bool(schools),
            "public_wording": "全体被代表院校意见" if len(active) == len(schools) and schools else "教研共同体部分成员院校意见",
        }

    # -------------------------------------------------------------- consents

    def set_quote_consent(self, payload: dict[str, Any]) -> dict[str, Any]:
        subject_type = pick(payload, "subject_type", "type", default="evidence")
        subject_id = pick(payload, "subject_id", "id", "evidence_id", "submission_id", "quote_id")
        if subject_id and subject_type == "evidence" and str(subject_id).startswith("file-"):
            subject_type = "submission_quote"
        if subject_type == "submission":
            subject_type = "submission_quote"
        active_value = pick(payload, "active", "allowed", "granted", default=None)
        action = pick(payload, "action")
        if action in ("withdraw", "revoke", "撤回"):
            active = False
        elif action in ("grant", "allow", "confirm", "同意"):
            active = True
        elif active_value is None:
            raise OfficeError(422, "consent_state_required", "必须提供 active 或 action")
        else:
            active = bool(active_value)
        if not subject_id:
            raise OfficeError(422, "subject_required", "必须提供 subject_id")
        with self._lock, self.db:
            if subject_type == "evidence" and not self.db.execute("SELECT 1 FROM evidence WHERE id=?", (subject_id,)).fetchone():
                raise OfficeError(404, "evidence_not_found", f"找不到材料 {subject_id}")
            if subject_type in ("submission_quote", "submission"):
                subject_type = "submission_quote"
                self._require_submission_row(subject_id)
            consent = self._add_consent("quote", subject_type, subject_id, active, pick(payload, "reason", "note"), pick(payload, "actor", "owner"), pick(payload, "claim"))
            affected = []
            if not active:
                affected = self._flag_replies_using_subject(
                    subject_type,
                    subject_id,
                    pick(payload, "reason", "引用同意撤回"),
                    interim_note=pick(payload, "replacement_note", "interim_replacement_note", "interim_note"),
                )
            return {"consent": consent, "affected_notices": affected}

    def withdraw_quote_consent(self, subject_id: str, reason: str = "引用同意撤回", **extra: Any) -> dict[str, Any]:
        return self.set_quote_consent({"subject_id": subject_id, "active": False, "reason": reason, **extra})

    def set_naming_consent(self, payload: dict[str, Any]) -> dict[str, Any]:
        school = pick(payload, "school", "subject_id", "owner")
        claim = pick(payload, "claim", "scope_claim")
        group = pick(payload, "group", "group_id")
        active = bool(pick(payload, "active", "allowed", default=False))
        if not school:
            raise OfficeError(422, "school_required", "必须提供 school")
        with self._lock, self.db:
            if group and claim:
                result = self.claim_representation({
                    "group": group, "school": school, "claim": claim, "named": active,
                    "actor": pick(payload, "actor", default=school), "reason": pick(payload, "reason"),
                })
                affected = self._flag_replies_with_school(school, claim, pick(payload, "reason", "署名同意撤回")) if not active else []
                result["affected_notices"] = affected
                return result
            consent = self._add_consent("naming", "school", school, active, pick(payload, "reason"), pick(payload, "actor", default=school), claim)
            affected = self._flag_replies_with_school(school, claim, pick(payload, "reason", "署名同意撤回")) if not active else []
            return {"consent": consent, "affected_notices": affected}

    def _add_consent(self, kind: str, subject_type: str, subject_id: str, active: bool, reason: str | None, actor: str | None, claim: str | None = None) -> dict[str, Any]:
        consent_id = self._new_id("consent")
        record = {
            "id": consent_id, "kind": kind, "subject_type": subject_type, "subject_id": subject_id,
            "claim": claim, "active": active, "reason": reason, "actor": actor, "at": now_iso(),
        }
        self.db.execute(
            "INSERT INTO consent_events(id,kind,subject_type,subject_id,claim,active,reason,actor,data) VALUES (?,?,?,?,?,?,?,?,?)",
            (consent_id, kind, subject_type, subject_id, claim, int(active), reason, actor, dumps(record)),
        )
        self._event("consent_changed", "consent", consent_id, record, actor)
        return record

    def _active_consent(self, kind: str, subject_type: str, subject_id: str, claim: str | None = None) -> bool:
        if claim is None:
            # Quote consent is normally subject-level.  If historical seed rows
            # carry a claim, the newest event for the subject still determines it.
            row = self.db.execute(
                "SELECT active FROM consent_events WHERE kind=? AND subject_type=? AND subject_id=? "
                "ORDER BY seq DESC LIMIT 1",
                (kind, subject_type, subject_id),
            ).fetchone()
        else:
            row = self.db.execute(
                "SELECT active FROM consent_events WHERE kind=? AND subject_type=? AND subject_id=? AND claim=? "
                "ORDER BY seq DESC LIMIT 1",
                (kind, subject_type, subject_id, claim),
            ).fetchone()
            if row is None:
                row = self.db.execute(
                    "SELECT active FROM consent_events WHERE kind=? AND subject_type=? AND subject_id=? AND claim IS NULL "
                    "ORDER BY seq DESC LIMIT 1",
                    (kind, subject_type, subject_id),
                ).fetchone()
        return bool(row and row["active"])

    # ------------------------------------------------------------ work items

    def list_work_items(self, desk: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM work_items WHERE 1=1"
            params: list[Any] = []
            if desk:
                sql += " AND desk=?"
                params.append(desk)
            if status:
                sql += " AND status=?"
                params.append(status)
            sql += " ORDER BY id"
            return [self._work_item_view(row) for row in self.db.execute(sql, params)]

    def _work_item_view(self, row: sqlite3.Row, actor: str = "office") -> dict[str, Any]:
        data = loads(row["data"])
        data["status"] = row["status"]
        data["desk"] = row["desk"]
        data["case_id"] = row["case_id"]
        if actor != "office":
            # Internal notes are not part of a submitter's processing notice.
            data.pop("internal_note", None)
        return data

    def assign_work_item(self, work_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        desk = pick(payload, "desk", "department", "owner_desk", "经办部门")
        actor = pick(payload, "actor", "assigned_by", default="征询办公室")
        reason = pick(payload, "reason", "note")
        if not desk:
            raise OfficeError(422, "desk_required", "必须提供实际经办部门 desk")
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
            if not row:
                raise OfficeError(404, "work_item_not_found", work_id)
            work = loads(row["data"])
            previous = row["desk"]
            work["desk"] = desk
            work.setdefault("assignment_history", []).append({
                "from": previous, "to": desk, "reason": reason, "by": actor, "at": now_iso(),
            })
            self.db.execute("UPDATE work_items SET desk=?,data=? WHERE id=?", (desk, dumps(work), work_id))
            self._event("work_assigned", "work_item", work_id, {"from": previous, "to": desk}, actor)
            return work

    def complete_work_item(self, work_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        outcome = pick(payload, "outcome", "decision", "result")
        summary = pick(payload, "summary", "conclusion", "text", "处理结论", default="")
        public_reason = pick(payload, "public_reason", "rationale", "public_text", "理由")
        publishable_aliases = ("publishable", "ready_to_publish", "can_publish")
        publishable_specified = any(key in payload for key in publishable_aliases)
        publishable = bool(pick(payload, *publishable_aliases, default=False))
        actor = pick(payload, "actor", "completed_by", "desk", "author")
        if outcome not in OUTCOMES:
            raise OfficeError(422, "invalid_outcome", f"outcome 必须是 {sorted(OUTCOMES)}")
        if not str(summary).strip():
            raise OfficeError(422, "conclusion_required", "必须给出本条款的处理结论")
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM work_items WHERE id=?", (work_id,)).fetchone()
            if not row:
                raise OfficeError(404, "work_item_not_found", f"找不到经办事项 {work_id}")
            work = loads(row["data"])
            previous = self._current_conclusion(work)
            if not publishable_specified and previous:
                publishable = bool(previous.get("publishable"))
            if publishable and not str(public_reason or (previous or {}).get("public_reason") or summary).strip():
                raise OfficeError(422, "public_reason_required", "标记为可发布时，必须给出足以说明采纳与否的公开理由")
            target_pid = pick(payload, "target_paragraph_id", "current_paragraph_id", "later")
            if target_pid and target_pid != row["paragraph_id"]:
                raise OfficeError(
                    422,
                    "wrong_clause_conclusion",
                    "不能用另一条当前条款的结论回复本事项",
                    {"work_item": work_id, "expected_paragraph": row["paragraph_id"], "provided": target_pid},
                )
            target_version = pick(payload, "target_version", "approved_version", "version")
            paragraph = self.db.execute("SELECT * FROM paragraphs WHERE id=?", (row["paragraph_id"],)).fetchone()
            if target_version and paragraph and target_version != paragraph["version"]:
                raise OfficeError(422, "wrong_version", "结论对应的当前版次不正确")
            conclusion = {
                "id": self._new_id("concl"),
                "version": len(work.get("conclusions", [])) + 1,
                "outcome": outcome,
                "outcome_label": OUTCOME_LABELS[outcome],
                "summary": summary,
                "public_reason": public_reason or (previous or {}).get("public_reason") or summary,
                "target_paragraph_id": row["paragraph_id"],
                "target_version": paragraph["version"] if paragraph else target_version,
                "publishable": publishable,
                "completed_by": actor,
                "completed_at": now_iso(),
                "notice": None,
                "approved_version": None,
            }
            work.setdefault("conclusions", []).append(conclusion)
            work["status"] = "completed"
            work["current_conclusion_id"] = conclusion["id"]
            work["completed_at"] = conclusion["completed_at"]
            self.db.execute(
                "UPDATE work_items SET status='completed',data=? WHERE id=?",
                (dumps(work), work_id),
            )
            self._event("work_completed", "work_item", work_id, {"conclusion_id": conclusion["id"], "publishable": publishable}, actor)
            sub_row = self._require_submission_row(row["submission_id"])
            self._refresh_receipt_state(sub_row["receipt_id"])
            return work

    def apply_case_conclusions(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        work_item_ids = [str(x) for x in as_list(pick(payload, "work_item_ids", default=[]))]
        if not work_item_ids:
            raise OfficeError(422, "work_items_required", "并案结论必须明确适用于哪些经办事项，不能按案号覆盖全案")
        results = []
        shared = {k: v for k, v in payload.items() if k not in ("work_item_ids",)}
        with self._lock:
            for wid in work_item_ids:
                row = self.db.execute("SELECT * FROM work_items WHERE id=?", (wid,)).fetchone()
                if not row or row["case_id"] != case_id:
                    raise OfficeError(422, "work_item_not_in_case", f"{wid} 不属于该并案")
                item_payload = dict(shared)
                # Never let a caller override the clause with another mapping's target.
                item_payload.pop("target_paragraph_id", None)
                results.append(self.complete_work_item(wid, item_payload))
            return {"case_id": case_id, "applied": [w["id"] for w in results]}

    # --------------------------------------------------------- receipt state

    def complete_receipt(self, receipt_id: str, actor: str | None = None) -> dict[str, Any]:
        with self._lock, self.db:
            receipt_row = self._require_receipt(receipt_id)
            receipt = loads(receipt_row["data"])
            pending = self._receipt_pending(receipt_id)
            if pending:
                raise OfficeError(
                    409,
                    "receipt_not_ready",
                    "只有相关主张和拆分事项都已有可发布结论，才能完整办结",
                    pending,
                )
            if receipt.get("status") != "completed":
                receipt["status"] = "completed"
                receipt["closed_at"] = now_iso()
                receipt["closed_by"] = actor
                receipt.setdefault("closure_history", []).append({"closed_at": receipt["closed_at"], "actor": actor})
                self.db.execute("UPDATE receipts SET status='completed',data=? WHERE id=?", (dumps(receipt), receipt_id))
                self._event("receipt_completed", "receipt", receipt_id, actor=actor)
            return self.track_receipt(receipt_id, actor="office")

    def complete_submission(self, submission_id: str, actor: str | None = None) -> dict[str, Any]:
        """Mark one opinion/claim record complete after all its legs are publishable."""
        with self._lock, self.db:
            row = self._require_submission_row(submission_id)
            pending = [p for p in self._receipt_pending(row["receipt_id"]) if p["submission_id"] == submission_id]
            if pending:
                raise OfficeError(
                    409,
                    "opinion_not_ready",
                    "该份意见仍有相关主张、拆分事项或可发布结论未完成，不能完整办结",
                    pending,
                )
            sub = loads(row["data"])
            sub["status"] = "completed"
            sub["completed_at"] = now_iso()
            sub["completed_by"] = actor
            self.db.execute("UPDATE submissions SET data=? WHERE id=?", (dumps(sub), submission_id))
            self._event("submission_completed", "submission", submission_id, actor=actor)
            self._refresh_receipt_state(row["receipt_id"])
            return self.track_receipt(row["receipt_id"], actor="office", submitter=None)

    def _receipt_pending(self, receipt_id: str) -> list[dict[str, Any]]:
        pending: list[dict[str, Any]] = []
        for sub_row in self.db.execute("SELECT * FROM submissions WHERE receipt_id=? ORDER BY id", (receipt_id,)):
            wis = self.db.execute("SELECT * FROM work_items WHERE submission_id=? ORDER BY id", (sub_row["id"],)).fetchall()
            active_wis = [w for w in wis if w["status"] not in ("superseded_claim", "cancelled")]
            if not active_wis:
                pending.append({"submission_id": sub_row["id"], "reason": "not_routed", "claim": sub_row["claim"]})
                continue
            for wi_row in active_wis:
                wi = loads(wi_row["data"])
                current = self._current_conclusion(wi)
                if wi_row["status"] != "completed" or not current:
                    pending.append({"submission_id": sub_row["id"], "work_item_id": wi_row["id"], "reason": "work_pending", "desk": wi_row["desk"]})
                elif not current.get("publishable"):
                    pending.append({"submission_id": sub_row["id"], "work_item_id": wi_row["id"], "reason": "conclusion_not_publishable", "desk": wi_row["desk"]})
        return pending

    @staticmethod
    def _current_conclusion(work: dict[str, Any]) -> dict[str, Any] | None:
        conclusions = work.get("conclusions", [])
        if not conclusions:
            return None
        current_id = work.get("current_conclusion_id")
        if current_id:
            for conclusion in reversed(conclusions):
                if conclusion.get("id") == current_id:
                    return conclusion
        return conclusions[-1]

    def _refresh_receipt_state(self, receipt_id: str) -> None:
        row = self.db.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
        if not row:
            return
        receipt = loads(row["data"])
        pending = self._receipt_pending(receipt_id)
        total = len(self.db.execute("SELECT wi.id FROM work_items wi JOIN submissions s ON wi.submission_id=s.id WHERE s.receipt_id=?", (receipt_id,)).fetchall())
        done = total - len([p for p in pending if p.get("reason") != "not_routed"])
        receipt["pending"] = pending
        receipt["work_total"] = total
        receipt["work_pending_count"] = len([p for p in pending if p.get("reason") == "work_pending"])
        receipt["completion_blockers"] = pending
        prior_status = receipt.get("status")
        if pending:
            if prior_status == "completed":
                receipt["status"] = "reopened_for_new_scope"
                receipt["last_completed_at"] = receipt.get("closed_at")
                receipt["closed_at"] = None
            elif total and done:
                receipt["status"] = "partially_completed"
            else:
                receipt["status"] = "in_progress" if total else "received"
        else:
            receipt["status"] = "ready_to_close"
        self.db.execute("UPDATE receipts SET status=?,data=? WHERE id=?", (receipt["status"], dumps(receipt), receipt_id))

    # --------------------------------------------------------- scope reviews

    def review_scope(self, receipt_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        mode_value = pick(payload, "mode", "action_type", "处理方式")
        mode = self._normalize_scope_mode(mode_value)
        unit = pick(payload, "unit", "school", "sender")
        note = pick(payload, "note", "reason", "comment")
        issue_separate = bool(pick(payload, "issue_separate_receipt", "new_receipt", "separate_receipt", "另外发回执", default=False))
        with self._lock, self.db:
            receipt_row = self._require_receipt(receipt_id)
            original = loads(receipt_row["data"])
            review_id = self._new_id("scope-review")
            preserved_work_rows = self.db.execute(
                "SELECT wi.id, wi.data FROM work_items wi JOIN submissions s ON wi.submission_id=s.id "
                "WHERE s.receipt_id=? ORDER BY wi.id",
                (receipt_id,),
            ).fetchall()
            preserved_work_items = [r["id"] for r in preserved_work_rows]
            preserved_conclusions = []
            for row in preserved_work_rows:
                current = self._current_conclusion(loads(row["data"]))
                if current:
                    preserved_conclusions.append({
                        "work_item_id": row["id"],
                        "conclusion_id": current.get("id"),
                        "summary": current.get("summary"),
                        "notice": current.get("notice"),
                        "approved_version": current.get("approved_version"),
                    })
            preserved_replies = [r["id"] for r in self.db.execute(
                "SELECT DISTINCT rl.notice AS id FROM reply_links rl "
                "JOIN work_items wi ON rl.work_item_id=wi.id "
                "JOIN submissions s ON wi.submission_id=s.id WHERE s.receipt_id=?",
                (receipt_id,),
            )]
            review: dict[str, Any] = {
                "id": review_id,
                "receipt_id": receipt_id,
                "mode": mode,
                "unit": unit,
                "note": note,
                "at": now_iso(),
                "actor": pick(payload, "actor", "reviewed_by", default="征询办公室"),
                "preserved_work_items": preserved_work_items,
                "preserved_conclusions": preserved_conclusions,
                "preserved_replies": preserved_replies,
            }
            created_tracking = None
            if mode == "direct_supplement":
                items = pick(payload, "items", "claims", "supplements", default=[])
                if not items and (pick(payload, "opinion", "text") or pick(payload, "claim")):
                    items = [payload]
                if not items:
                    raise OfficeError(422, "supplement_required", "直接补交必须提供补交主张/意见")
                target_receipt = receipt_id
                if issue_separate:
                    target_receipt = self._new_id("rcpt")
                    new_receipt = {
                        "id": target_receipt, "status": "received", "sender": unit or original.get("sender"),
                        "submitter_role": "school", "represented": [unit] if unit else [],
                        "parent_receipt_id": receipt_id, "created_at": now_iso(), "submission_ids": [],
                        "scope_review_id": review_id,
                    }
                    self.db.execute("INSERT INTO receipts(id,status,data) VALUES (?,?,?)", (target_receipt, "received", dumps(new_receipt)))
                created_ids = self._create_supplement_items(target_receipt, items, unit, review_id)
                review["new_submission_ids"] = created_ids
                review["receipt_issued"] = issue_separate
                review["issued_receipt_id"] = target_receipt if issue_separate else None
                if not issue_separate:
                    review["receipt_id_used"] = receipt_id
                created_tracking = self.track_receipt(target_receipt, actor="office")
            else:
                accepted = as_list(pick(payload, "accepted_claims", "accepted_scope", default=[]))
                excluded = as_list(pick(payload, "excluded_claims", "excluded_scope", default=[]))
                revised_scope = as_list(pick(payload, "scope", "revised_scope", default=[]))
                review.update({"accepted_claims": accepted, "excluded_claims": excluded, "revised_scope": revised_scope,
                               "issue_separate_receipt": issue_separate})
                original.setdefault("scope_revisions", []).append(review_id)
                original["active_scope_review_id"] = review_id
                self.db.execute("UPDATE receipts SET data=? WHERE id=?", (dumps(original), receipt_id))
                if issue_separate:
                    items = pick(payload, "items", "claims", default=[])
                    new_receipt_id = self._new_id("rcpt")
                    new_receipt = {
                        "id": new_receipt_id, "status": "received", "sender": original.get("sender"),
                        "submitter_role": original.get("submitter_role"), "represented": original.get("represented", []),
                        "parent_receipt_id": receipt_id, "created_at": now_iso(), "scope_review_id": review_id,
                        "redivided_scope": revised_scope or accepted,
                    }
                    self.db.execute("INSERT INTO receipts(id,status,data) VALUES (?,?,?)", (new_receipt_id, "received", dumps(new_receipt)))
                    if items:
                        review["new_submission_ids"] = self._create_supplement_items(new_receipt_id, items, unit, review_id)
                    review["receipt_issued"] = True
                    review["issued_receipt_id"] = new_receipt_id
                    created_tracking = self.track_receipt(new_receipt_id, actor="office")
                else:
                    review["receipt_issued"] = False
            self.db.execute("INSERT INTO scope_reviews(id,receipt_id,mode,data) VALUES (?,?,?,?)", (review_id, receipt_id, mode, dumps(review)))
            self._event("scope_reviewed", "receipt", receipt_id, review, review.get("actor"))
            self._refresh_receipt_state(receipt_id)
            return {"scope_review": review, "new_tracking": created_tracking, "original_tracking": self.track_receipt(receipt_id, actor="office")}

    @staticmethod
    def _normalize_scope_mode(value: Any) -> str:
        if value in ("supplement", "direct_supplement", "direct", "补交", "直接补交"):
            return "direct_supplement"
        if value in ("redivide", "redivide_scope", "scope", "重新划分", "重新划分受理范围"):
            return "redivide_scope"
        raise OfficeError(422, "invalid_scope_mode", "mode 必须是 direct_supplement 或 redivide_scope")

    def _create_supplement_items(self, receipt_id: str, items: list[Any], unit: str | None, review_id: str) -> list[str]:
        receipt_row = self._require_receipt(receipt_id)
        receipt = loads(receipt_row["data"])
        ids: list[str] = []
        for raw in items:
            if isinstance(raw, str):
                raw = {"text": raw}
            sender = pick(raw, "sender", "unit", "school", default=unit or receipt.get("sender"))
            if not sender:
                raise OfficeError(422, "unit_required", "补交必须说明单位")
            paragraph_ref = pick(raw, "paragraph", "paragraph_id")
            version = pick(raw, "version", "body_version", default=receipt.get("draft_version"))
            if not paragraph_ref:
                raise OfficeError(422, "paragraph_required", "补交意见必须提供对应段落")
            target = self._resolve_or_create_paragraph(raw, paragraph_ref, version)
            sid = self._new_id("file")
            role = normalize_role(pick(raw, "role", "submitter_role", default="school"))
            represented = as_list(pick(raw, "represented", default=[sender]))
            opinion = pick(raw, "opinion", "text", "content")
            if not opinion:
                raise OfficeError(422, "opinion_required", "补交必须有正文意见")
            record = {
                "id": sid, "sender": sender, "represented": represented, "paragraph": target["id"],
                "claim": pick(raw, "claim", "issue"), "public_quote": bool(raw.get("public_quote", False)),
                "text": opinion, "filing": receipt_id, "submitter_role": role,
                "target_paragraph": target, "received_at": now_iso(), "scope_review_id": review_id,
            }
            self.db.execute(
                "INSERT INTO submissions(id,receipt_id,sender,role,claim,paragraph_id,data) VALUES (?,?,?,?,?,?,?)",
                (sid, receipt_id, sender, role, record["claim"], target["id"], dumps(record)),
            )
            self._route_submission(sid)
            ids.append(sid)
        receipt.setdefault("submission_ids", []).extend(ids)
        self.db.execute("UPDATE receipts SET data=? WHERE id=?", (dumps(receipt), receipt_id))
        return ids

    # ------------------------------------------------------------- queries

    def _require_receipt(self, receipt_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
        if not row:
            raise OfficeError(404, "receipt_not_found", f"找不到收件号 {receipt_id}")
        return row

    def _require_submission_row(self, submission_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM submissions WHERE id=?", (submission_id,)).fetchone()
        if not row:
            raise OfficeError(404, "submission_not_found", f"找不到意见 {submission_id}")
        return row

    def track_receipt(self, receipt_id: str, actor: str = "submitter", submitter: str | None = None) -> dict[str, Any]:
        with self._lock:
            row = self._require_receipt(receipt_id)
            receipt = loads(row["data"])
            pending = self._receipt_pending(receipt_id)
            submissions = []
            for sub_row in self.db.execute("SELECT * FROM submissions WHERE receipt_id=? ORDER BY id", (receipt_id,)):
                sub = loads(sub_row["data"])
                if submitter and not self._submitter_matches(sub_row, sub, submitter):
                    continue
                rep = self._representation_for_submission(sub_row, sub)
                work = []
                for wi_row in self.db.execute("SELECT * FROM work_items WHERE submission_id=? ORDER BY id", (sub_row["id"],)):
                    wi = self._work_item_view(wi_row, actor)
                    current = self._current_conclusion(wi)
                    citation = self._citation_for_conclusion(current, actor)
                    work.append({
                        "id": wi["id"], "case_id": wi.get("case_id"), "desk": wi.get("desk"),
                        "status": wi.get("status"), "mapping_id": wi.get("mapping_id"),
                        "current_paragraph": wi.get("current_paragraph"),
                        "conclusion": current if actor == "office" else self._submitter_conclusion(current),
                        "citation": citation,
                    })
                submissions.append({
                    "id": sub_row["id"],
                    "submission_id": sub_row["id"],
                    "filing": receipt_id,
                    "claim": sub.get("claim"),
                    "text": sub.get("text"),
                    "role": sub_row["role"],
                    "sender": sub_row["sender"],
                    "represented": sub.get("represented", []),
                    "original_target_paragraph": sub.get("target_paragraph"),
                    "public_quote": sub.get("public_quote"),
                    "representation": rep,
                    "routing_status": sub.get("routing_status"),
                    "work_items": work,
                })
            visible_pending = pending
            if submitter:
                allowed = {s["id"] for s in submissions}
                visible_pending = [p for p in pending if p["submission_id"] in allowed]
            citable = []
            for sub in submissions:
                for wi in sub["work_items"]:
                    if wi.get("citation"):
                        citable.append(wi["citation"])
            return {
                "id": receipt_id,
                "filing": receipt_id,
                "receipt_id": receipt_id,
                "status": receipt.get("status"),
                "created_at": receipt.get("created_at"),
                "parent_receipt_id": receipt.get("parent_receipt_id"),
                "original_received_texts": [s["original_target_paragraph"] for s in submissions],
                "submissions": submissions,
                "pending": visible_pending,
                "can_mark_completed": not pending,
                "closed_at": receipt.get("closed_at"),
                "citable_replies": self._unique_citations(citable),
                "view": actor,
            }

    @staticmethod
    def _submitter_matches(row: sqlite3.Row, sub: dict[str, Any], submitter: str) -> bool:
        return row["sender"] == submitter or submitter in sub.get("represented", [])

    def track_submitter(self, submitter: str) -> dict[str, Any]:
        if not submitter:
            raise OfficeError(422, "submitter_required", "必须提供提交者标识")
        receipt_ids: list[str] = []
        with self._lock:
            for row in self.db.execute("SELECT * FROM submissions ORDER BY id"):
                sub = loads(row["data"])
                if self._submitter_matches(row, sub, submitter) and row["receipt_id"] not in receipt_ids:
                    receipt_ids.append(row["receipt_id"])
            receipts = [self.track_receipt(rid, actor="submitter", submitter=submitter) for rid in receipt_ids]
            claims = []
            pending_count = 0
            citable = []
            for receipt in receipts:
                pending_count += len(receipt.get("pending", []))
                citable.extend(receipt.get("citable_replies", []))
                for sub in receipt.get("submissions", []):
                    claims.append({
                        "receipt_id": receipt["receipt_id"],
                        "submission_id": sub["id"],
                        "claim": sub.get("claim"),
                        "status": "pending" if any(w.get("status") != "completed" for w in sub.get("work_items", [])) else "completed",
                        "work_items": [{"id": w["id"], "desk": w.get("desk"), "status": w.get("status")} for w in sub.get("work_items", [])],
                    })
            return {
                "submitter": submitter,
                "receipts": receipts,
                "claims": claims,
                "pending_count": pending_count,
                "citable_replies": self._unique_citations(citable),
            }

    def _submitter_conclusion(self, conclusion: dict[str, Any] | None) -> dict[str, Any] | None:
        if not conclusion:
            return None
        return {
            "id": conclusion.get("id"),
            "version": conclusion.get("version"),
            "outcome": conclusion.get("outcome"),
            "outcome_label": conclusion.get("outcome_label"),
            "summary": conclusion.get("summary"),
            "target_paragraph_id": conclusion.get("target_paragraph_id"),
            "target_version": conclusion.get("target_version"),
            "completed_at": conclusion.get("completed_at"),
            "publishable": conclusion.get("publishable"),
        }

    def _citation_for_conclusion(self, conclusion: dict[str, Any] | None, actor: str) -> dict[str, Any] | None:
        if not conclusion or not conclusion.get("notice"):
            return None
        notice = conclusion["notice"]
        version = conclusion.get("approved_version")
        reply_row = self.db.execute("SELECT * FROM replies WHERE notice=?", (notice,)).fetchone()
        if not reply_row:
            return None
        reply = loads(reply_row["data"])
        public_version = reply_row["public_version"]
        current = self.db.execute("SELECT * FROM reply_versions WHERE notice=? AND version=?", (notice, version)).fetchone()
        blocked = current is None or current["restricted"] or version != public_version
        operation = self.db.execute(
            "SELECT * FROM operations WHERE notice=? ORDER BY seq DESC LIMIT 1", (notice,)
        ).fetchone() if False else None
        op_row = self.db.execute(
            "SELECT * FROM operations WHERE notice=? ORDER BY rowid DESC LIMIT 1", (notice,)
        ).fetchone()
        external_state = op_row["partner_state"] if op_row else None
        return {
            "notice": notice,
            "approved_version": version,
            "citable": not blocked and external_state == "completed",
            "status": "current" if not blocked else "revision_required",
            "external_publication_state": external_state,
            "citation_text": f"征询办公室公开答复 {notice}（{version}）" if not blocked else None,
            "current_public_version": public_version,
            "revision_state": reply.get("revision_state"),
        }

    @staticmethod
    def _unique_citations(citations: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen = set()
        result = []
        for item in citations:
            key = (item.get("notice"), item.get("approved_version"))
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return result

    def get_submission(self, submission_id: str, actor: str = "office") -> dict[str, Any]:
        with self._lock:
            row = self._require_submission_row(submission_id)
            return self.track_receipt(row["receipt_id"], actor=actor)

    # --------------------------------------------------------------- replies

    def create_reply(self, payload: dict[str, Any]) -> dict[str, Any]:
        notice = pick(payload, "notice", "reply_id", "id") or self._new_id("reply")
        version = pick(payload, "approved_version", "version", "revision", default="revision-1")
        text = pick(payload, "public_text", "text", "body", default="")
        citations = [self._normalize_citation(c) for c in as_list(pick(payload, "citations", "quote_refs", default=[]))]
        work_ids = self._resolve_reply_work_ids(payload)
        if not work_ids:
            raise OfficeError(422, "no_work_items", "公开答复必须关联至少一个经办事项或意见")
        with self._lock, self.db:
            if self.db.execute("SELECT 1 FROM replies WHERE notice=?", (notice,)).fetchone():
                raise OfficeError(409, "reply_exists", f"公开答复编号 {notice} 已存在；修改请创建新版本")
            if self.db.execute("SELECT 1 FROM reply_versions WHERE notice=? AND version=?", (notice, version)).fetchone():
                raise OfficeError(409, "version_exists", "该答复版本已存在；同编号修改必须使用新的 approved_version")
            reply = {
                "notice": notice,
                "title": pick(payload, "title", default="征询办公室公开答复"),
                "status": "draft",
                "current_version": version,
                "public_version": None,
                "created_at": now_iso(),
                "links": {"work_item_ids": work_ids},
                "revision_state": None,
            }
            version_data = {
                "notice": notice, "version": version, "public_text": text,
                "rationale": pick(payload, "rationale", "why"),
                "citations": citations, "created_at": now_iso(), "status": "draft",
                "change_summary": pick(payload, "change_summary", "replacement_note"),
            }
            self.db.execute("INSERT INTO replies(notice,status,current_version,public_version,data) VALUES (?,?,?,?,?)",
                            (notice, "draft", version, None, dumps(reply)))
            self.db.execute("INSERT INTO reply_versions(notice,version,status,restricted,public_text,data) VALUES (?,?,?,0,?,?)",
                            (notice, version, "draft", text, dumps(version_data)))
            self._insert_reply_links(notice, version, work_ids)
            self._event("reply_drafted", "reply", notice, {"version": version, "work_item_ids": work_ids})
            if payload.get("approve"):
                self.approve_reply(notice, {
                    "version": version,
                    "approver": pick(payload, "approver", "approved_by", "publisher"),
                    "public_text": text,
                    "rationale": version_data["rationale"],
                    "public_reasons": payload.get("public_reasons"),
                })
            if payload.get("publish"):
                self.publish_reply(notice, {
                    "version": version,
                    "operation_id": pick(payload, "operation_id"),
                    "partner_base_url": pick(payload, "partner_base_url"),
                })
            return self.get_reply_history(notice)

    def _resolve_reply_work_ids(self, payload: dict[str, Any]) -> list[str]:
        ids = [str(x) for x in as_list(pick(payload, "work_item_ids", "work_ids", default=[]))]
        for sid in as_list(pick(payload, "submission_ids", default=[])):
            with self._lock:
                for row in self.db.execute("SELECT id FROM work_items WHERE submission_id=? ORDER BY id", (sid,)):
                    ids.append(row["id"])
        receipt_id = pick(payload, "receipt_id")
        if receipt_id:
            with self._lock:
                for row in self.db.execute(
                    "SELECT wi.id FROM work_items wi JOIN submissions s ON wi.submission_id=s.id WHERE s.receipt_id=? ORDER BY wi.id",
                    (receipt_id,),
                ):
                    ids.append(row["id"])
        case_id = pick(payload, "case_id")
        if case_id:
            with self._lock:
                for row in self.db.execute("SELECT id FROM work_items WHERE case_id=? ORDER BY id", (case_id,)):
                    ids.append(row["id"])
        return list(dict.fromkeys(ids))

    def _insert_reply_links(self, notice: str, version: str, work_ids: list[str]) -> None:
        for wid in work_ids:
            wi = self.db.execute("SELECT submission_id FROM work_items WHERE id=?", (wid,)).fetchone()
            if not wi:
                raise OfficeError(404, "work_item_not_found", wid)
            self.db.execute(
                "INSERT INTO reply_links(notice,version,submission_id,work_item_id) VALUES (?,?,?,?)",
                (notice, version, wi["submission_id"], wid),
            )

    @staticmethod
    def _normalize_citation(citation: Any) -> dict[str, Any]:
        if isinstance(citation, str):
            subject_id = citation
            subject_type = "evidence" if subject_id.startswith("ev-") else "submission_quote" if subject_id.startswith("file-") else "evidence"
            return {"subject_type": subject_type, "subject_id": subject_id, "usage": "quote"}
        if isinstance(citation, dict):
            subject_id = pick(citation, "subject_id", "id", "evidence_id")
            subject_type = pick(citation, "subject_type", "type", default="evidence")
            if subject_type == "submission":
                subject_type = "submission_quote"
            return {"subject_type": subject_type, "subject_id": subject_id, "usage": pick(citation, "usage", default="quote")}
        raise OfficeError(422, "invalid_citation", "citations 项目必须是编号或对象")

    def approve_reply(self, notice: str, payload: dict[str, Any]) -> dict[str, Any]:
        version = pick(payload, "version", "approved_version") or self._current_version(notice)
        approver = pick(payload, "approver", "approved_by", "publisher", "actor")
        if not approver:
            raise OfficeError(422, "approver_required", "公开答复必须由发布人员审批并记录 approver")
        with self._lock, self.db:
            version_row = self._require_version(notice, version)
            data = loads(version_row["data"])
            text = pick(payload, "public_text", "text", default=version_row["public_text"] or "")
            rationale = pick(payload, "rationale", "why", default=data.get("rationale"))
            citations = [self._normalize_citation(c) for c in as_list(pick(payload, "citations", default=data.get("citations", [])))]
            if not text or not str(text).strip():
                raise OfficeError(422, "public_text_required", "公开答复必须包含可向公众说明采纳与否理由的正文")
            links = self.db.execute("SELECT DISTINCT work_item_id FROM reply_links WHERE notice=? AND version=?", (notice, version)).fetchall()
            if not links:
                raise OfficeError(422, "no_linked_work_items", "公开答复没有关联经办事项")
            reasons = payload.get("public_reasons") if isinstance(payload.get("public_reasons"), dict) else {}
            violations: list[dict[str, Any]] = []
            quality_warnings: list[dict[str, Any]] = []
            if len(str(text).strip()) < 12:
                quality_warnings.append({"code": "public_text_may_be_too_brief", "message": "正文较短，审批人应确认公众能理解理由"})
            for link in links:
                wi_row = self.db.execute("SELECT * FROM work_items WHERE id=?", (link["work_item_id"],)).fetchone()
                wi = loads(wi_row["data"])
                conclusion = self._current_conclusion(wi)
                if not conclusion:
                    violations.append({"work_item_id": link["work_item_id"], "code": "missing_conclusion"})
                    continue
                reason = reasons.get(link["work_item_id"]) or conclusion.get("public_reason") or conclusion.get("summary")
                if not reason or not str(reason).strip():
                    violations.append({"work_item_id": link["work_item_id"], "code": "missing_public_reason"})
                elif len(str(reason).strip()) < 8:
                    quality_warnings.append({"work_item_id": link["work_item_id"], "code": "reason_may_be_too_brief"})
                conclusion["public_reason"] = reason
            if violations:
                raise OfficeError(422, "approval_requirements_missing", "每个关联条款都需要结论和可公开理由", violations)

            rendered_text, citations, preflight = self.preflight_publication(
                notice, version, text=text, citations=citations, raise_on_violation=False
            )
            if not preflight["ok"]:
                raise OfficeError(422, "publication_preflight_failed", "公开答复的署名或材料引用同意未通过检查", preflight)

            data.update({
                "public_text": rendered_text,
                "rationale": rationale,
                "citations": citations,
                "status": "approved",
                "approved_at": now_iso(),
                "approver": approver,
                "preflight": preflight,
                "quality_warnings": quality_warnings,
            })
            self.db.execute(
                "UPDATE reply_versions SET status='approved',public_text=?,data=? WHERE notice=? AND version=?",
                (rendered_text, dumps(data), notice, version),
            )
            reply_row = self.db.execute("SELECT * FROM replies WHERE notice=?", (notice,)).fetchone()
            reply = loads(reply_row["data"])
            reply["status"] = "approved"
            reply["current_version"] = version
            reply["public_version"] = version
            reply["approved_at"] = data["approved_at"]
            reply["approver"] = approver
            reply["revision_state"] = None
            self.db.execute("UPDATE replies SET status='approved',current_version=?,public_version=?,data=? WHERE notice=?",
                            (version, version, dumps(reply), notice))
            for link in links:
                wi_row = self.db.execute("SELECT * FROM work_items WHERE id=?", (link["work_item_id"],)).fetchone()
                wi = loads(wi_row["data"])
                conclusion = self._current_conclusion(wi)
                if conclusion:
                    conclusion["publishable"] = True
                    conclusion["notice"] = notice
                    conclusion["approved_version"] = version
                    conclusion["approved_at"] = data["approved_at"]
                    self.db.execute("UPDATE work_items SET data=? WHERE id=?", (dumps(wi), link["work_item_id"]))
            self._event("reply_approved", "reply", notice, {"version": version, "approver": approver}, approver)
            return self.get_reply_history(notice)

    def preflight_publication(
        self,
        notice: str | None = None,
        version: str | None = None,
        *,
        text: str | None = None,
        citations: list[dict[str, Any]] | None = None,
        raise_on_violation: bool = True,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        if text is None and notice and version:
            row = self._require_version(notice, version)
            text = row["public_text"] or ""
            data = loads(row["data"])
            citations = citations or data.get("citations", [])
        text = text or ""
        citations = [self._normalize_citation(c) for c in (citations or [])]
        violations: list[dict[str, Any]] = []
        checked_citations: list[dict[str, Any]] = []

        marker_ids = re.findall(r"\[\[\s*quote\s*:\s*([^\]]+?)\s*\]\]", text)
        for marker_id in marker_ids:
            citation = self._normalize_citation(marker_id.strip())
            if citation not in citations:
                citations.append(citation)

        quoted_texts: list[str] = []
        for citation in citations:
            stype, sid = citation["subject_type"], citation["subject_id"]
            if not sid:
                violations.append({"code": "citation_without_subject", "citation": citation})
                continue
            if stype == "evidence":
                row = self.db.execute("SELECT * FROM evidence WHERE id=?", (sid,)).fetchone()
                if not row:
                    violations.append({"code": "unknown_evidence", "subject_id": sid})
                    continue
                quote_text = row["text"]
            else:
                row = self.db.execute("SELECT * FROM submissions WHERE id=?", (sid,)).fetchone()
                if not row:
                    violations.append({"code": "unknown_submission_quote", "subject_id": sid})
                    continue
                quote_text = loads(row["data"]).get("text", "")
            active = self._active_consent("quote", stype, sid)
            checked_citations.append({**citation, "quote_consent": active})
            if not active:
                violations.append({"code": "quote_consent_withdrawn_or_absent", "subject_type": stype, "subject_id": sid})
            else:
                quoted_texts.append(quote_text)
                text = text.replace(f"[[quote:{sid}]]", f"“{quote_text}”")

        # Body scan: hiding a named field is not enough if restricted material is pasted in.
        for ev in self.db.execute("SELECT * FROM evidence").fetchall():
            if not self._active_consent("quote", "evidence", ev["id"]) and ev["text"] and ev["text"] in text:
                violations.append({"code": "restricted_material_in_body", "subject_type": "evidence", "subject_id": ev["id"]})
        for sub in self.db.execute("SELECT * FROM submissions").fetchall():
            sub_data = loads(sub["data"])
            quote = sub_data.get("text") or ""
            if len(quote) >= 12 and not self._active_consent("quote", "submission_quote", sub["id"], sub["claim"]) and quote in text:
                violations.append({"code": "restricted_submission_text_in_body", "subject_type": "submission_quote", "subject_id": sub["id"]})

        allowed_names = self._allowed_public_schools(notice, version)
        known_schools = self._known_schools()
        for school in known_schools:
            pattern = r"(?<![A-Za-z0-9_-])" + re.escape(school) + r"(?![A-Za-z0-9_-])"
            if re.search(pattern, text) and school not in allowed_names:
                violations.append({"code": "school_name_without_consent", "school": school})

        result = {"ok": not violations, "violations": violations, "checked_citations": checked_citations,
                  "allowed_named_schools": sorted(allowed_names)}
        if raise_on_violation and violations:
            raise OfficeError(422, "publication_preflight_failed", "公开答复的署名或材料引用同意未通过检查", result)
        return text, citations, result

    def _known_schools(self) -> set[str]:
        schools = set()
        for row in self.db.execute("SELECT sender,role,data FROM submissions"):
            if row["role"] == "school" and row["sender"]:
                schools.add(row["sender"])
            schools.update(loads(row["data"]).get("represented", []))
        for row in self.db.execute("SELECT DISTINCT school FROM rep_events"):
            schools.add(row["school"])
        return schools

    def _allowed_public_schools(self, notice: str | None, version: str | None) -> set[str]:
        allowed: set[str] = set()
        if not notice or not version:
            return allowed
        links = self.db.execute("SELECT DISTINCT submission_id FROM reply_links WHERE notice=? AND version=?", (notice, version)).fetchall()
        for link in links:
            row = self._require_submission_row(link["submission_id"])
            sub = loads(row["data"])
            view = self._representation_for_submission(row, sub)
            if row["role"] == "school":
                if view.get("can_name"):
                    allowed.add(row["sender"])
            else:
                allowed.update(view.get("named_schools", []))
        return allowed

    def _flag_replies_using_subject(self, subject_type: str, subject_id: str, reason: str, interim_note: str | None = None) -> list[dict[str, Any]]:
        affected = []
        for reply_row in self.db.execute("SELECT * FROM replies").fetchall():
            notice = reply_row["notice"]
            reply = loads(reply_row["data"])
            version = reply_row["current_version"]
            if not version:
                continue
            vrow = self.db.execute("SELECT * FROM reply_versions WHERE notice=? AND version=?", (notice, version)).fetchone()
            if not vrow:
                continue
            vdata = loads(vrow["data"])
            uses = any(c.get("subject_type") == subject_type and c.get("subject_id") == subject_id for c in vdata.get("citations", []))
            if subject_type == "evidence":
                ev = self.db.execute("SELECT text FROM evidence WHERE id=?", (subject_id,)).fetchone()
                uses = uses or bool(ev and ev["text"] and ev["text"] in (vrow["public_text"] or ""))
            if subject_type == "submission_quote":
                sub = self.db.execute("SELECT data FROM submissions WHERE id=?", (subject_id,)).fetchone()
                quote = loads(sub["data"]).get("text", "") if sub else ""
                uses = uses or (quote and quote in (vrow["public_text"] or ""))
            if uses and vrow["status"] in ("approved", "published"):
                item = self._begin_revision(
                    notice,
                    reason,
                    {"withdrawn_subject": {"type": subject_type, "id": subject_id}},
                    interim_note=interim_note,
                )
                affected.append(item)
        return affected

    def _flag_replies_with_school(self, school: str, claim: str | None, reason: str) -> list[dict[str, Any]]:
        affected = []
        pattern = r"(?<![A-Za-z0-9_-])" + re.escape(school) + r"(?![A-Za-z0-9_-])"
        for row in self.db.execute("SELECT * FROM reply_versions WHERE status IN ('approved','published')"):
            if re.search(pattern, row["public_text"] or ""):
                affected.append(self._begin_revision(row["notice"], reason, {"withdrawn_school": school, "claim": claim}))
        return affected

    def _begin_revision(self, notice: str, reason: str, extra: dict[str, Any], interim_note: str | None = None) -> dict[str, Any]:
        reply_row = self.db.execute("SELECT * FROM replies WHERE notice=?", (notice,)).fetchone()
        reply = loads(reply_row["data"])
        old_version = reply_row["current_version"]
        sent_op = self.db.execute(
            "SELECT * FROM operations WHERE notice=? ORDER BY rowid DESC LIMIT 1", (notice,)
        ).fetchone()
        externally_sent = sent_op is not None
        reply["status"] = "revision_required"
        reply["revision_state"] = "withdrawn_awaiting_replacement"
        reply["withdrawal"] = {"at": now_iso(), "reason": reason, "interim_replacement_note": interim_note, **extra,
                               "external_operation_id": sent_op["operation_id"] if sent_op else None}
        self.db.execute("UPDATE replies SET status='revision_required',public_version=NULL,data=? WHERE notice=?", (dumps(reply), notice))
        self.db.execute("UPDATE reply_versions SET restricted=1,data=? WHERE notice=? AND version=?",
                        (dumps({**loads(self.db.execute("SELECT data FROM reply_versions WHERE notice=? AND version=?", (notice, old_version)).fetchone()["data"]), "restricted_reason": reason}),
                         notice, old_version))
        if sent_op:
            op_data = loads(sent_op["data"])
            op_data["visibility"] = "internal_restricted"
            op_data["restricted_reason"] = reason
            self.db.execute("UPDATE operations SET visibility='internal_restricted',data=? WHERE operation_id=?",
                            (dumps(op_data), sent_op["operation_id"]))
        self._event("reply_revision_required", "reply", notice, {"reason": reason, "externally_sent": externally_sent, **extra})
        return {"notice": notice, "old_version": old_version, "externally_sent": externally_sent,
                "original_operation_id": sent_op["operation_id"] if sent_op else None,
                "next_action": "create and approve a replacement version, then call replace with a new operation_id"}

    def create_replacement(self, notice: str, payload: dict[str, Any]) -> dict[str, Any]:
        old_version = pick(payload, "replaces_version", "old_version") or self._current_version(notice)
        new_version = pick(payload, "approved_version", "version", "new_version")
        if not new_version:
            raise OfficeError(422, "new_version_required", "替代版本必须有新的 approved_version")
        text = pick(payload, "public_text", "text")
        if text is None:
            raise OfficeError(422, "replacement_text_required", "必须提供新的公开正文或替代说明")
        note = pick(payload, "replacement_note", "change_summary", "替代说明", default="已撤回未获同意的引用或署名，并发布替代说明。")
        citations = [self._normalize_citation(c) for c in as_list(pick(payload, "citations", default=[]))]
        with self._lock, self.db:
            reply_row = self._require_reply(notice)
            old = self._require_version(notice, old_version)
            if self.db.execute("SELECT 1 FROM reply_versions WHERE notice=? AND version=?", (notice, new_version)).fetchone():
                raise OfficeError(409, "version_exists", "替代版本号已存在")
            old_links = self.db.execute("SELECT DISTINCT work_item_id FROM reply_links WHERE notice=? AND version=?", (notice, old_version)).fetchall()
            work_ids = [r["work_item_id"] for r in old_links]
            data = {
                "notice": notice, "version": new_version, "public_text": text, "citations": citations,
                "status": "draft", "created_at": now_iso(), "replaces_version": old_version,
                "change_summary": note, "replacement_note": note,
            }
            self.db.execute("INSERT INTO reply_versions(notice,version,status,restricted,public_text,data) VALUES (?,?,?,0,?,?)",
                            (notice, new_version, "replacement_draft", text, dumps(data)))
            self._insert_reply_links(notice, new_version, work_ids)
            reply = loads(reply_row["data"])
            reply["current_version"] = new_version
            reply["revision_state"] = "replacement_draft"
            self.db.execute("UPDATE replies SET current_version=?,data=? WHERE notice=?", (new_version, dumps(reply), notice))
            self._event("replacement_drafted", "reply", notice, {"old_version": old_version, "new_version": new_version})
            if payload.get("approve", True):
                self.approve_reply(notice, {
                    "version": new_version,
                    "approver": pick(payload, "approver", "approved_by", "publisher"),
                    "public_text": text,
                    "rationale": pick(payload, "rationale"),
                    "citations": citations,
                })
            if payload.get("send") or payload.get("publish"):
                self.replace_reply(notice, {
                    "version": new_version,
                    "operation_id": pick(payload, "operation_id"),
                    "replaces_operation_id": pick(payload, "replaces_operation_id"),
                })
            return self.get_reply_history(notice)

    # ------------------------------------------------------------- partner ops

    def publish_reply(self, notice: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        version = pick(payload, "version", "approved_version") or self._current_version(notice)
        operation_id = pick(payload, "operation_id") or self._new_id("op")
        with self._lock:
            with self.db:
                row = self._require_version(notice, version)
                if row["status"] != "approved":
                    raise OfficeError(409, "reply_not_approved", "公开答复必须先经发布人员审批")
                body = {
                    "operation_id": operation_id,
                    "action": "publish",
                    "notice": notice,
                    "approved_version": version,
                    "public_text": row["public_text"],
                }
                self._save_operation(operation_id, notice, "publish", None, body)
        return self._deliver_operation(operation_id, payload.get("partner_base_url"))

    def replace_reply(self, notice: str, payload: dict[str, Any]) -> dict[str, Any]:
        version = pick(payload, "version", "approved_version") or self._current_version(notice)
        operation_id = pick(payload, "operation_id") or self._new_id("op")
        replaces_operation_id = pick(payload, "replaces_operation_id", "replaces")
        with self._lock:
            with self.db:
                row = self._require_version(notice, version)
                if row["status"] != "approved":
                    raise OfficeError(409, "replacement_not_approved", "替代答复必须先经发布人员审批")
                if not replaces_operation_id:
                    old_op = self.db.execute(
                        "SELECT operation_id FROM operations WHERE notice=? AND action='publish' ORDER BY rowid DESC LIMIT 1",
                        (notice,),
                    ).fetchone()
                    if not old_op:
                        raise OfficeError(422, "replaces_operation_required", "公示替换必须提供被替换的原操作号")
                    replaces_operation_id = old_op["operation_id"]
                body = {
                    "operation_id": operation_id,
                    "action": "replace",
                    "notice": notice,
                    "approved_version": version,
                    "public_text": row["public_text"],
                    "replaces_operation_id": replaces_operation_id,
                }
                self._save_operation(operation_id, notice, "replace", replaces_operation_id, body)
                reply_row = self.db.execute("SELECT * FROM replies WHERE notice=?", (notice,)).fetchone()
                reply = loads(reply_row["data"])
                reply["revision_state"] = "replace_submitted"
                self.db.execute("UPDATE replies SET data=? WHERE notice=?", (dumps(reply), notice))
        return self._deliver_operation(operation_id, payload.get("partner_base_url"))

    def _save_operation(self, operation_id: str, notice: str, action: str, replaces: str | None, body: dict[str, Any]) -> dict[str, Any]:
        existing = self.db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
        if existing:
            if loads(existing["request"]) != body:
                raise OfficeError(409, "operation_conflict", "相同操作号关联了不同请求")
            return loads(existing["data"])
        record = {
            "operation_id": operation_id, "notice": notice, "action": action,
            "replaces_operation_id": replaces, "request": body,
            "created_at": now_iso(), "visibility": "office",
        }
        self.db.execute(
            "INSERT INTO operations(operation_id,notice,action,replaces_operation_id,partner_state,visibility,request,data) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (operation_id, notice, action, replaces, "pending", "office", dumps(body), dumps(record)),
        )
        self._event("operation_created", "operation", operation_id, {"notice": notice, "action": action})
        return record

    def _deliver_operation(self, operation_id: str, partner_base_url: str | None = None) -> dict[str, Any]:
        with self._lock:
            row = self._require_operation(operation_id)
            request_body = loads(row["request"])
            gateway = self.partner
            if partner_base_url:
                from .partner_client import PartnerGateway
                gateway = PartnerGateway(partner_base_url)

            if gateway is None:
                op = loads(row["data"])
                op["partner_state"] = "delivery_pending"
                with self.db:
                    self.db.execute(
                        "UPDATE operations SET partner_state='delivery_pending',data=? WHERE operation_id=?",
                        (dumps(op), operation_id),
                    )
                return self.get_operation(operation_id)

            try:
                result = gateway.submit_operation(request_body)
            except PartnerError as exc:
                op = loads(row["data"])
                op["partner_state"] = "delivery_failed"
                op["last_error"] = str(exc)
                with self.db:
                    self.db.execute(
                        "UPDATE operations SET partner_state='delivery_failed',last_error=?,data=? WHERE operation_id=?",
                        (str(exc), dumps(op), operation_id),
                    )
                raise OfficeError(
                    502,
                    "partner_delivery_failed",
                    "公示接口受理失败，可在恢复后用同一操作号和同一正文重试",
                    {"operation_id": operation_id, "error": str(exc)},
                ) from exc

            body = result.get("body", {})
            state = body.get("state", "accepted")
            op = loads(row["data"])
            op["partner_state"] = state
            op["delivery"] = result
            with self.db:
                self.db.execute(
                    "UPDATE operations SET partner_state=?,response=?,last_error=NULL,data=? WHERE operation_id=?",
                    (state, dumps(body), dumps(op), operation_id),
                )
                self._event("operation_delivered", "operation", operation_id, {"state": state, "recovered": result.get("recovered")})
        return self.get_operation(operation_id)

    def poll_operation(self, operation_id: str) -> dict[str, Any]:
        with self._lock, self.db:
            row = self.db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if not row:
                raise OfficeError(404, "operation_not_found", operation_id)
            if self.partner is None:
                return self.get_operation(operation_id)
            try:
                body = self.partner.query_operation(operation_id)
            except PartnerError as exc:
                raise OfficeError(502, "partner_query_failed", str(exc)) from exc
            if body is None:
                raise OfficeError(404, "partner_operation_not_found", "合作方未找到该操作号")
            state = body.get("state", "accepted")
            receipt_id = body.get("receipt_id")
            op = loads(row["data"])
            op["partner_state"] = state
            op["last_query"] = body
            self.db.execute(
                "UPDATE operations SET partner_state=?,external_receipt_id=COALESCE(?,external_receipt_id),response=?,data=? WHERE operation_id=?",
                (state, receipt_id, dumps(body), dumps(op), operation_id),
            )
            if state == "completed":
                self._mark_version_external_completed(row["notice"], loads(row["request"])["approved_version"], receipt_id)
            return self.get_operation(operation_id)

    def retry_operation(self, operation_id: str) -> dict[str, Any]:
        with self._lock:
            self._require_operation(operation_id)
        return self._deliver_operation(operation_id)

    def _require_operation(self, operation_id: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
        if not row:
            raise OfficeError(404, "operation_not_found", operation_id)
        return row

    def _mark_version_external_completed(self, notice: str, version: str, receipt_id: str | None) -> None:
        row = self.db.execute("SELECT * FROM reply_versions WHERE notice=? AND version=?", (notice, version)).fetchone()
        if not row:
            return
        data = loads(row["data"])
        data["external_state"] = "completed"
        data["external_receipt_id"] = receipt_id
        self.db.execute("UPDATE reply_versions SET data=? WHERE notice=? AND version=?", (dumps(data), notice, version))
        reply_row = self.db.execute("SELECT * FROM replies WHERE notice=?", (notice,)).fetchone()
        reply = loads(reply_row["data"])
        if reply_row["public_version"] == version:
            reply["status"] = "published"
            reply["revision_state"] = "completed" if reply.get("revision_state") else None
            reply["external_receipt_id"] = receipt_id
            self.db.execute("UPDATE replies SET status='published',data=? WHERE notice=?", (dumps(reply), notice))
        self._event("publication_completed", "reply", notice, {"version": version, "receipt_id": receipt_id})

    def get_operation(self, operation_id: str, actor: str = "office") -> dict[str, Any]:
        with self._lock:
            row = self._require_operation(operation_id)
            is_audit = actor in ("audit", "admin", "office_audit")
            if actor not in ("office", "audit", "admin", "office_audit"):
                # Submitters/public only need revision progress, not the legal basis.
                return {
                    "operation_id": operation_id,
                    "state": row["partner_state"],
                    "visibility": row["visibility"],
                    "notice": row["notice"],
                }
            data = loads(row["data"])
            data.update({
                "operation_id": row["operation_id"],
                "notice": row["notice"],
                "action": row["action"],
                "replaces_operation_id": row["replaces_operation_id"],
                "partner_state": row["partner_state"],
                "external_receipt_id": row["external_receipt_id"],
                "visibility": row["visibility"],
            })
            if row["visibility"] == "internal_restricted" and not is_audit:
                # The original request/basis remains in SQLite for auditors, but is
                # removed from the ordinary office API surface after restriction.
                for key in ("request", "response", "last_query", "delivery", "last_error"):
                    data.pop(key, None)
                data["restricted"] = True
                data["access_hint"] = "原始操作依据已限制可见，需 audit 角色调取"
            return data

    # ---------------------------------------------------------- reply queries

    def _require_reply(self, notice: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM replies WHERE notice=?", (notice,)).fetchone()
        if not row:
            raise OfficeError(404, "reply_not_found", f"找不到公开答复 {notice}")
        return row

    def _current_version(self, notice: str) -> str:
        return self._require_reply(notice)["current_version"]

    def _require_version(self, notice: str, version: str) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM reply_versions WHERE notice=? AND version=?", (notice, version)).fetchone()
        if not row:
            raise OfficeError(404, "reply_version_not_found", f"找不到答复版本 {notice} {version}")
        return row

    def get_reply_history(self, notice: str, actor: str = "office") -> dict[str, Any]:
        with self._lock:
            row = self._require_reply(notice)
            reply = loads(row["data"])
            versions = []
            for vrow in self.db.execute("SELECT * FROM reply_versions WHERE notice=? ORDER BY seq", (notice,)) if False else self.db.execute("SELECT * FROM reply_versions WHERE notice=? ORDER BY rowid", (notice,)):
                vdata = loads(vrow["data"])
                links = [dict(r) for r in self.db.execute("SELECT submission_id,work_item_id FROM reply_links WHERE notice=? AND version=?", (notice, vrow["version"]))]
                operations = [{"operation_id": r["operation_id"], "action": r["action"], "state": r["partner_state"], "replaces_operation_id": r["replaces_operation_id"], "visibility": r["visibility"]} for r in self.db.execute("SELECT operation_id,action,partner_state,replaces_operation_id,visibility FROM operations WHERE notice=? ORDER BY rowid", (notice,))]
                versions.append({**vdata, "status": vrow["status"], "restricted": bool(vrow["restricted"]), "links": links, "operations": operations})
            reply["versions"] = versions
            reply["office_audit"] = {
                "operations": [self.get_operation(r["operation_id"], actor=actor) for r in self.db.execute("SELECT operation_id FROM operations WHERE notice=? ORDER BY rowid", (notice,))],
                "events": [loads(r["data"]) | {"at": r["at"], "type": r["event_type"], "actor": r["actor"]} for r in self.db.execute("SELECT * FROM events WHERE aggregate_id=? ORDER BY seq", (notice,))],
            }
            return reply

    def public_notice(self, notice: str) -> dict[str, Any]:
        with self._lock:
            row = self._require_reply(notice)
            reply = loads(row["data"])
            public_version = row["public_version"]
            base = {
                "notice": notice,
                "publisher": "征询办公室",
                "status": row["status"],
                "revision_state": reply.get("revision_state"),
                "replacement_note": ((reply.get("withdrawal") or {}).get("interim_replacement_note")
                                     or (reply.get("withdrawal") or {}).get("reason")) if not public_version else None,
            }
            if not public_version:
                base.update({
                    "public_text": None,
                    "approved_version": None,
                    "citable": False,
                    "revision_progress": self._revision_progress(notice),
                    "public_message": "原公开版本因署名或材料引用同意撤回已从公共检索入口撤下；替代说明和公示修订进度见本页。",
                })
                return base
            vrow = self._require_version(notice, public_version)
            if vrow["restricted"]:
                base.update({"public_text": None, "citable": False, "revision_progress": self._revision_progress(notice)})
                return base
            vdata = loads(vrow["data"])
            external_state = vdata.get("external_state")
            for op_row in self.db.execute(
                "SELECT partner_state,request FROM operations WHERE notice=? ORDER BY rowid DESC",
                (notice,),
            ):
                if loads(op_row["request"]).get("approved_version") == public_version:
                    external_state = op_row["partner_state"]
                    break
            attribution = self._public_attribution(notice, public_version)
            citable = external_state == "completed" and row["status"] == "published"
            base.update({
                "approved_version": public_version,
                "title": reply.get("title"),
                "public_text": vrow["public_text"],
                "attribution": attribution,
                "citable": citable,
                "citation_text": f"征询办公室公开答复 {notice}（{public_version}）" if citable else None,
                "external_publication_state": external_state,
                "external_receipt_id": vdata.get("external_receipt_id"),
                "replacement_note": vdata.get("replacement_note") or vdata.get("change_summary"),
                "revision_progress": self._revision_progress(notice),
            })
            return base

    def _revision_progress(self, notice: str) -> dict[str, Any]:
        operations = []
        for row in self.db.execute("SELECT operation_id,action,partner_state,replaces_operation_id,external_receipt_id FROM operations WHERE notice=? ORDER BY rowid", (notice,)):
            # Do not expose internal visibility basis or request payload on public APIs.
            operations.append({
                "operation_id": row["operation_id"],
                "action": row["action"],
                "state": row["partner_state"],
                "replaces_operation_id": row["replaces_operation_id"],
                "receipt_id": row["external_receipt_id"],
            })
        latest = operations[-1] if operations else None
        state = "no_external_operation"
        if latest:
            if latest["action"] == "replace":
                state = "external_replacement_" + (latest["state"] or "pending")
            else:
                state = "external_publication_" + (latest["state"] or "pending")
        return {"state": state, "operations": operations}

    def _public_attribution(self, notice: str, version: str) -> dict[str, Any]:
        allowed = sorted(self._allowed_public_schools(notice, version))
        links = self.db.execute("SELECT DISTINCT submission_id FROM reply_links WHERE notice=? AND version=?", (notice, version)).fetchall()
        has_anonymous_active = False
        has_non_all = False
        for link in links:
            row = self._require_submission_row(link["submission_id"])
            sub = loads(row["data"])
            view = self._representation_for_submission(row, sub)
            if view.get("kind") == "representative":
                if view.get("active_schools") and len(view.get("named_schools", [])) < len(view.get("active_schools", [])):
                    has_anonymous_active = True
                if not view.get("may_call_all_school_opinion"):
                    has_non_all = True
        return {
            "named_schools": allowed,
            "anonymous_authorized_contributors": has_anonymous_active,
            "wording": "可署名单位见名单；另有不署名的有效认领单位。不得称为全体院校一致意见。" if has_non_all or has_anonymous_active else "按已同意署名范围标注。",
            "all_school_opinion_allowed": not has_non_all,
        }

    def public_search(self, query: str = "", limit: int = 50) -> dict[str, Any]:
        q = (query or "").strip()
        results = []
        with self._lock:
            for row in self.db.execute("SELECT notice FROM replies ORDER BY rowid DESC"):
                notice = row["notice"]
                view = self.public_notice(notice)
                haystack = " ".join(str(view.get(k) or "") for k in ("notice", "title", "public_text", "replacement_note", "status", "revision_state"))
                if q and q not in haystack:
                    continue
                # New public entry point never returns restricted old text; view already omits it.
                results.append(view)
                if len(results) >= limit:
                    break
            return {"query": q, "count": len(results), "results": results}

    def list_events(self, aggregate_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if aggregate_id:
                rows = self.db.execute("SELECT * FROM events WHERE aggregate_id=? ORDER BY seq DESC LIMIT ?", (aggregate_id, limit)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM events ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
            return [{"at": r["at"], "actor": r["actor"], "type": r["event_type"], "aggregate_type": r["aggregate_type"], "aggregate_id": r["aggregate_id"], "data": loads(r["data"])} for r in rows]
