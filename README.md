# 征询主张分办与公开答复修订

本项目资料用于跨单位交接演练。记录和名称均为合成，时间、角色与对象编号在同一份资料内保持原始对应。

现在包含一个仅依赖 Python 3.11 标准库的一体化后端：收件快照、新旧条款映射、部门分办、联合意见认领、并案核对、办结校验、公开答复审批、公示伙伴投递，以及引用/署名撤回后的替代修订。

## 运行测试

在项目根目录：

```bash
python3 -m unittest discover -s tests -v
```

测试同时覆盖：

- 原始 JSON 资料、引用和 UTF-8/SQLite 往返；
- 伙伴公示接口的受理、幂等、404/409 和“受理后断连”恢复；
- 收件快照、一条拆两条、部门分办和错条结论拦截；
- 代表意见独立认领、部分撤回、直接来件不受影响；
- 相同主张并案后作者与主张仍可分别核对；
- 拆分事项未全部完成时禁止办结；
- 未同意引用/署名的正文预检；
- 发布、撤回、替代版本、新操作号和公共检索撤旧；
- 补交/重新划分受理范围时保留原结论与原操作依据。

## 启动本地服务

先启动公示伙伴：

```bash
python3 partner/server.py --port 8087
```

再启动征询办公室后端：

```bash
python3 -m office.server --host 127.0.0.1 --port 8090 \
  --db office_state.sqlite3 \
  --partner-url http://127.0.0.1:8087
```

也可以用 `python3 app.py` 或 `python3 server.py`。新数据库会自动导入 `data/` 中的合成资料；演练后删除 `office_state.sqlite3` 即可重置。若只想先记录待投递操作、不连接伙伴，可加 `--no-partner`。

本地接口默认只监听 `127.0.0.1`。当前没有接入正式身份系统；`X-Actor`、`X-Actor-Role: audit` 只用于本地演练和审计视图，上线前必须替换为机构统一认证与授权。

## 资料格式

`data/` 按来源分存 UTF-8 JSON 对象数组，`data/format.json` 描述各来源字段、引用和单号作用域。对象中的空值表示材料未提供相应事实。

submissions 的每条记录对应一项主张，同一联合来件可由服务把多项主张归入同一个收件号。`public_quote` 是该提交者单独表达的引用意愿；representation 的 `decision` 与 `named` 分别约束代表认领和对外署名，两者分别有效。mapping 经办公室确认后，issue 匹配旧段对新段的主张范围及实际经办部门，段号仅对当时版次有意义。公示对接按公开答复编号区分不同办理批次，同编号修改发布仍需传一个新的明确操作号。

## 常用接口

所有请求和响应均为 `application/json; charset=utf-8`。

### 1. 凭原收件号追踪

```bash
curl http://127.0.0.1:8090/track/group-letter-1
curl 'http://127.0.0.1:8090/track?submitter=s1'
curl http://127.0.0.1:8090/submitters/s1/track
```

返回当时针对的段落快照（版次、段号、原文）、每条主张去了哪个当前条款和部门、是否并案、办理结论、仍在办理的事项，以及现在可引用的公开答复编号/版本。

### 2. 新收件

`POST /intake`（`/receipts`、`/submissions` 为同义路径）：

```json
{
  "body_version": "v3",
  "paragraph": "future-1",
  "section": "20",
  "paragraph_text": "收件时的段落原文快照；段落库没有该编号时必传",
  "claim": "无障碍复核",
  "opinion": "建议增加无障碍复核和提醒。",
  "submitter_role": "school",
  "sender": "s9",
  "public_quote": false,
  "named": false
}
```

代表提交使用 `"submitter_role": "representative"`，并传 `represented: ["s1", "s2"]`。同一收件号下有多条主张时可传 `claims: [...]`。收件时若尚未归纳 `claim`，记录会停在 `claim_required`；办公室可调用 `POST /submissions/{id}/classify` 补入主张标签并自动匹配已确认 mapping。

### 3. 办公室确认新旧条款对应

`POST /mappings`：

```json
{
  "earlier": "old-a",
  "later": "new-a1",
  "issue": "字段最少范围",
  "desk": "培训处"
}
```

允许同一个 `earlier` 对多个 `later`，但应用不同 `issue`。匹配按“旧段落 + 主张”定位，不能只凭旧条号把另一条/另一部门的结论回复给本主张。

### 4. 联合意见认领与署名

院校可调用 `POST /representation/claims`：

```json
{
  "group": "group-g",
  "school": "s2",
  "claim": "字段最少范围",
  "decision": "confirm",
  "named": false
}
```

`decision` 支持 `confirm`、`decline`、`withdraw`；也可只传 `named` 单独更新署名意愿。`GET /representation/inbox?school=s2` 可查看本校待认领/已认领的联合主张。

部分单位不认领或撤回后，其他 `confirm` 单位仍继续办理；公开属性会给出：

- `active_schools`：当前有效认领单位；
- `named_schools`：有效认领且同意署名的单位；
- `may_call_all_school_opinion`：是否可称全体院校意见；
- `public_wording`：安全表述，例如“教研共同体部分成员院校意见”。

代表授权撤回不会改变 `role=school` 的直接来件；直接来件仍独立有效。

### 5. 并案、部门结论和办结

- `GET /cases`：查看相同主张的并案、作者、被代表单位和各自主张。
- `POST /cases/merge`：办公室确认表面措辞不同但实质相同的主张后并案。
- `POST /work-items/{work_id}/complete`：部门完成自己的条款事项。

```json
{
  "outcome": "partially_adopted",
  "summary": "给提交者的处理结论和对应版本",
  "public_reason": "向公众说明为何采纳或不采纳的理由",
  "publishable": true,
  "actor": "档案处"
}
```

`outcome` 可为 `adopted`、`partially_adopted`、`not_adopted`、`clarified`。若传 `target_paragraph_id`，必须等于该工作事项实际对应的当前条款，否则返回 `wrong_clause_conclusion`。

拆分后只有一部分完成时，调用：

```bash
curl -X POST http://127.0.0.1:8090/receipts/group-letter-1/complete
```

会得到 `409 receipt_not_ready` 和未办事项。也可用 `POST /submissions/{id}/complete` 单独办结一份意见。所有相关工作事项均有 `publishable: true` 的结论后才允许完整办结。

### 6. 代表稿遗漏后半段

`POST /receipts/{receipt_id}/scope-review`：

```json
{
  "unit": "s4",
  "mode": "direct_supplement",
  "issue_separate_receipt": true,
  "claim": "后半段实训流转",
  "paragraph": "new-a2",
  "version": "v2",
  "text": "代表稿未包括后半段，现直接补交。"
}
```

- `mode: "direct_supplement"`：直接补交，生成新的主张/分办事项；
- `mode: "redivide_scope"`：记录重新划分后的受理范围；
- `issue_separate_receipt: true` 时另发新收件号并通过 `parent_receipt_id` 关联；为 `false` 时并入原收件号但追加新意见；
- 原工作事项、结论、答复和操作号均保留，不会按原并案号全案覆盖重发。

### 7. 公开答复、审批和公示

创建并审批答复：`POST /replies`

```json
{
  "receipt_id": "file-3",
  "approved_version": "revision-1",
  "approver": "发布人员甲",
  "public_text": "必须完整说明采纳或不采纳的公共理由，而不是只写结论。",
  "citations": [{"subject_type": "evidence", "subject_id": "ev-1"}],
  "approve": true
}
```

审批预检不仅检查署名字段，还会：

- 检查每个引用材料当前是否有有效的公开引用同意；
- 扫描正文是否直接粘贴了未同意公开的 evidence 原文；
- 扫描未同意署名的院校编号/名称；
- 要求每个关联条款都有足够的公开理由。

审批通过后发布：

```bash
curl -X POST http://127.0.0.1:8090/replies/{notice}/publish \
  -H 'Content-Type: application/json' \
  -d '{"operation_id":"op-20261126-01"}'

curl -X POST http://127.0.0.1:8090/operations/op-20261126-01/poll
```

后端向伙伴发送的正文符合 `partner/exchange.json`：`operation_id` 由调用方提供，首次为 `action: "publish"`。网络中断但伙伴可能已受理时，会查询原操作并以**完全相同的请求体和操作号**重试。

### 8. 发布前/发布后撤回引用或署名

发布前撤回引用同意：

```bash
curl -X POST http://127.0.0.1:8090/consents/quote \
  -H 'Content-Type: application/json' \
  -d '{"subject_id":"ev-1","active":false,"reason":"院校撤回示例公开同意"}'
```

此后旧版本无法通过审批。若已经送到公示接口，该调用会：

1. 立即把当前公共版本从公共检索入口撤下；
2. 将旧答复版本标记为 `restricted`；
3. 把原操作请求/响应依据标记为 `internal_restricted`，普通 office 视图不返回原始请求体，`X-Actor-Role: audit` 才可调取；
4. 要求创建新的替代版本。

替代并推送公示修订：

```bash
curl -X POST http://127.0.0.1:8090/replies/{notice}/versions \
  -H 'Content-Type: application/json' \
  -d '{
    "new_version":"revision-2",
    "approver":"发布人员甲",
    "public_text":"删除引用后的完整替代说明。",
    "replacement_note":"已撤回院校经验原文，改为不引用具体材料的公共说明。",
    "operation_id":"op-20261126-02",
    "replaces_operation_id":"op-20261126-01",
    "send":true
  }'

curl -X POST http://127.0.0.1:8090/operations/op-20261126-02/poll
```

新操作使用 `action: "replace"`，并带原 `operation_id` 作为 `replaces_operation_id`。公共接口只展示当前替代版本、是否可引用以及外部公示修订进度，不展示受限旧正文。

### 9. 公共检索

```bash
curl 'http://127.0.0.1:8090/public/search?q=分校'
curl http://127.0.0.1:8090/public/replies/{notice}
```

公共结果只来自当前可公开版本；撤回后的旧引用不会再由新的检索入口返回。

## 合作方接口

伙伴服务受理使用 `POST /public-notices`，查询使用 `GET /public-notices/{operation_id}`。输入 UTF-8 JSON，`operation_id` 是调用方提供的操作号，`action` 及必填字段见 `partner/exchange.json`。字段空间只供本地演练，不对应任何线上账户。

首次受理回 202，回执可先显示 `accepted`，演练伙伴在后续查询返回 `completed`、`receipt_id` 及原受理单。相同操作号和相同输入可再次受理，内容不符回 409。查询未知操作号回 404。用 `--disconnect-after-accept` 可模拟合作方收到新单后连接中断。伙伴进程重启会清空演练回执。

## 主要代码

- `office/service.py`：领域规则、SQLite 状态、办结/预检/修订不变量；
- `office/server.py`：标准库 JSON HTTP 接口；
- `office/partner_client.py`：公示伙伴客户端和断连恢复；
- `tests/test_office_backend.py`：上述业务情景的回归测试。
