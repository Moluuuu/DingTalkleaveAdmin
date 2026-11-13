# LA 直连钉钉收口清单

本次对 `D:/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin` 工作树做静态只读盘点；对照 `dingtalk-gateway/CONTRACT.md` v1.2 及实际实现，并核对 `D:/workSpace/foundation-pure` 的通讯录存储/同步代码。除本文外未修改文件，未运行业务、访问数据库或调用真实钉钉。下述频率是代码中的触发规则和默认种子配置，不代表生产实际运行次数。

> 更新：本文主体记录改造前盘点。2026-11-13 用户已决定废止钉钉余额写入、保留钉盘备份与机器人单聊，并取消离职扫描；当前实现与验证见 [直连改造报告](direct-call-cutover-report.md)。下述新增能力建议和旧入口频率不再作为当前实施要求。

## 1. 结论与计数口径

- 网关已经有通讯录、审批详情、假勤登记/取消及写入状态查询。把现有能力概括为“只有假勤写入和状态查询”不符合当前 v1.2 契约。
- LA 常规在线业务还缺 **2 项网关能力**：假期额度设置、机器人单聊。审批和假勤可复用已有接口；通讯录应经网关读取底座镜像。
- 钉盘还缺 **1 组 Drive 控制面能力，含 8 种操作**。备份打包、校验、保留策略和恢复流程属于备份程序；不建议在线网关转发数据库压缩包。是否批准备份/灾备工具继续直连必须单独决策，不能把尚未批准的例外算作“全部收口”。
- 计数：**18 个不同的官方 API 模板，20 个逻辑调用位置**。多出的 2 个位置是 Windows 恢复工具重复实现 token 和额度接口。另有 **2 个签名资源 URL 的文件传输位置**（PUT 上传、GET 下载），不属于这 18 个官方 API 模板。通用 HTTP 包装器不重复计数；未接入运行入口的取消适配器也单列。
- 通讯录已有 `hired_date` 和部门关系字段，但接入前必须处理日期/部门选择的兼容性，并为离职扫描提供完整、可信的同步依据。不能只替换 URL 就启用自动确认离职。

下文 LA 文件均相对本项目根目录；`gateway/...`、`CONTRACT.md` 相对 `dingtalk-gateway`；`foundation/...`、`migrations/...` 相对 `D:/workSpace/foundation-pure`。

## 2. 主业务与灾备工具调用位置

| # | 文件:行 | 直连方法与地址 | 用途、触发与频率 | 收口方向 |
|---|---|---|---|---|
| 1 | `leaveadmin/dingtalk_ops.py:137` | GET `oapi.dingtalk.com/gettoken` | `TokenManager` 按需刷新；内存缓存，提前 300 秒失效，默认有效期 7200 秒，进程间不共享。不是每个业务请求都取 token（`:126`、`:144`）。 | 由网关内部管理，不向 LA 暴露 token 接口。 |
| 2 | `leaveadmin/dingtalk_ops.py:216` | POST `oapi.dingtalk.com/topapi/v2/department/listsub` | `_get_all_depts` 递归遍历每个部门（含根）的子部门；每次通讯录同步/离职扫描执行一轮，递归间隔 0.15 秒（`:227`）。 | `GET /contacts/departments`，LA 本地组装树/根部门范围。 |
| 3 | `leaveadmin/dingtalk_ops.py:355` | POST `oapi.dingtalk.com/topapi/v2/user/list` | `_pull_active_contacts` 对每部门分页，每页 100；同一人员可出现在多个部门，LA 再去重（`:380`）。每次同步或扫描执行。 | `GET /contacts/users` 全量分页，结合部门成员关系过滤。 |
| 4 | `leaveadmin/dingtalk_ops.py:238` | POST `oapi.dingtalk.com/topapi/v2/user/get` | `fetch_user_detail` 取入职日；同步中按缺失入职日、新人和初始化条件调用（`:440`、`:471`），并非所有人每轮必调；新人详情循环另有 0.5 秒间隔（`:481`）。 | 优先复用用户分页中的 `hired_date`；按需 `GET /contacts/users/{userid}` 也是镜像读取，不会强制刷新钉钉。 |
| 5 | 原额度推送路径（已退役） | 原钉钉假勤额度写入接口 | 2026-11-13 用户已废止钉钉侧余额应急通道；LA 当前仅维护本地余额，不再提供定时、手动或灾备写回钉钉功能。 | 无需新增网关额度写入能力；以本次改造报告为准。 |
| 6 | `leaveadmin/dingtalk_ops.py:951` | POST `api.dingtalk.com/v1.0/robot/oToMessages/batchSend` | `send_notify:939` 发送管理员单聊告警；由分配异常、推送失败、备份异常等事件触发，无固定发送周期。备份入口为 `scripts/run_dingpan_backup_cron.py:32`。 | 新增机器人单聊能力。 |
| 7 | `leaveadmin/attendance_registration.py:29` | GET `api.dingtalk.com/v1.0/workflow/processInstances` | `fetch_approval:23`；审批详情页面、人工登记、终态释放各按需读取（`leaveadmin/main.py:712`；本文件 `:132`、`:154`）。 | 复用 `GET /approvals/{processInstanceId}`。 |
| 8 | `leaveadmin/attendance_effects.py:127` | POST `oapi.dingtalk.com/topapi/attendance/approve/finish` | `send_attendance_payload:116`；人工登记经过 `send_public_leave_once:158` 的 SQLite 防重后单次发送，无 HTTP 自动重试。入口 `leaveadmin/main.py:734`、`:744`。 | 复用 `POST /attendance/register`；保留 LA 本地账务/发送记录，与网关命令键对应。 |
| 9 | `leaveadmin/attendance_cancellation.py:48` | POST `oapi.dingtalk.com/topapi/attendance/approve/cancel` | `send_cancellation:41` 是现存但未接运行路由的适配器；文件 `:1` 明确禁止未核实 OA 关系前接入。全仓生产调用链未发现调用它，不能统计成正在运行的取消请求。 | 若后续接入，复用 `POST /attendance/cancel`；本次不启用入口。 |
| 10 | `leaveadmin/windows_restore_leave_balance.py:91` | GET `oapi.dingtalk.com/gettoken` | 独立 Windows 灾备工具的 token 实现，实际恢复才按需取；默认缓存有效期 7200 秒并提前 300 秒失效（`:99`）。 | 正常恢复走网关；离线直连仅可作为另行批准的灾备例外。 |
| 11 | `leaveadmin/windows_restore_leave_balance.py:118` | POST `oapi.dingtalk.com/topapi/attendance/vacation/quota/update` | 默认只生成恢复预览；真实覆盖要求 `execute` 与明确确认（`:213`、`:229`）；逐个 payload 更新（`:232`、`:235`），无日常定时频率。 | 复用新增额度设置接口，恢复批次使用独立命令键。 |

动态 URL 的落点见 `constants.yaml:2`、`:3`、`:4`、`:5`、`:7`，示例配置相同。主业务通用包装器 `leaveadmin/dingtalk_ops.py:175` / `:180` 在指定瞬态错误码下最多尝试 4 次，间隔 1/2/4 秒（`:158`、`:178`、`:187`）；此次数上限适用于经该包装器发出的逻辑请求，不适用于假勤单次发送和所有钉盘调用。

### 调度与调用量依据

- 手动通讯录同步：`leaveadmin/main.py:182` → `sync_contacts`；离职扫描：`:211` → `scan_departed_candidates`；开启自动确认时可能立即扫描（`:221`、`:255`）。`sync_contacts:507` 和 `scan_departed_candidates:515` 都调用 `_pull_active_contacts`。
- 额度推送入口：`leaveadmin/main.py:336`。调度器 `leaveadmin/scheduler.py:112` 调用该本地路由；`:127` 支持通讯录同步，`:129` 支持离职扫描，`:116` 支持备份子进程。
- 默认任务种子 `leaveadmin/database.py:307` 为每日 01:35 离职扫描，`:308` 为每小时第 7 分钟钉盘备份、保留 24 份；只在任务缺失时插入（`:310`）。当前默认种子**没有** `sync_contacts` 和 `push_dingtalk` 的固定 cron，不能按注释推断生产每天何时推送。
- 实际启用项/cron 存在 `scheduled_tasks`，本次未连接数据库核验。`query_balance` / `query_balance_realtime`（`leaveadmin/dingtalk_ops.py:565`、`:571`）读本地 SQLite，不是钉钉余额查询接口。

## 3. 钉盘备份/恢复的全部调用

以下除文件传输外均在 `leaveadmin/dingpan_backup.py`。令牌使用独立的新 API，不能与主业务旧 token URL 合并成同一个接口模板。

| # | 文件:行 | 方法与路径 | 触发/调用量 |
|---|---|---|---|
| 12 | `:187` | POST `/v1.0/oauth2/accessToken` | 每个客户端实例首次需要时获取并缓存；备份 runner 每次新建客户端（`scripts/run_dingpan_backup_cron.py:50`）。 |
| 13 | `:205` | POST `/v1.0/drive/spaces` | `ensure_space` 仅在未配置 space_id 时创建（`:203`）；不是每小时必创建空间。 |
| 14 | `:221` | POST `/v1.0/storage/spaces/{space_id}/files/uploadInfos/query` | 每个非 dry-run 备份包一次，申请上传信息；主链 `:778`。 |
| 15 | `:288` | POST `/v1.0/storage/spaces/{space_id}/files/commit` | 每包上传完成后提交一次（`:783`）。使用自动改名模式，盲目重放可能产生重复文件。 |
| 16 | `:320` | POST `/v2.0/storage/spaces/{space_id}/dentries/{file_id}/permissions` | 每个备份文件按配置授予查看权限；缺 viewer/corp 参数时跳过（`:318`）；主链 `:787`。 |
| 17 | `:344` | POST `/v2.0/storage/dentries/search` | 备份后保留策略及下载定位时分页搜索；每页 maxResults 50（`:342`），跟随 nextToken；主链 `:802`。 |
| 18 | `:388` | DELETE `/v1.0/storage/spaces/{space_id}/dentries/{dentry_id}` | 对超过 keep 的文件逐个删除，送回收站；主链 `:803`、`:807`。 |
| 19 | `:403` | GET `/v2.0/doc/dentries/{uuid}/queryDentryId` | uuid 类型文件标识需解析时逐个调用；数字 ID 直接使用（`:380`）。 |
| 20 | `:416` | POST `/v1.0/storage/spaces/{space_id}/dentries/{file_id}/downloadInfos/query` | 人工/恢复下载时按文件申请下载信息，不是每轮备份必调。 |
| 21（资源传输） | `:277` | PUT 上传信息返回的签名 `resourceUrls[0]` | 每个非 dry-run 备份包上传一次二进制内容；目标是服务端返回的存储地址，不固定为 api.dingtalk.com。 |
| 22（资源传输） | `:439` | GET 下载信息返回的签名 `resourceUrls[0]` | 每次实际文件下载读取二进制内容。 |

备份调用链：`run_backup:747` 打包 → 非 dry-run 才 `ensure_space:777` → 上传信息/上传/commit → 可选权限 → 搜索并清理旧文件。定时入口 `scripts/run_dingpan_backup_cron.py:49`；失败通知最终复用主业务机器人接口。低层 `requests` / urllib 兼容实现（`dingpan_backup.py:46`）和 `_request_json`（Windows 工具 `:75`）仅是包装器，不计成额外 API。

## 4. 网关已有能力的逐项对应

| LA 能力 | 已有接口/权限及证据 | 接入注意 |
|---|---|---|
| 部门、人员、详情 | `GET /contacts/departments`、`GET /contacts/users`、`GET /contacts/users/{userid}`；`CONTRACT.md:45`、`:48`、`:51`；实际路由 `gateway/app.py:86`、`:90`、`:99` 使用 `contacts.read`。 | `gateway/contacts.py:36` 建只读连接读底座表，不回源钉钉。 |
| 审批详情 | `GET /approvals/{processInstanceId}`，`approvals.read`；契约 `:57`；`gateway/app.py:112`。 | 契约 `:58` 的示例是投影结构，但当前实际 `gateway/dingtalk.py:143`、`:164` 返回完整 `success/result` envelope。LA 用到 businessId、bizAction、撤销关联和任务 URL（`attendance_registration.py:87`、`:91`、`:115`），接入应按完整 envelope 编写适配/校验，并由 leader 明确这一实际响应为契约，不能只保留示例字段。无须另造审批查询端点。 |
| 假勤登记/取消 | `POST /attendance/register`、`POST /attendance/cancel`；`CONTRACT.md:65`、`:66`。 | 使用现有 DTO，LA 保留业务验证、扣返和本地防重；取消适配器当前未接入，不能因迁移顺手启用。 |
| 假勤命令状态 | `POST /attendance/status`，`attendance.status`；`CONTRACT.md:104`。 | 只覆盖已定义的登记/取消命令；未来额度/消息命令不自动落入现有查询契约。 |
| token | `gateway/dingtalk.py:122` 及内部 `_token` | LA 不再保存/请求企业应用 token；网关内部按企业/应用取凭据。 |
| 额度、机器人、钉盘 | 无现有路由；契约 `CONTRACT.md:164` 将额度更新、通知、备份列为当前不做。 | 要收口需先由 leader 扩展契约和授权配置，不能称为已有能力。 |

现有网关鉴权见 `CONTRACT.md:29`：客户端 HMAC（method/path/timestamp/nonce/body hash），时间偏差 300 秒、nonce 防重，并校验 capability 与 corp/app 范围。新增能力沿用这一机制，不再使用外部平台 Bearer token，也不把网关 HMAC nonce 当业务幂等键。

## 5. 最小新增接口建议（尚未实现）

### 5.1 常规在线业务：新增 2 项能力

| 能力 | 建议方法/路径 | 鉴权与请求边界 | 幂等/并发要求 |
|---|---|---|---|
| 设置假期额度 | `POST /attendance/quotas/set` | HMAC + 新 capability `attendance.quota.write`，绑定 corp/app；LA 传 `idempotency_key`、`op_userid` 和现有完整 `leave_quotas` 元素（用户、假种、周期、起止时间、单位与数值）。网关仅搬运，LA 保留额度计算和批量选择；以当前 `dingtalk_ops.py:888` 构造为迁移依据，不推测新参数。 | 每个推送批次/员工/假种/周期使用稳定命令键和 payload digest；同键不同内容冲突，同内容复用结果；同额度实体串行，防止旧批次覆盖新批次。超时未知不盲目重发；绝对赋值也不能放任过期请求覆盖。Windows 恢复复用此能力，单独标识恢复批次。 |
| 机器人单聊 | `POST /messages/robot/single` | HMAC + 新 capability `robot.messages.send`，绑定 corp/app、允许的 robotCode 和接收范围；LA 传 recipients、msgKey、msgParam 及业务事件幂等键，网关不替 LA 决定管理员和文案。 | 同一告警事件只发送一次；不同告警事件用不同键。网关保留发送结果/unknown，不能因上游超时自动重复通知；不能按“同文案”永久去重。 |

两种写能力都需要可查询命令结果。可增加对应只读状态路由，或经契约扩展统一 `GET /commands/{command_id}`，同样 HMAC 并校验命令归属；具体路由由 leader 统一定稿。不要直接声称现有 `/attendance/status` 已支持这些新命令。

### 5.2 钉盘与灾备边界

建议备份程序继续负责 SQLite 一致性备份、压缩校验、文件保留策略和恢复确认；这些流程不属于事件底座，也不应迁入在线网关。若用户的“全部收口”指所有钉钉凭据/API 出口，则增加隔离的 Drive adapter/网关模块，覆盖下面 8 个控制面操作。它可以与主在线入口分开运行，但不能让 LA 常规进程继续持有 token。

| 控制面操作 | 最小建议路由 | 权限/幂等 |
|---|---|---|
| 获取/创建备份空间 | `POST /drive/spaces/ensure` | `drive.write`，限定 corp/app/备份域；创建使用稳定命令键，未知先查明，不能反复新建。 |
| 申请上传 | `POST /drive/uploads/prepare` | `drive.write`，限定 space/parent；备份 job + 文件摘要绑定；短期上传凭证过期按明确刷新规则处理。 |
| 提交文件 | `POST /drive/files/commit` | `drive.write`；job + 文件摘要稳定幂等键，避免自动改名造成重复包；unknown 先对账。 |
| 权限授予 | `POST /drive/files/{file_id}/permissions` | 独立 `drive.permissions.write`；对象/接收方范围受限，同一次授予同键。 |
| 搜索备份 | `POST /drive/files/search` | `drive.read`，限定 space/parent；纯读无需业务幂等键。 |
| 清理旧文件 | `DELETE /drive/files/{file_id}` | `drive.write`，限定允许管理的备份目录；清理由备份程序决定，网关只执行；稳定删除命令键及明确结果。 |
| 解析 uuid | `GET /drive/dentries/{uuid}` | `drive.read`，归属校验；纯读无需业务幂等键。 |
| 申请下载 | `POST /drive/files/{file_id}/download-info` | `drive.read`，归属校验；不记录临时签名 URL。 |

以上全部使用网关 HMAC 和 corp/app/目录权限。**二进制 PUT/GET 不建议经在线网关转发**；由受限备份进程使用短期签名 URL 直接传输，或由专用传输 worker 承担。若验收连存储域名出口也禁止 LA 访问，则需后者，不能把签名传输默认为已获准例外。

Windows 恢复工具也应调用额度网关。若要求网关不可用时仍能恢复，需明确批准独立的 break-glass 灾备方案、凭据范围和操作授权；当前默认 dry-run/确认机制保留。本盘点不批准也不执行直连例外。

## 6. 通讯录改接底座镜像

### 6.1 具体接法与字段

LA 经网关 `GET /contacts/departments` 取部门，再分页 `GET /contacts/users?limit=200&cursor=...`，必要时单人详情接口；不让 LA 直接连底座 PostgreSQL，也不把 Python 函数误当 HTTP API。`foundation/contact_query.py:28`、`:57` 是 Python 只读函数；其搜索投影不含入职日，且不是 LA 所需的全量 HTTP 导出入口。

| LA 需要 | 镜像/网关现状 | LA 适配 |
|---|---|---|
| userid/name | `gateway/contacts.py:17` 投影包含 | 直接映射。 |
| job_title | 网关 `title` | 映射为现有 `job_title`，保留 LA 钟点工等业务分类。 |
| hired_date | `migrations/004_contacts.sql:29` 为 date；`gateway/contacts.py:17` 包含 | 解析为日期；不能把缺失值当新人或默认今天。字段存在不等于数据已经齐全。 |
| dept_id/dept_name | 部门接口有名称和 parent/path；用户有 `dept_ids`、`primary_dept_id` | 关联部门表并限定 LA 根部门子树；不能将不同归属规则无声替换。 |
| 在职/删除 | 用户含 `status`、`deleted_at`（`gateway/contacts.py:17`）；列表本身包含离职/墓碑记录 | LA 明确过滤 `status == active` 且 deleted_at 为空；显式离职记录与“本轮没拉到”分别处理。 |
| 完整性/时效 | 现有用户分页响应没有同步状态/固定快照证明 | 普通 upsert 可复用；离职自动确认需下面的补充。 |

`sync_contacts`、`_pull_active_contacts`、`fetch_user_detail` 的数据获取替换为网关客户端；余额、排班分类、编外禁用、新人初始化继续由 LA 处理。新接口不需要返回 token、手机号或整份用户 raw detail。

### 6.2 不能忽略的兼容点与最小补充

1. **入职日期来源及日期边界。** LA `dingtalk_ops.py:246`、`:247`、`:251` 优先 hired_date、缺失时回退 create_time；`:193` 的毫秒转换用本地时区。底座 `contact_store.py:120`、`:124` 用 UTC 日期归一化，且 `create_time` 未作为结构化 hired_date 回退字段。因此中国午夜毫秒值可能在两端相差一天，缺 hired_date 的人也可能失去 LA 旧回退值。应统一到明确的企业业务日期规则，并决定是否保留旧回退语义；不得默认为“字段同名所以等价”。镜像应补 LA 范围内缺失入职日的受控数据补齐/校验，LA 不再回源钉钉。全量同步 `contact_sync.py:52` 读取部门成员列表并 normalize，不会逐人调用 user/get；不能保证新建镜像已具备每个人的完整日期。
2. **主部门并非已核实事实。** 底座 `contact_store.py:209`、`:213` 将 `dept_ids` 首项标为 is_primary；网关 `contacts.py:23` 据此输出 primary_dept_id。LA 旧逻辑 `dingtalk_ops.py:348`、`:380` 是部门遍历中首次遇到该用户的部门，两者不保证一致；这会影响 `SIX_DAY_DEPT_IDS`（`:395`）和编外禁用（`:411`）。接入时要明确采用什么部门选择规则，并补可验证来源；不能把当前 primary_dept_id 宣称为钉钉真实主部门，也不能简单改取最小部门 ID。若要求完全保留旧行为，需要 LA 明确其部门优先顺序，而不是依赖分页/SQL 返回顺序。
3. **全量成功不等于自动离职依据。** 底座全量同步失败不写半份人员，但 `contact_sync.py:100`、`:103` 只把镜像中本次缺失的活跃用户记到 `stats.missing`，不会自动标离职。旧镜像记录仍可能是 active。现有网关 `contacts.py:85`、`:90` 的分页按 userid 前进，无固定快照/同步水位。因此不能把一次分页缺失或陈旧 active 列表直接传给现有 `scan_departed_candidates:525` 的 complete/seen_userids 判定。
4. **最小接口补充。** 普通同步可先全量 upsert，拒绝以缺失直接禁用；若保留自动离职确认，建议增加 HMAC + `contacts.read` 的 `GET /contacts/sync-status`（按授权企业返回最近全量成功/失败、起止时间、范围、人数及已有 missing 诊断），并为此次导出提供能核实完整性的版本/快照或在变动时拒绝完成扫描。`contact_sync_runs` 已有状态/时间/stats（迁移 `004_contacts.sql:85`，写入 `contact_sync.py:81`、`:109`），corp 记录在 stats 内（`:78`）；可以复用，不需 LA 读库。单有“最近成功”标志仍不能证明多页来自同一次完整导出。具体有效期与离职确认政策由 LA/leader 定，未确定时保留人工确认。

这些是通讯录接入的契约/数据兼容工作，不是新造三套钉钉通讯录网关 API。源头同步和事件更新仍由底座负责。

## 7. 验证、范围和待决策项

已完成：静态检索 LA Python 生产代码、配置 URL 落点和实际入口；核对备份/应急工具；核对非 Python JS/TS/shell/HTML 中没有额外官方 API 调用；对照网关契约、路由与实现，核对底座通讯录表和同步逻辑。通用 HTTP 包装器、测试桩以及本地 SQLite/本地 HTTP 路由没有重复计成钉钉 API。

未执行：真实 HTTP、SDK 连接、数据库查询、定时任务运行、单测或集成测试。本次是静态盘点，没有用 foundation 先前 `Ran 68 tests / OK` 冒充 LA 的验证。生产 cron、联系人实际字段完整率、API 调用量和权限可用性均未验证。

需要 leader 定稿的事项：

1. 扩展当前非目标条款，批准额度和机器人 2 项在线能力；明确新命令的状态查询契约。
2. 明确现有审批接口保留完整 envelope 的响应契约，避免后续按投影示例收窄导致 LA 字段丢失。
3. 钉盘选择独立控制面收口还是正式批准直连例外；二进制传输是否允许备份进程访问签名存储地址；灾备网关不可用场景是否另设受控直连方案。
4. 确认 LA 部门选择、入职日期/旧 create_time 回退及自动离职所需完整性规则。这些规则会影响额度与禁用，不能由数据源替换顺带改变。

本报告是改造输入，所有建议路径/capability 尚未实现；没有部署、提交或审批通过的含义。
