# 征询主张分办与公开答复修订

本项目资料用于跨单位交接演练。记录和名称均为合成，时间、角色与对象编号在同一份资料内保持原始对应。

## 资料格式

`data/` 按来源分存 UTF-8 JSON 对象数组，`data/format.json` 描述各来源字段、引用和单号作用域。对象中的空值表示材料未提供相应事实，具体含义见后文。

submissions 的每条记录对应一项主张，同一联合来件可由服务把多项主张归入同一个收件号。public_quote 是该提交者单独表达的引用意愿，representation 的 decision 与 named 分别约束代表认领和对外署名，两者分别有效。mapping 经办公室确认后，issue 匹配旧段对新段的主张范围及实际经办部门，段号仅对当时版次有意义。公示对接按公开答复编号区分不同办理批次，同编号修改发布仍需传一个新的明确操作号。

## 合作方接口
启动本地伙伴服务
```bash
python3 partner/server.py --port 8087
```
受理使用 `POST /public-notices`，查询使用 `GET /public-notices/{operation_id}`。输入 UTF-8 JSON，`operation_id` 是调用方提供的操作号，`action` 及其必填字段见 `partner/exchange.json`。字段空间只供本地演练，不对应任何线上账户。
首次受理回 202，回执可先显示 `accepted`，演练伙伴在后续查询返回 `completed`、`receipt_id` 及原受理单。相同操作号和相同输入可再次受理，内容不符回 409。查询未知操作号回 404。用 `--disconnect-after-accept` 可模拟合作方收到新单后连接中断。伙伴进程重启会清空演练回执。

## 本地使用

使用 Python 3.11.2 标准库。检查样例数据及随附的本地接口契约时，在本项目根目录运行：

```bash
python3 -m unittest discover -s tests -v
```
