# 陪伴设备协议 v3（冻结契约）

冻结日期：2026-10-30。协议主版本 3，由本插件（达妮娅陪伴）实现服务端与 PC 客户端；
本目录是双方实现与测试共用的唯一协议依据，不独立复制另一份。没有 v1/v2 探测、
适配、自动升级或旧核心回退；旧协议仅属于旧系统，新客户端不得静默调用。

## 端点与传输

专用监听器（与 pet_bridge 配置组共用 host/port），全部路由挂在 `/api/pet/v3/` 前缀下：

- `GET /api/pet/v3/capabilities`
- `POST /api/pet/v3/chat`，正文**严格只有** `request_id`、`text` 两个键
- `GET /api/pet/v3/turns/{request_id}`
- `DELETE /api/pet/v3/turns/{request_id}`（撤销本回合；2026-10-30 返工新增）
- `GET /api/pet/v3/state`，只有 state 能力确认为 true 并实装后才开放；未开放时返回 404

鉴权：`Authorization: Bearer <device credential>`，专用 v3 凭据（`denia3.` 前缀），
新配对签发，不读取、不升级、不复用 v1（`pet-devices.json`）与 v2（`pet-chat-devices.json`）
的任何凭据。不接受 query 上的 token；凭据不出现在 URL、日志、错误响应、截图或 Git。
请求带 `Origin` 头（浏览器跨源）一律 403。响应头 `Cache-Control: no-store`，
`Content-Type: application/json; charset=utf-8`，单响应 UTF-8 最多 65536 字节，
请求体最多 16384 字节。

所有响应体含 `protocol_version: 3`。成功为业务对象；错误为
`{"protocol_version":3,"ok":false,"error_code":"..."}`。`error_code` 与 HTTP 状态：
`invalid_request`=400、`not_found`=404、`forbidden`=403、`conflict`=409、
`uncertain`=409、`unavailable`=503、`rate_limited`=429（带 `Retry-After`）、
`method_not_allowed`=405、`unauthorized`=401、`request_too_large`=413。
本网络入口自己的鉴权失败用 401。服务端不回显凭据、内部异常细节或私有文件路径。

## 身份与绑定（服务端构造，客户端不得自报）

请求**不能**自报实例（scope）、角色（character）、主体（subject）或权限；这些全部由
服务端从凭据哈希对应的绑定记录构造 Actor。绑定记录字段：
`device_id`、`name`、`token_hash`、`created_at`、`permissions`、
`scope_id`、`character_id`、`subject_id`。签发与撤销走 Dashboard 管理鉴权
（插件面板路由），设备凭据**不能**访问任何管理 API（角色、记忆、签发、撤销、设置）。
签发时管理员选择实例、角色与已获准主体；服务端校验角色存在且启用、主体在该实例的
获准名单内，配对信息不进入日志与测试固定值。

同一获准实例/角色/主体的私聊，QQ 与设备解析到**同一个逻辑会话**（服务端保证）；
群聊独立。角色禁用、实例不可用或归属不明时，请求以 403/404 拒绝，不回落公共实例。
磁盘只存凭据 SHA-256 哈希；列表不返回哈希或原始凭据；凭据仅签发响应显示一次。
最多 16 个活跃设备；坏设备文件禁止读取与签发，保留原文件。

## capabilities

`GET /api/pet/v3/capabilities` 需要有效凭据（GET）。响应：

```json
{"protocol_version":3,"ok":true,"device_id":"dv3_…","agent_id":"…",
 "character_id":"…","scope_id":"…","capabilities":
 {"chat":true,"turn_query":true,"state":true,"voice":false,"streaming":false,"media":false}}
```

能力按实装返回：`chat`/`turn_query`/`state` 实装为 true；语音、流式、媒体未验收，
恒为 false，不得把文字链路说成语音联通。客户端按 capabilities 决定可用功能，
不探测未声明的能力。

## chat 与 turns

`POST /api/pet/v3/chat`：body 严格 `{"request_id":"...","text":"..."}`；
`request_id` 匹配 `[A-Za-z0-9_-]{8,80}`，`text` 非空、≤4000 字符、UTF-8 ≤16000 字节、
不含除 `\n`/`\t` 外的控制字符。响应体与聊天内核 TurnResult 同形：
`request_id`、`turn_id`、`status`、`character_id`、`conversation_id`、
`validated_reply`、`validation`、`degraded`、`error_code`。

- `completed` → HTTP 200，`validated_reply` 为最终展示文本（与历史同一份；
  不含工具 JSON、分析或内部关系数值）。
- `accepted`/`running` → HTTP 202，`validated_reply` 为空串，客户端应继续查回。
- `failed` → HTTP 409，`ok:false`，`status:"failed"`，`error_code` 说明原因；
  客户端**不得**自动换新 request_id 重发同一文本。
- `uncertain` → HTTP 409，`status:"uncertain"`：结果不明确。客户端必须先以**原
  request_id** 查回 `GET /api/pet/v3/turns/{request_id}`，直到拿到确定状态；
  禁止生成新请求逃避 uncertain，禁止本地重复执行。
- 同一凭据、同一 `request_id` 重复提交同一文本返回既有回合（幂等）；文本不同冲突
  （409 `conflict`）。

`GET /api/pet/v3/turns/{request_id}`：`turn:read` 权限。返回该回合的同一 TurnResult
投影；未知 request_id 返回 404。已撤销凭据立即失效（凭据不再可解析，按 401 处理；
客户端对 401/403 同样清空凭据并停止自动重试），撤销前的持久回合记录
仍在服务端，重新配对后的新凭据不得读取旧 device 的回合账本之外的数据。

`DELETE /api/pet/v3/turns/{request_id}`：`chat:write` 权限，**撤销本回合**。
响应与 GET 同一 TurnResult 投影（`validated_reply` 为空串）。语义：
排队中的回合直接作废（`status:"failed"`、`error_code:"cancelled"`），运行中的回合
标记取消后在下一个闸口收敛；**已完成的回合不可撤销**，DELETE 对它幂等返回既有投影。
未知 request_id 返回 404；凭据无效按 401。撤销是**设备主动放弃**，与管理员撤销
设备凭据是两件事：后者会让在途回合立即终止（见下节）。

## state

`GET /api/pet/v3/state`：仅当 capabilities 的 `state` 为 true。响应为当前绑定
（实例/角色/主体）的陪伴状态快照：今天日程（current/next）、情绪词与有效期、
作息摘要，字段语义沿用 `contracts/pet-state-v1/snapshot.schema.json` 的字段名
（`schema_version` 取 3，`protocol_version: 3`）。能力未开放或未实装时 404。
快照只含展示所需最小字段：不传日记正文、小本本条目、群消息、关系数值或配置。

## 节流与失效

每设备每秒最多 8 次请求（429 + `Retry-After`）；监听器层有按源与全局滚动窗口限流。
401/403 清空本地凭据缓存并停止自动重试（等待重新配对）；429 遵守 `Retry-After`；
网络错误/5xx 使用有限退避。撤销即时生效；总开关或监听器关闭时连接失败按不可用处理，
不自动降级到任何旧协议。

**撤销对在途回合立即生效**（2026-10-30 返工）：管理员撤销设备凭据后，与该绑定
关联的**在途回合**终止——不再派发写工具、不写入新历史、不返回可采纳的 `completed`
（回合收敛为 `failed` + `error_code:"forbidden"`）；**已经发生的外部副作用照实记账，
不自动重放**结果不明的写工具。QQ 回合与其它设备的回合不受影响（撤销只作用于被撤销
的绑定）。

## 凭据存储与测试

凭据台账 `companion-devices.json`（schema 3）落在插件数据根 `companion/devices/`
下；与 v1/v2 台账文件互不相干。测试使用测试内生成的临时凭据，不使用真实凭据，
不在日志或断言消息中打印凭据。
