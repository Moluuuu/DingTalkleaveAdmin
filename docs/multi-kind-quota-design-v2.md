# 多假种额度设计稿 v2

> 状态：设计稿；不含代码、数据库或生产变更。旧稿 `multi-kind-quota-design.md` 保留为历史记录，旧稿中的年假规则、批次审批、工龄/法定天数计算、失效日、结转和跨月规则均不再适用。
>
> 范围依据：本稿只落实本轮明确需求；未明确的业务语义标为“待用户确认”，不从旧实现推断。

## 1. 目标、责任边界与非目标

LA（DingTalkleaveAdmin）在目标架构中是余额账本：保存余额，按调用方给定的假种、期间和金额做原子增减，提供人工运维调整与账务查询。年假和其他假种的可申请规则、日期限制、申请流程及界面可用性由 employee-identity 休假服务负责。

本轮年假规则固定为：每人每自然年一行，`period='YYYY'`；余额单位为天数乘 100；没有年末结转、定时清空或 LA 侧额度计算；任何月份可使用该年度余额。每年 3 月由人工上传两列 Excel（`userid`、`年假额度`），整次导入先全量校验，任何错误均拒绝整批。

公休余额算法及对外结果保持现状。本轮仅为所有公休 SQL 明确加 `kind='public'`，避免查询、扣减、退款、结转、预占、快照或回滚命中年假行。`employees.current_balance` 继续仅作为公休镜像，年假不写入它。

有一项架构边界待确认：当前公休的懒结转、未来月份预占和余额校验仍在 LA（例如 `database.py` 的 `_lazy_carryover`、`deduct_leave_balance` 及 `dingtalk_ops.py` 的公休流程）。这与“LA 不是规则引擎”存在位置上的冲突；为满足“公休算法一行不改”，本稿将其作为兼容保留项，不在本轮擅自迁移或改写。若“LA 只做账本”要求本次就把这些规则移出 LA，需另定迁移边界，不能和公休算法不变同时默认成立。

本轮不设计年假资格、工龄额度、批次审批、失效日期、结转、年度自动发放或任何新的 OA 业务规则。真实生产迁移、发布、真实钉钉调用不属于本设计稿。

## 2. 现状与数据归属

LA 的 `leave_balances` 当前以 `(userid, period)` 为主键，`balance` 是 `REAL`；现有公休余额和流水使用天数乘 100 的数值（例如 `days=100` 表示 1 天），不能将列改为整数或在服务间改单位。`balance_transactions` 当前没有 `kind` 或 `period`。`quota_logs` 与 `balance_snapshots` 当前也没有 `kind`；快照和回滚按 userid/period 操作，新增假种后会跨假种恢复。

employee-identity 当前另有 `annual_leave_balances(user_id,batch_id,quota_units,active,...)`，申请事实携带 `annualBatchId`，可用余额按批次额度减占用量计算。它是旧的年度额度权威，与本轮“每人每年一行、LA 记账、无批次”的需求不兼容，不能直接沿用其批次模型。旧表的数据是否作为初始 Excel 数据源，以及切换时如何处理在途年假单，待用户确认。

LA 的 `employees` 仍有旧的 `dept_id` 单部门字段，但初始化兼容代码已经补有 `dept_ids_json`、`dept_names_json`。部门/岗位筛选应复用完整 `dept_ids_json`，由同步流程确保它来自权威通讯录；不建立“真实主部门”概念。

LA 已有 `/api/adjust`、`/api/adjust-batch`、`/api/dept-adjust`、`/api/annual-dept-reset`、`/api/rollback-adjust`、`GET /api/employees?dept=&job=`、`/api/quota-logs`、`/api/snapshots/{batch_id}` 等运维能力。现有 `push_dingtalk` 与 `departed_scan` 任务类型已在 scheduler 侧列为退役类型，初始化逻辑也停用旧任务；本轮需完成代码、任务配置和管理界面的收口，保留小时钉盘备份。

底座收到 `user_leave_org` 后目前只更新自己的通讯录镜像为 resigned；没有向 LA 的出站通知。Foundation 的 receiver 会先持久化事件再 ACK，通讯录事件落在 `contact_events`，但现有事件处理没有 LA 下游派发器或 outbox。

## 3. 数据结构

### 3.1 LA 余额表

目标表保留 `REAL` 金额列及现有时间、姓名、月型字段，新增 `kind`，主键为 `(userid, period, kind)`：

```sql
CREATE TABLE leave_balances (
    userid TEXT NOT NULL,
    name TEXT,
    balance REAL DEFAULT 0,
    period TEXT NOT NULL,
    month_type TEXT,
    updated_at TEXT,
    created_at TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('public', 'annual')),
    PRIMARY KEY (userid, period, kind)
);
```

现存每一行迁移为 `kind='public'`，period 和余额原值不变。年假写 `period='2026'` 这样的年份，公休继续写 `YYYY-MM`。公休月型字段只对 `public` 有意义；年假不使用月型、结转、未来预占或月初发放任务。

### 3.2 流水、快照和运维日志

- `balance_transactions` 增加 `kind TEXT NOT NULL DEFAULT 'public'` 和可空 `period TEXT`。新写入必须带二者；历史流水统一回填为 public。历史 period 保持 `NULL`，不得从 `created_at` 猜测所属账期。
- `quota_logs` 增加 `kind TEXT NOT NULL DEFAULT 'public'`；所有新运维日志写入显式 kind。
- `balance_snapshots` 增加 `kind TEXT NOT NULL DEFAULT 'public'`；快照详情、回滚和查询均按 `(userid, period, kind)` 唯一定位。已有快照回填为 public。
- 增加 `annual_import_batches(batch_id PRIMARY KEY, period, operator, imported_at, affected_count)`，仅保存用户要求的批次元数据，不保存上传文件或单行撤回记录。导入失败不产生成功批次。
- 离职清理不保留该用户的 `quota_logs`、`balance_snapshots`；否则会与“不留审计”冲突。待确认离职时 `future_leave_reservations` 的处置，见第 9 节。
- `employees.dept_ids_json` 已存在，优先复用；只有核实当前同步没有填全时才补同步逻辑，不重复加一列。

### 3.3 SQLite 主键迁移

主键不能用 `ALTER TABLE` 直接改变。建议先停写并做钉盘/本地数据库备份，使用 SQLite 官方安全重建顺序：新建表、复制数据、删除旧表、重命名新表、重建索引与触发器。以下示意保留现表列；实施前要把实际索引/触发器一并列入迁移脚本。

```sql
-- 在同一 SQLite 连接中执行；foreign_keys 设置需在事务外。
PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

CREATE TABLE new_leave_balances (
    userid TEXT NOT NULL,
    name TEXT,
    balance REAL DEFAULT 0,
    period TEXT NOT NULL,
    month_type TEXT,
    updated_at TEXT,
    created_at TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('public', 'annual')),
    PRIMARY KEY (userid, period, kind)
);

INSERT INTO new_leave_balances
    (userid, name, balance, period, month_type, updated_at, created_at, kind)
SELECT userid, name, balance, period, month_type, updated_at, created_at, 'public'
FROM leave_balances;

DROP TABLE leave_balances;
ALTER TABLE new_leave_balances RENAME TO leave_balances;

ALTER TABLE balance_transactions
    ADD COLUMN kind TEXT NOT NULL DEFAULT 'public';
ALTER TABLE balance_transactions ADD COLUMN period TEXT;
ALTER TABLE quota_logs ADD COLUMN kind TEXT NOT NULL DEFAULT 'public';
ALTER TABLE balance_snapshots ADD COLUMN kind TEXT NOT NULL DEFAULT 'public';

CREATE INDEX IF NOT EXISTS idx_leave_balances_kind_period
    ON leave_balances(kind, period);
CREATE INDEX IF NOT EXISTS idx_bal_tx_kind_user_period
    ON balance_transactions(kind, userid, period);

-- 应用层检查 PRAGMA foreign_key_check 返回零行后再 COMMIT。
PRAGMA foreign_key_check;
COMMIT;
PRAGMA foreign_keys = ON;
```

迁移实现必须在 `COMMIT` 前读取并验证 `foreign_key_check` 结果；有任何异常即 `ROLLBACK`，恢复 `foreign_keys`。此外先核对旧表是否存在 NULL userid/period、重复键、额外索引/触发器，以及其他表的外键引用。若表列与示意不同，以当前 schema 为准补齐，不得照抄导致丢列。

## 4. API 契约

所有 LA 端点继续走现有 `X-Auth` 中间件；销假退款保留现有额外的 `X-Cancellation-Auth` 校验。通用写入和查询显式带 `kind` 与 `period`，避免调用方漏传后把年假写进公休。`kind` 首批支持 `public`、`annual`；未知值返回 422。period 格式由 kind 校验：public 为 `YYYY-MM`，annual 为 `YYYY`。

| 端点 | 变更 | 输入/输出要点 |
|---|---|---|
| `GET /api/leave/balance` | 增加 kind；响应包含 kind、period、余额 | `userid,kind,period` 必填；余额仍是天数×100的数值 |
| `GET /api/leave/check` | 增加 kind 分流 | public 继续现有 OA 半天首尾计入和公休校验算法，只加 SQL kind 过滤；annual 由休假服务做规则判断，LA 只提供账本余额，不复用公休日期规则 |
| `POST /api/leave/deduct` | 请求增加 kind、period | 保留现有幂等 `ref_id`；public 继续既有扣减/预占路径并限定 public；annual 只对指定年度行做原子扣减与流水写入，不进入公休预占/结转 |
| `POST /api/leave/refund`、`/api/leave/refund-cancelled` | 增加 kind、period，证据响应增加 kind | 按原扣款 kind/period 幂等返还；年假在途单完成或取消时不重新检查维护开关 |
| `GET /api/leave/all`、`/transactions`、`/operation-evidence` | 筛选及结果增加 kind/period | 不允许把不同假种的流水或余额合并成一个“总余额”；历史流水 period 为空时如实返回 |
| `POST /api/leave/reset` | 明确固定 `kind='public'`，增加 period 校验 | 该现有月度重置不接受 annual；年假无定时清空 |
| `GET /api/employees?dept=&job=` | 保持现有参数 | 确保 dept 筛选使用完整 `dept_ids_json`；返回的人员选择结果可直接交给年假调账 |
| `POST /api/adjust`、`/api/adjust-batch`、`/api/dept-adjust` | 增加 kind、period | 人员/部门/岗位/筛选结果使用同一账本更新逻辑（筛选名单复用 GET /api/employees 的现有结果）；写 snapshot 和 quota log 时记录 kind |
| `POST /api/annual-dept-reset` | 保留现有端点以兼容既有配置，语义需确认 | 不得将其继续用于年假自动清空；annual 下具体操作含义待确认。年假定时操作应使用单次增减，而非年度 reset |
| `POST /api/rollback-adjust`、`GET /api/quota-logs`、`GET /api/snapshots/{batch_id}` | 过滤/响应增加 kind | 回滚必须从同 batch、同 userid、同 period、同 kind 的快照恢复；缺少 kind 的旧客户端只可按兼容期明确映射为 public |
| 新增 `POST /api/annual/import` | 上传年度 Excel | `period`、文件和操作人；成功返回 `batch_id`、影响人数、期间；失败返回行号与错误码，事务零写入 |
| 新增 `POST /api/internal/contacts/user-left` | Foundation 通知 LA 离职 | `userid`、`event_id`、`event_time`；成功/重复均返回幂等成功。仅使用受保护的 `X-Auth`；凭据配置与轮换纳入部署契约 |

对外金额字段为兼容现有实现继续使用 `days` 命名时，其含义仍为 x100 单位；新导入响应及新增账务文档明确 `amount_units`/`balance_x100`，避免把 1 天误传成 `1`。一次性年假调账通过现有任务配置增加 `annual_adjust_once` 类型，配置目标（单人、部门、岗位或筛选名单）、kind、year、增减方向和金额，执行现有调账 API，成功后自动停用；不得创建每年自动清零的 cron。筛选目标在排程时固定名单还是执行时重新查询，待确认。

导入 Excel 的额度输入单位还未明确。存储单位确定为 x100，但不能假定表格填“天”或填“分”；在确认前导入端点只定义校验与原子事务，不锁定换算行为。

## 5. LA 代码改动清单

| 文件与函数/路由 | 改动 |
|---|---|
| `leaveadmin/database.py:init_db` | 增加可重复执行的 schema 版本迁移；重建 leave_balances 复合主键；补 kind/period 列与索引；增加年假导入批次表；确保员工部门 JSON 字段继续保留 |
| `leaveadmin/database.py:get_leave_balance`、`_carryover_in_transaction`、`_lazy_carryover` | 增加 kind 分派。所有旧公休查询/插入/更新固定 `kind='public'`；annual 只按年度行读取，不调用结转 |
| `leaveadmin/database.py:deduct_leave_balance`、`refund_leave_balance`、`_insert_transaction`、幂等流水查询 | 增加 kind 与 period；公休旧算法保持、SQL 全加 public；annual 通过同一写锁原子更新年行并记录 ref_id 幂等流水 |
| `leaveadmin/database.py:_sync_current_balance` | 只允许 public 当前月写 `employees.current_balance`，annual 永不覆盖公休镜像 |
| `leaveadmin/database.py:create_balance_snapshot`、`get_snapshot_detail`、`rollback_snapshot` | 快照、详情、回滚都按 kind 隔离，缺失余额的语义保持现有 has_record 设计 |
| `leaveadmin/database.py` 运维日志及余额读写函数 | 全面检查所有 `leave_balances`、`balance_transactions`、`quota_logs`、`balance_snapshots` SQL；任何查询、INSERT、UPDATE、DELETE、冲突目标都加 kind |
| `leaveadmin/main.py:api_leave_balance`、`api_leave_check`、`api_leave_deduct`、`api_leave_refund`、`api_refund_cancelled` | 参数校验和 kind 路由；公休的 `_parse_oa_leave_range` 与现有返回保持；年假不调用公休跨月规则 |
| `leaveadmin/main.py:api_adjust`、`api_adjust_batch`、`api_dept_adjust`、`api_annual_dept_reset`、`api_rollback_adjust`、`api_quota_logs`、`api_snapshot_detail` | 复用现有运维能力，增加 kind/period；按 kind 记日志与快照。annual reset 的业务语义在确认前不改写 |
| `leaveadmin/main.py` 年假导入 API | 新增上传、全量校验、行号错误报告和单事务覆盖；成功后只写批次元数据和余额，不提供逐行撤回 |
| `leaveadmin/dingtalk_ops.py:push_balances_to_dingtalk`、`set_balance`、`_pull_active_contacts` | 删除余额推送及仅供该推送使用的 DingTalk `set_balance`；通讯录读取改用已有 Gateway contacts API 或 Foundation 镜像，写入完整 dept_ids_json |
| `leaveadmin/scheduler.py:get_tasks`、`run_task` | 永久移除 `push_dingtalk`、`departed_scan` 执行分支；保留 `dingpan_backup` 每小时任务；增加年假一次性调账时，成功后禁用任务 |
| `leaveadmin/database.py:init_db` 任务默认值、`leaveadmin/main.py` 任务路由、`templates/admin.html` | 禁用并清理旧 push/departed_scan 任务入口；移除已废止的每日离职扫描配置；保留钉盘备份配置。现有启动时停用旧任务的保护需保留 |

`_pull_active_contacts` 应先核实现有调用者及调用频率；通讯录同步替换不应顺带重写假种算法。部门字段使用完整 `dept_ids_json`，旧 `dept_id` 可保留兼容但不能被解释为唯一主部门。

## 6. Employee-identity 休假服务改动

六个账务模块都继续通过现有 LA 地址使用 `X-Auth`。所有新年假读写携带 `kind='annual'` 与 `period='YYYY'`；公休调用显式携带 `kind='public'`。年假请求事实不再生成或依赖 `annualBatchId`。既有申请记录的 facts 仍需能被完成、取消和恢复流程读取，不能在切换时批量改写历史申请。

| 模块 | 改动 |
|---|---|
| `leave_submission` | 提交前从持久化维护开关检查 annual；关闭时按现有额度判断，成功提交时对 LA 年度行做幂等扣减；公休调用只增 kind 和 SQL 隔离所需参数，不改变 OA 规则。直接 HTTP 提交同样被后端拒绝 |
| `leave_completion` | 读取带 kind/period 的 LA operation evidence；成功/失败终态按原申请假种完成结算。开关开启后，已经受理的年假申请继续完成，不被维护开关拦截 |
| `leave_cancellation` | 年假按同一年度行、原 ref_id 和取消凭据返还；保留现有 X-Auth 及销假专用认证校验，防止跨假种退款 |
| `leave_recovery` | 所有恢复/退款查询带 kind/period；沿用现有幂等和 unknown 不自动重发约束，不因开关状态重复扣退 |
| `leave_queries` | 年假余额改查 LA ledger，不再调用 `annual_leave.available`；维护开关在后端额度计算处生效，响应含 disabled/message；前端只展示返回结果 |
| `leave_review` | 年假审批核对请求和账务证据带 kind/period；证据缺失时明确显示未核实，不从其他假种余额推断 |

现有 `/leave/settings`、`/leave/quotas` 的 annual 数据改由服务后端统一计算。开关开启时返回 `enabled=false` 和原文提示“年假正在维护期间，年假暂不可用”；额度为 0 时沿用现有 disable 行为。另增加一个仅管理员可写的开关入口，读取与写入同一服务侧数据库布尔值；精确复用哪一个现有管理身份校验，实施前按当前 admin 路由核对。

开关只拦截新申请，不改变已存在请求的 completion、cancellation 或 recovery。切换完成后，`annual_schema.sql` 中的 `annual_leave_balances`、`annual_leave_active_balance`、`annualBatchId` 约束/索引可在历史申请不再依赖它们后移除；删除时机待在途及历史查询兼容验证通过后确定。

## 7. Foundation、通讯录、离职与备份

Foundation 在处理 `user_leave_org` 时需要新增事务性下游通知。建议在 `contact_events` 的事件应用事务内同步写一条待派发记录（outbox），内容仅包括事件号、userid、发生时间和状态；独立投递循环调用 LA 的 `/api/internal/contacts/user-left`，失败退避重试，成功后标记完成。不可在 DingTalk receiver 的 ACK 路径中等待 LA HTTP 成功，也不可在 Foundation 的接收事务中跨系统同步提交。LA 删除接口必须幂等，重复通知不得报成账务失败。

LA 收到离职通知后，在一个本地事务内删除该 userid 的 `employees`、`leave_balances`、`balance_transactions`、`quota_logs` 和 `balance_snapshots`，不写 `is_disabled`、离职 tombstone 或人员审计。是否同时删除未来预占记录、以及已存在年假申请如何退款/结束，待确认；否则预占 worker 可能在离职后再次创建余额或流水。

为了避免旧离职事件迟到后删除已重新入职的余额，Foundation 投递前应检查通讯录镜像：若该 userid 在该离职事件之后已有更新的 active/user_add 事件，则将旧 outbox 标为过期而不发给 LA。LA 接口同时接收 event_time，并在已有 employee 行的 `synced_at` 更新晚于离职事件时拒绝删除该新行。以上只用现有事件时间和镜像，不在 LA 留离职审计；时序仍需按实际同步字段验证。

保留 Dingpan 每小时备份。由于恢复旧备份会带回备份点之后已离职人员的余额，恢复流程必须在恢复完成、重新开放写入前，按备份时间重放 Foundation 中之后的有效 `user_leave_org` 通知；不可要求 LA 长期保留离职墓碑。需确认 Foundation 事件/outbox 的保留期足以覆盖备份恢复窗口。

通讯录用户/部门和审批实例继续使用现有 Gateway v1.2 的 `GET /contacts/departments`、`GET /contacts/users`、`GET /contacts/users/{userid}`、`GET /approvals/{processInstanceId}`，或读 Foundation 镜像；本轮不增加 Gateway 端点。LA 同步完整 `dept_ids_json`，不区分真实主部门。所有业务日期和 period 按 `Asia/Shanghai` 解释，日期字符串不得先转 UTC 再截日；系统时间展示和定时任务也统一东八区。

## 8. 迁移、对账与回滚

1. **变更前取基线。** 通过已授权的备份/只读导出保存 LA 当前数据库；导出公休每个 `(userid,period,balance,name,month_type)`、员工 `current_balance`、行数、distinct userid 数和余额总和。不得在设计阶段访问生产库。
2. **离线预演 SQLite 重建。** 用生产结构的副本验证迁移 SQL、索引/触发器重建、回滚及 `PRAGMA foreign_key_check`。预检 NULL userid/period、重复键和余额数值精度。金额列保持 REAL，不转换单位。
3. **维护窗口停写并迁移 schema。** 单事务执行复合主键重建及审计列新增，所有旧行标记 public。提交前先验 foreign key check、行数与按用户逐行数据一致。
4. **公休读写隔离验证。** 全量代码中的公休 select/update/delete/insert 与冲突目标均加 `kind='public'`；检查 `current_balance` 只由 public 当前月同步。对旧快照和退款回放确认 kind 不会错配。
5. **切换年度额度权威。** 确认 Excel 年份、列单位、覆盖范围和初始数据来源后，再启用导入；服务侧所有新年假读取 LA。删除旧年度余额表前，先验证历史与在途申请完成、取消、恢复、review 均不依赖 annualBatchId。
6. **启用离职 outbox。** 先部署 LA 幂等删除接收端，再启用 Foundation 投递；核验重复投递、接收端不可用后的重试、重新入职事件排序及备份恢复后的离职重放。
7. **上线后对账。** 导出迁移后公休数据，与变更前基线按 userid+period 精确比对；要求用户集合、每行余额/姓名/月型和行数完全相同，公休余额总和、员工镜像无意外变化。另核对所有存量行 kind 均 public、无 annual 月份行、审计历史行已回填 public。

历史交接材料记录了“964 人”及“2,967.5”和“20,980 天”等不同上下文数字，不能直接作为生产验收总额。本次正式迁移以变更前同一时点的数据库导出作为唯一基线；确认 964 是否仍为当前行数，并将当时 total 以 x100 原值和展示天数同时记录。验收不得只比较总和，必须逐 userid/period 比对，以免两人余额互相抵消。

**回滚边界：** schema 事务未提交时直接 rollback；迁移后、启用新写入前，可停服务并恢复迁移前备份，再核对备份时间之后的合法公休操作。启用年度写入后，旧版 `(userid,period)` 主键无法表示相同 userid/period 的多假种，不能承诺直接降级代码即可安全运行。此时优先前向修复；如必须整库恢复，先导出并逐笔核对迁移后全部公休/年假操作与导入批次，再按批准的恢复方案重放。年假整批导入无单条撤回，不能把 schema rollback 描述成无损业务回滚。

## 9. 实施顺序、风险与待用户确认

### 9.1 分阶段顺序

1. **契约与测试准备：** 确认 Excel 单位、覆盖范围、重复 userid 策略、年度跨年申请归属、旧 annual 数据来源、离职预占处理；列出全部余额 SQL 和快照/回滚用例。先不动生产。
2. **LA ledger schema 与隔离：** 做 SQLite 迁移；kind 加到所有余额、流水、snapshot、日志查询；public 全部固定过滤 public；加 annual 单行读写和幂等增减。保留现有 public 算法行为。
3. **LA API 与人工运维：** 对现有 query/deduct/refund/adjust/rollback/evidence API 加 kind/period；实现整批年假导入与批次元数据；让人、部门、岗位和筛选结果使用同一调整通路。清理 DingTalk 余额推送和 departed_scan，保留小时备份。
4. **休假服务切换：** 先实现持久化维护开关及后端二次校验，再逐个切换六个模块。先年假查询，再提交/扣减，最后完成、取消、恢复、review；在途请求验证后才退休 employee service 旧批次余额权威。
5. **通讯录离职通知：** Foundation outbox 与 LA 接收 API 分开部署；先验证 LA 接收幂等和排序，再打开 outbox 投递；补充备份恢复时事件重放步骤。
6. **只在对账通过后启用：** 按第 8 节逐人逐期对账；开关默认关闭，先做小范围 Excel 导入校验和维护窗口演练，再正式开放由产品方指定的执行时点。

### 9.2 高风险点

- **遗漏某一个 public SQL kind 条件：** 年假行可能被公休结转、扣减、退款、预占、`current_balance` 镜像或回滚覆盖。需用全仓 SQL 检索和“同 userid+period 双 kind”测试逐类证明。
- **只改主表不改 snapshot/log/transaction：** 运维回滚按 userid+period 命中另一假种；operation evidence 可能把年假扣款当公休证据。
- **公休缺行逻辑创建 annual 行：** `_lazy_carryover`、月初发放和预占应用若没有固定 public，会将 annual 值带入公休或覆盖年度余额。
- **period 格式混用：** 年假 `2026` 与公休 `2026-11` 若靠日期猜测，跨年或特殊期会落错账。API 必须按 kind 校验，不用 `created_at` 推断旧 period。
- **单位误差 100 倍：** 把表格“天”直接当 x100，或把已有 x100 再乘 100；Excel输入单位确认前不得导入。
- **全批覆盖范围不清：** 只覆盖文件列出人员还是将未列出人员置零/删除，会改变未出现在文件内的额度；必须在实现前确认。
- **前端单独 disable：** 直接调用提交 API 会绕过维护窗口；开关必须在额度后端计算和提交入口都检查，完成在途申请时不检查。
- **旧年假批次仍为权威：** 一边查 LA 一边由 `annual_leave.available` 返回旧批次额度，会出现双重余额、错误拒绝或重复扣款。
- **离职删除遗漏残留：** 留下 quota_logs/snapshots 与“不留审计”矛盾；留下 future reservation 可能由月初任务重建余额。离职时在途申请的账务结果也需定义。
- **迟到离职事件或旧备份恢复：** 无 tombstone 意味着必须依赖 Foundation 事件排序/重放；否则延迟的旧事件会删除新入职余额，旧备份也可能复活离职余额。
- **迁移后直接回滚旧代码：** 旧版 upsert 假定 `(userid,period)` 唯一，新主键下不再成立；启用 annual 写入后不能承诺直接旧版降级。
- **仍从 DingTalk 同步部门但忽略完整列表：** 单个 dept_id 会漏掉兼岗部门，部门调整对象不完整；用全量 dept_ids_json 并对通讯录来源做差异核对。

### 9.3 待用户确认

1. Excel 的“年假额度”填天数还是已乘 100 的单位？允许 0 和半天（50）吗？非法值是否只校验非负和半天精度（50 的倍数），还是还需设置其他上限/范围？
2. “整批覆盖”是覆盖文件中列出的 userid，还是文件是完整年度花名册、未列出人员也清零？同一 userid 重复出现是否整批拒绝（建议拒绝，避免顺序覆盖歧义）？
3. 现有 `annual_leave_balances` 哪些数据可作为第一份 Excel 的来源？切换点仍有在途 annualBatchId 申请时，是否只保留其历史事实供完成/取消，直到自然结束？
4. 同一年度申请跨越 12 月/1 月时，扣哪一年的额度；是否必须按自然年拆分？现有需求未规定，不从“可跨月”推断跨年。
5. 离职时 future reservation 如何处理、已经提交/审批中的 annual request 如何终止或退款？“直接删除”与在途请求账务一致性需要明确策略。
6. 离职投递是否需要排除 Foundation 镜像中已被后续重新入职事件覆盖的旧离职；当前设计建议过期 outbox 不投递，并按 event_time 防止删掉新同步员工。
7. `annual-dept-reset` 现有端点及 3 月定时任务具体服务什么旧业务？本轮不应把它映射成自动清空；年假一次性定时调账成功后停用即可。若仍需旧 public 任务，需确认其范围与 kind。
8. “operator”应取已认证操作账号还是允许请求显式传入文本？当前通用 X-Auth 是服务凭据，不足以证明是哪位人工操作者。
9. 现有公休结转/未来预占规则仍位于 LA。是否接受本轮先保留其位置、只做 SQL kind 隔离，还是要求在同一改造中迁至休假服务？前者满足算法兼容但不是 LA 纯账本的最终状态。

---

本稿没有访问生产数据库、执行迁移或调用真实钉钉。方案中涉及的数字与代码路径来自现有本地材料，生产当前人数与余额必须在获准迁移时从同一时点的备份/只读导出核实。
