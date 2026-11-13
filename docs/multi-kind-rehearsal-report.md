# D3：LA 多假种 schema 本地演练报告与生产执行清单

日期：2026-11-13。执行者：LA-kind-impl-sol。

**结论：历史快照副本上的 up → down → up、逐表对账及中途故障回滚通过；迁移后的现有 pytest 未全绿，不能据此批准生产切换。** 本轮使用真实历史快照，非合成花名册；它不代表当前生产数据。未连接生产、SSH 或真实钉钉，未提交、部署，未修改 LA 运行时代码和 up/down SQL。

## 1. 交付物与证据边界

- 受控执行器：`scripts/multi_kind_migration_runner.py`。
- 本报告：`docs/multi-kind-rehearsal-report.md`（含生产执行清单）。
- 输入 SQL：`docs/multi-kind-schema-up.sql`、`docs/multi-kind-schema-down.sql`，本次演练不改内容。
- 辅助材料保存在工作区 `.tmp/`：`d3-preflight-20261113.py`、`d3-prepare-20261113.py`、`d3-validate-20261113.py`、`d3-fault-injection-20261113.py`、`d3-launch-pytest-20261113.py`、`d3_pytest_adapter.py`、`d3-timing-20261113.py`。
- 任务依据：`.tmp/task-D3-migration-rehearsal-20261113.md`；B 类位置依据：`.tmp/la-kind-change-list-20261113.md`。

权威运行环境为 WSL Ubuntu-24.04、Python 3.12.3、Python 实际链接的 SQLite **3.45.1**。Windows SQLite 3.53.1 不作为本次兼容性验收依据。用户提供的生产 sqlite3 CLI 版本不等于生产应用解释器的链接版本，生产执行前必须另查。

## 2. 快照来源、隔离及旧 schema 补齐

历史源文件：`C:/Users/admin/Desktop/公休余额紧急恢复工具/restore_work/20260703-172027/admin.db`。以 SQLite URI `mode=ro` 打开源文件，通过 backup API 复制到 WSL 临时目录。源文件未迁移，未写入。

演练目录：`/tmp/la-d3-rehearsal-lkml58z0/`。

| 文件 | 用途 |
| --- | --- |
| `snapshot-copy.db` | 源快照的独立副本 |
| `working.db` | 仅在此副本补齐旧 schema 并执行迁移 |
| `baseline.db` | 补齐后、第一次 up 前的对账基线 |
| `up1-before.db` | 第一次 up 的 backup API 备份 |
| `down-before.db` | down 前备份 |
| `up2-before.db` | 第二次 up 前备份 |

该快照比当前代码旧：`balance_snapshots` 缺四列。复用 `leaveadmin/database.py:init_db` 的既有升级语义（当前源码第 99—105 行），仅在 `working.db` 增加：

```sql
ALTER TABLE balance_snapshots ADD COLUMN balance_x100 REAL;
ALTER TABLE balance_snapshots ADD COLUMN has_record INTEGER DEFAULT 0;
ALTER TABLE balance_snapshots ADD COLUMN period TEXT;
ALTER TABLE balance_snapshots ADD COLUMN version TEXT DEFAULT '';
```

补齐前该表为 0 行；未填充或改写任何历史行。`expires_at` 已存在，未重复添加。随后用 backup API 建立 `baseline.db`。补齐脚本为 `.tmp/d3-prepare-20261113.py`，不是 LA 运行时代码变更。

### 2.1 与 up.sql 前置状态逐表对照

下表列名为 SQL 复制时需要的旧列；执行器还检查列集合、主键、依赖、完整性及索引，不仅检查行数。历史 ALTER 后物理列顺序可能不同，按列名复制。

| 表 | up 前需要的旧列 | 历史快照差异 / 处理 |
| --- | --- | --- |
| `leave_balances` | userid,name,balance,period,month_type,updated_at,created_at | 所需列已存在；1902 行；旧主键 `(userid,period)` |
| `quota_rules` | month_type,category,days,updated_at | 所需列已存在；8 行；旧主键 `(month_type,category)` |
| `balance_transactions` | id,userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at | 所需列已存在；3533 行；迁移新增 kind 和 period |
| `quota_logs` | id,batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at | 所需列已存在；2858 行；迁移新增 kind |
| `balance_snapshots` | id,batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at | 原缺上列四列；仅副本按既有 init_db 升级补齐；0 行 |
| `annual_import_batches` | up 前应不存在 | 原无此表；up 后建空表 |

快照包含 employees 979 人、余额表 1902 行。不能将该人数写成当前 964 人，也不能用该快照证明当前生产 schema 等价。生产清单要求重新逐表比对。

### 2.2 自定义规则确实存在，不额外注入

该历史快照已有与代码默认种子不同的 special 规则和不同 updated_at，因此没有注入合成规则。以下为对只读 `baseline.db` 的实际查询输出；这些是**历史快照值，不是本次核实的当前生产值**。

```text
sqlite: 3.45.1
rule rows: [('normal', 'hourly', 5, '2026-06-24T17:32:38.930265'), ('normal', 'me', 8, '2026-06-24T17:32:38.930580'), ('normal', 'other', 4, '2026-06-24T17:32:38.930525'), ('normal', 'six_day', 6, '2026-06-24T17:32:38.930450'), ('special', 'hourly', 19, '2026-06-25T15:32:45.470522'), ('special', 'me', 26, '2026-06-25T15:32:45.512064'), ('special', 'other', 16, '2026-06-25T15:32:45.473611'), ('special', 'six_day', 22, '2026-06-25T15:32:45.472979')]
```

## 3. 执行器契约与回滚路径

`multi_kind_migration_runner.py` 使用同一连接、`isolation_level=None`，按 `sqlite3.complete_statement` 切分并逐条 `execute`，不使用 `executescript`。执行前创建不覆盖既有文件的 backup API 备份，执行 integrity_check；down 还要求提供 up 前基线。

COMMIT 前必须同时满足：

1. up 的 `_mk_guard` **恰为 18 行**；down 的 `_mk_down_guard` **恰为 16 行**。
2. phase 名与代码固定清单完全相同，无缺少、重复或额外项，所有 ok=1。
3. 完整性/FK 检查通过；列、主键和新增索引符合目标 schema。
4. 五张表的旧列与基线双向 EXCEPT 为空，行数及分组重复次数一致。
5. 未涉及表的数据和 schema 未改变，已有索引不丢失。

任何异常立即 ROLLBACK 并退出非零；最终恢复并核对 `PRAGMA foreign_keys`。SQLite CHECK 失败只终止单条语句，因此不能用“脚本继续跑到 COMMIT”代替此执行器契约。

实际 down 是混合方案：

1. 要求只有 public、无导入批次、无新 transaction period，且旧列仍与 up 前基线相同。
2. 重建不带 kind 的 `leave_balances` 与 `quota_rules`，复制旧列后替换原表。
3. 先删除本次新增、引用 kind 的索引，再对三个历史表用 `ALTER TABLE ... DROP COLUMN` 去掉新增列（流水还去掉 period）。
4. 删除空 `annual_import_batches`，恢复并核对 sqlite_sequence、原索引与 FK。
5. 16 项守卫、完整性及基线比较全部通过才 COMMIT。

因此 down 需要 SQLite ≥3.35；已有年假或新业务写入时不能假定可无损执行此 down。执行器本次只面向本地副本，`--confirm-local` 不是生产授权，也不是自动识别生产路径的安全装置。

## 4. 三轮执行命令和原始输出

以下命令已在本地隔离库执行；Windows bash 调用 WSL。报告中的路径不能改成生产路径直接照跑。

### 4.1 第一次 up

```bash
#指令说明：对已验证的隔离快照执行第一次升级并生成独立备份。原因：开始 D3 迁移演练。
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -- /opt/leave-foundation-verify-venv/bin/python -B /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/scripts/multi_kind_migration_runner.py --database /tmp/la-d3-rehearsal-lkml58z0/working.db --direction up --backup /tmp/la-d3-rehearsal-lkml58z0/up1-before.db --confirm-local
```

```text
migration complete: direction=up; counts=annual_import_batches:0,balance_snapshots:0,balance_transactions:3533,cron_runs:11,departed_candidate_audit:13,departed_candidates:13,employees:979,future_leave_reservations:71,leave_balances:1902,quota_logs:2858,quota_rules:8,scheduled_tasks:9
```

独立校验原文：

```text
sqlite_version: 3.45.1 phase: up
leave_balances: count=1902; both EXCEPT empty; multiplicities equal; all public
quota_rules: count=8; both EXCEPT empty; multiplicities equal; all public
balance_transactions: count=3533; both EXCEPT empty; multiplicities equal; all public
quota_logs: count=2858; both EXCEPT empty; multiplicities equal; all public
balance_snapshots: count=0; both EXCEPT empty; multiplicities equal; all public
sqlite_sequence preserved: [('balance_snapshots', 3981), ('balance_transactions', 3543), ('quota_logs', 2858)]
quota_rules including days and updated_at: identical
integrity_check=ok; foreign_key_check=empty
annual_import_batches=0; historical transaction periods=NULL
VALIDATION OK
```

### 4.2 down

```bash
#指令说明：对隔离演练库执行回滚并备份回滚前状态。原因：验证下迁路径及其数据保护。
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -- /opt/leave-foundation-verify-venv/bin/python -B /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/scripts/multi_kind_migration_runner.py --database /tmp/la-d3-rehearsal-lkml58z0/working.db --direction down --backup /tmp/la-d3-rehearsal-lkml58z0/down-before.db --up-before-backup /tmp/la-d3-rehearsal-lkml58z0/up1-before.db --confirm-local
```

```text
migration complete: direction=down; counts=balance_snapshots:0,balance_transactions:3533,cron_runs:11,departed_candidate_audit:13,departed_candidates:13,employees:979,future_leave_reservations:71,leave_balances:1902,quota_logs:2858,quota_rules:8,scheduled_tasks:9
sqlite_version: 3.45.1 phase: down
leave_balances: count=1902; both EXCEPT empty; multiplicities equal; no kind
quota_rules: count=8; both EXCEPT empty; multiplicities equal; no kind
balance_transactions: count=3533; both EXCEPT empty; multiplicities equal; no kind
quota_logs: count=2858; both EXCEPT empty; multiplicities equal; no kind
balance_snapshots: count=0; both EXCEPT empty; multiplicities equal; no kind
sqlite_sequence preserved: [('balance_snapshots', 3981), ('balance_transactions', 3543), ('quota_logs', 2858)]
quota_rules including days and updated_at: identical
integrity_check=ok; foreign_key_check=empty
annual_import_batches absent
VALIDATION OK
```

### 4.3 再次 up

```bash
#指令说明：对隔离库执行第二次升级。原因：验证回滚后可再次迁移。
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -- /opt/leave-foundation-verify-venv/bin/python -B /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/scripts/multi_kind_migration_runner.py --database /tmp/la-d3-rehearsal-lkml58z0/working.db --direction up --backup /tmp/la-d3-rehearsal-lkml58z0/up2-before.db --confirm-local
```

```text
migration complete: direction=up; counts=annual_import_batches:0,balance_snapshots:0,balance_transactions:3533,cron_runs:11,departed_candidate_audit:13,departed_candidates:13,employees:979,future_leave_reservations:71,leave_balances:1902,quota_logs:2858,quota_rules:8,scheduled_tasks:9
sqlite_version: 3.45.1 phase: up
leave_balances: count=1902; both EXCEPT empty; multiplicities equal; all public
quota_rules: count=8; both EXCEPT empty; multiplicities equal; all public
balance_transactions: count=3533; both EXCEPT empty; multiplicities equal; all public
quota_logs: count=2858; both EXCEPT empty; multiplicities equal; all public
balance_snapshots: count=0; both EXCEPT empty; multiplicities equal; all public
sqlite_sequence preserved: [('balance_snapshots', 3981), ('balance_transactions', 3543), ('quota_logs', 2858)]
quota_rules including days and updated_at: identical
integrity_check=ok; foreign_key_check=empty
annual_import_batches=0; historical transaction periods=NULL
VALIDATION OK
```

两次 up 的 18 项、down 的 16 项守卫均由执行器在 COMMIT 前核查。独立对账同时覆盖旧列值及重复次数，未以单独 COUNT(*) 冒充数据一致性。快照表虽为空，其历史 sqlite_sequence=3981 也保持。

## 5. 中途错误注入

辅助脚本 `.tmp/d3-fault-injection-20261113.py` 在隔离环境构造带错误的 SQL 副本，未编辑交付的 up.sql。注入发生在已进入事务、已建立 staging 表之后。该脚本调用同一执行器路径，跟踪错误后的标记及 ROLLBACK，并比对失败库、备份与迁移前基线的逻辑转储。

原始输出（退出 1 是本项预期结果，不算成功迁移）：

```text
injected error: OperationalError no such table: __d3_nonexistent_table__
runner exit: 1
staging CREATE reached: yes; post-error marker executed: no; ROLLBACK traced: yes
failed database and backup logical dumps equal baseline: yes
all three integrity_check=ok; foreign_key_check=empty

Command exited with code 1
```

由此确认本次注入点的首错即停和事务回滚；未测试进程被 SIGKILL、磁盘故障或生产宿主机故障。

## 6. 迁移后 pytest：方法与实际结果

现有 pytest 会自行建立临时库，直接指定历史 `working.db` 并不能覆盖测试夹具。因此在 LA 临时源码副本中加载仅用于演练的 pytest 插件：`init_db` 后对完整临时库执行 up，少数 minimal sample 夹具只补齐其所需 schema。测试插件不改业务 SQL，也不把预期失败标 xfail；复制的 `test_multi_kind_isolation` 不再重复添加 kind。使用网络命名空间和 socket 限制阻止外呼。

这是**迁移后 schema 的兼容性试验**，不是让全套 pytest 消费 7 月历史人员数据。历史数据无损由第 4 节三轮独立对账验证。

复制时点与测试命令原文：

```text
copy_time_utc: 2026-11-13T10:37:20.085684+00:00
source_copy: /tmp/la-d3-pytest-uuv56_jx
network_namespace: net:[4026532235]
runtime: 3.12.3
test_fixtures: independently migrated local databases; not the historical working.db
pytest_command: /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests -q -p no:cacheprovider -p d3_pytest_adapter
```

副本由 `.tmp/d3-launch-pytest-20261113.py` 在开跑时复制，只含必要源码、模板、示例配置、SQL 与测试，不复制 `.git`、`.venv`、私有配置或历史库。复制完成时点如上；它是文件级副本，不是其他 worker 的版本冻结或提交号。

结果原文：

```text
19 failed, 144 passed, 17 subtests passed in 14.24s
pytest_exit: 1
```

没有将此结果改写为 unittest 的 `Ran N / OK`。完整原始日志在 gateway 工作区：`.pi/tasks/01a1c46e-f6ed-73aa-b623-9623823f9b6e-36708/bb6a5e365.output`。空的辅助任务日志不作为 PASS 证据。

### 6.1 逐个失败分类

下列为测试名与 traceback 的对应；运行时代码行号以当时临时副本为准，清单行号随并发编辑可能漂移。

| # | 失败测试（tests/ 下） | 首个失败位置 / 原因 | 对应 B 类 / 能得出的结论 |
| --- | --- | --- | --- |
| 1 | test_contact_cutover_api.py::test_startup_disables_retired_tasks_without_deleting_data | 夹具第86行 INSERT 缺 leave_balances.kind | 非 B 业务调用；准备阶段失败 |
| 2 | test_contact_events.py::test_departure_deletes_five_tables_and_preserves_in_flight | 夹具第67行 INSERT 缺 leave_balances.period | 非 B；未触达离职业务 |
| 3 | test_contact_events.py::test_personnel_projection_updates_without_issuing_quota[user_modify_org] | 夹具第96行 INSERT 缺 kind | 非 B；未触达人员投影业务 |
| 4 | test_contact_events.py::test_concurrent_duplicate_notifications_apply_only_once | 夹具第67行 INSERT 缺 period | 非 B；未触达并发业务 |
| 5 | test_contact_events.py::test_receipt_failure_rolls_back_all_five_deletes | 夹具第67行 INSERT 缺 period | 非 B；未触达回滚业务 |
| 6 | test_contact_events.py::test_leaving_scope_never_deletes_or_disables_and_return_clears_absence | 夹具第67行 INSERT 缺 period | 非 B；未触达范围变更业务 |
| 7 | test_future_leave_reservations.py::test_future_check_ok_and_reject | _seed_employee 第38行缺 kind | 非 B；未触达额度检查 |
| 8 | test_future_leave_reservations.py::test_future_check_rejects_far_future | 同上 | 非 B；未触达日期检查 |
| 9 | test_future_leave_reservations.py::test_future_deduct_creates_pending_and_is_idempotent | 同上 | 非 B；未触达预扣 |
| 10 | test_future_leave_reservations.py::test_future_refund_pending_cancels | 同上 | 非 B；未触达退款 |
| 11 | test_future_leave_reservations.py::test_apply_future_reservations_deducts_next_month_once | 同上 | 非 B；未触达月初应用 |
| 12 | test_future_leave_reservations.py::test_special_period_cross_month_refund_uses_current_row_and_is_idempotent | 同上 | 非 B；未触达 D1 退款逻辑 |
| 13 | test_future_leave_reservations.py::test_applied_special_reservation_refund_uses_current_month_and_is_idempotent | 第278行辅助函数最终调用第38行，缺 kind | 非 B；未触达 D1 退款逻辑 |
| 14 | test_future_leave_reservations.py::test_applied_reservation_rejects_after_special_period_and_outside_special_window | 同上 | 非 B；未触达 D1 退款逻辑 |
| 15 | test_multi_kind_isolation.py::test_carryover_does_not_use_annual_balance | dingtalk_ops.py:116 carryover_balance_if_missing，INSERT 缺 kind | **B9**，实际业务失败 |
| 16 | test_new_employee_balance_init.py::test_init_hourly_employee_always_full_quota | dingtalk_ops.py:247 init_employee_balance，旧 ON CONFLICT(userid,period) | **B6**，实际业务失败 |
| 17 | test_new_employee_balance_init.py::test_init_employee_before_10th_gets_half_quota | 同上 | **B6** |
| 18 | test_new_employee_balance_init.py::test_init_employee_on_or_after_10th_gets_zero | 同上 | **B6**；尚未走到旧的“0天不建行”断言 |
| 19 | test_new_employee_balance_init.py::test_init_employee_without_hired_date_gets_zero | 同上 | **B6** |

分类合计：**5 个业务写入失败（B6×4、B9×1），14 个旧夹具失败（缺 kind 10 个、缺 period 4 个）**。后者来自目标 schema 的 NOT NULL 约束；旧 SQLite 复合主键曾允许夹具写入空 period，不能据此认定新 schema 有错。已将这 14 个不在 B 类业务清单内的失败单独通知 leader，本轮不修改夹具或运行时代码。

D1 同时编辑撤销/退款代码，因此特别核对了相关 traceback：上述退款测试停在种子 INSERT，不能将它们归为“D1 半成品造成的业务失败”，也不能声称 D1 在新 schema 上已通过。

### 6.2 B 类九处逐项覆盖情况

| B | 盘点函数（初始清单位置） | 本轮动态覆盖 |
| --- | --- | --- |
| B1 | database.py:686 rollback_snapshot | 未有本轮失败 traceback 触达；未验证 |
| B2 | database.py:966 set_leave_balance_abs | 未有本轮失败 traceback 触达；未验证 |
| B3 | database.py:1294 apply_hourly_monthly_reset | 未有本轮失败 traceback 触达；未验证 |
| B4 | database.py:2031 refund_leave_balance | 相关夹具先失败；未验证；D1 并发修改需后续固定版本复验 |
| B5 | database.py:2056 reset_leave_balance | 未有本轮失败 traceback 触达；未验证 |
| B6 | dingtalk_ops.py:242 init_employee_balance | 四个用例实际触达，旧冲突目标报错 |
| B7 | dingtalk_ops.py:798 _apply_monthly_quota | 未有本轮失败 traceback 触达；未验证 |
| B8 | database.py:1391 _carryover_in_transaction | 未有本轮失败 traceback 触达；未验证 |
| B9 | dingtalk_ops.py:110 carryover_balance_if_missing | 一个用例实际触达，缺 kind 报错 |

本轮没有执行 B 类改造；“预期有九处不兼容”是清单判断，不能写成“九处均已动态复现”。7 个旧冲突目标和 2 个纯 INSERT 均应由后续实现与对应测试关闭。

## 7. 本地耗时原文

独立计时副本：`/tmp/la-d3-rehearsal-timing-83jqmkl_/`，与三轮主演练隔离。计时包含 runner 的备份、迁移及内部检查，随后另跑独立校验。

```text
SQLite: 3.45.1
isolated_directory: /tmp/la-d3-rehearsal-timing-83jqmkl_
runner_exit: 0
validation_exit: 0
runner_backup_migration_internal_checks_seconds: 0.264
independent_validation_seconds: 0.120
total_seconds: 0.384
```

此值仅代表本地 1902 条余额、3533 条流水、2858 条日志的旧快照体量。**不承诺生产停写 0.384 秒**：生产规模、磁盘、备份介质、停服务、WAL 检查、对账、换库与启动验收均不包含在此实测值内。

## 8. 生产执行清单（仅编写，全部未执行）

当前 **NO-GO**：旧运行时代码的 B 类写入未完成，兼容测试未全绿；当前生产 schema 和应用解释器尚未核实。后续须 leader 单独下发生产任务，不能将本报告视为授权。

### 8.1 执行前放行条件

1. 确认受控发布版本：B 类九处 kind 化、测试夹具更新、D1 合入后，迁移 schema 的兼容测试通过；记录源码/SQL/runner 的校验值。不得边复制半成品边发布。
2. 核实生产实际应用解释器、LA 单元名、数据库绝对路径、备份目录和全部写入进程。不根据 CLI 版本、旧快照或本报告猜路径。
3. 通过应用实际使用的解释器执行下述只读检查；必须记录 Python 与 sqlite3.sqlite_version，down 要求 ≥3.35。不同版本须先在等版本环境复演。
4. 对生产五张旧表逐张运行 `PRAGMA table_info`、`index_list`、`foreign_key_list`，并检查 sqlite_master 的依赖。逐项比对第2.1节旧列、类型、默认值、NULL/主键、现有索引及约束。不能只比表名；不一致就停止，另出修订方案。
5. 校验旧库 integrity_check=ok、foreign_key_check 为空，无空/重复余额键或规则键。盘点行数、规则 days/updated_at、sqlite_sequence，保存受控基线。历史库缺四列的处理不意味着允许临场自动修生产 schema。
6. xlsx 功能若随版本发布，按迁移方案审核锁定 openpyxl 版本及生产 venv 重建/额外安装步骤；本轮未安装依赖，不能遗漏部署变更。

未来授权执行时的只读命令模板（变量须来自现场核实；本轮未运行）：

```bash
#指令说明：核对生产应用实际解释器的SQLite版本。原因：CLI版本不能证明DROP COLUMN兼容性。
"${APP_PYTHON:?}" -B -c 'import sys,sqlite3; print(sys.version); print(sqlite3.sqlite_version); assert sqlite3.sqlite_version_info >= (3,35,0)'
```

schema 检查 SQL（只读）：

```sql
PRAGMA table_info(leave_balances);
PRAGMA table_info(quota_rules);
PRAGMA table_info(balance_transactions);
PRAGMA table_info(quota_logs);
PRAGMA table_info(balance_snapshots);
PRAGMA integrity_check;
PRAGMA foreign_key_check;
SELECT name,seq FROM sqlite_sequence ORDER BY name;
SELECT month_type,category,days,updated_at FROM quota_rules ORDER BY month_type,category;
SELECT COUNT(*) FROM leave_balances WHERE userid IS NULL OR period IS NULL;
SELECT COUNT(*) FROM (SELECT userid,period FROM leave_balances GROUP BY userid,period HAVING COUNT(*)>1);
SELECT COUNT(*) FROM (SELECT month_type,category FROM quota_rules GROUP BY month_type,category HAVING COUNT(*)>1);
```

索引/FK 检查须对五表分别执行 `PRAGMA index_list(<table>)`、`PRAGMA foreign_key_list(<table>)`，保存全部结构，不输出人员行数据。

### 8.2 停写、备份和隔离迁移

1. 在维护窗口阻断余额写入口，暂停基础通知的 LA 投递并确认可积压重试；停止 LA 实际单元及其他同库调度/管理脚本，确认无其他 writer。仅停 HTTP 不代表停写完成。停写开始时间入记录。
2. 以现场确认的应用账户，用 SQLite backup API 从生产库建立新的、权限受限的 `pre-up.db`；再复制出**不被服务打开的离线维护库** `staged.db`。保留原生产文件及必要 WAL 状态，不用 cp 单独复制活跃 WAL 库。
3. 对备份和 staged 库做 integrity/FK 检查、逐表计数及旧列双向比对；保存 SHA-256 和 sqlite_sequence。备份路径须在另一受控目录，不能覆盖既有文件；验证恢复可读后才迁移。
4. 本轮 runner 只允许本地副本。不要给真实生产库传 `--confirm-local`。未来可对上述离线 staged 副本使用同一受审 runner；实际生产换库另由已授权发布步骤完成。

未来**仅针对已验证的离线副本**的命令模板：

```bash
#指令说明：迁移不被任何服务使用的离线维护副本。原因：保留原生产库与独立备份供回退。
"${APP_PYTHON:?}" -B "${RELEASE_DIR:?}/scripts/multi_kind_migration_runner.py" --database "${STAGED_DB:?}" --direction up --backup "${STAGED_UP_BEFORE:?}" --confirm-local
```

`STAGED_DB` 必须是独立副本且与生产路径、备份路径不同；由现场检查确认，标志本身不会识别生产路径。runner 拒绝既有备份文件和符号链接。

### 8.3 验收 SQL 与通过条件

在离线 staged 库保持只读校验，ATTACH 已核实的 pre-up 基线。以下用余额表示例，其他四张旧表用第2.1节的全部旧列做同样双向 EXCEPT 与重复次数比较；不得只抽查余额。

```sql
-- :baseline_path 使用参数绑定到独立、只读基线。
ATTACH DATABASE :baseline_path AS baseline;
SELECT userid,name,balance,period,month_type,updated_at,created_at FROM baseline.leave_balances
EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM main.leave_balances;
SELECT userid,name,balance,period,month_type,updated_at,created_at FROM main.leave_balances
EXCEPT SELECT userid,name,balance,period,month_type,updated_at,created_at FROM baseline.leave_balances;
SELECT COUNT(*) FROM leave_balances WHERE kind<>'public' OR kind IS NULL;
SELECT COUNT(*) FROM quota_rules WHERE kind<>'public' OR kind IS NULL;
SELECT COUNT(*) FROM balance_transactions WHERE kind<>'public' OR kind IS NULL;
SELECT COUNT(*) FROM quota_logs WHERE kind<>'public' OR kind IS NULL;
SELECT COUNT(*) FROM balance_snapshots WHERE kind<>'public' OR kind IS NULL;
SELECT COUNT(*) FROM balance_transactions WHERE period IS NOT NULL;
SELECT COUNT(*) FROM annual_import_batches;
SELECT name,seq FROM main.sqlite_sequence ORDER BY name;
PRAGMA integrity_check;
PRAGMA foreign_key_check;
```

通过条件：行数相同；全部旧列双向差集为空且重复次数一致；五表全为 public；历史流水 period 仍 NULL；import batches=0；规则 days 与 updated_at 原样保留；sequence 相同；目标主键/索引/默认值正确；完整性为 ok 且 FK 无行；未涉及表及索引不变。执行器提交前守卫必须 18/18；上述独立复核仍要留输出。

### 8.4 发布、回滚与恢复写入

1. 只有上述通过、匹配代码版本齐备且 leader 授权时才执行离线换库。须确认所有进程关闭数据库连接，先处理并核实 journal/WAL 状态；不得将旧 WAL 文件与新主库混用。保持原库和备份可恢复，不在本报告中猜测或自动执行文件替换。
2. 启动匹配的新运行时代码，先检查启动、规则读取、public 余额查询及既有记录。确认后再按批准顺序恢复通知投递、调度和写入口；记录停写结束时间。恢复写入前保留明确回退点。
3. **迁移事务内失败**：runner 应退出非零并已回滚；保持停写，核对库与 pre-up 基线、完整性及 sequence，不能忽略异常继续发布。
4. **尚未恢复业务写入**：对离线 staged 库用 down 演练命令回退并核验；或使用已校验 pre-up 备份恢复原库。down 必须使用首次 up 前基线，不能误用迁移后备份。
5. **已经恢复写入或出现年假/导入批次**：不要直接 down 或覆盖备份。先重新停写、备份迁移后现状，由 leader 处理新增数据与前滚方案；本轮 down 不是有新业务后的无损还原工具。

未来仅对离线副本的 down 模板：

```bash
#指令说明：在恢复写入前回退离线维护副本并留存回退前备份。原因：验证可回到首次升级前基线。
"${APP_PYTHON:?}" -B "${RELEASE_DIR:?}/scripts/multi_kind_migration_runner.py" --database "${STAGED_DB:?}" --direction down --backup "${STAGED_DOWN_BEFORE:?}" --up-before-backup "${STAGED_UP_BEFORE:?}" --confirm-local
```

生产维护时长应按“停止全部 writer → 校验备份 → 迁移 → 独立对账 → 换库 → 启动验收 → 恢复写入”的全流程记录。本地 SQL/备份/对账核心实测 0.384s，当前没有生产全流程耗时证据，不据此给出秒级承诺。

## 9. 未验证项及下一步

- 当前生产 schema、生产应用解释器版本、数据量及部署路径未核实；生产同步未执行。
- 现有运行时代码与新 schema 不兼容：本轮仅动态触达 B6、B9，其余七处仍需实现者修复并补齐验证。
- 14 个旧夹具需要由后续批次适配；未触达的 D1 退款路径需在固定版本上重新验证。144 passed 不代表全业务在新 schema 上可上线。
- 本次故障演练覆盖 SQL 异常回滚，不覆盖主机掉电、进程强杀、磁盘写满。
- 临时数据和测试副本保留给 leader，未清理；其中含历史人员数据的 DB 不进 Git、不进入普通日志。
- 所需 leader 决策：后续 B 类/夹具修改与固定版本兼容验收批次，以及通过后的单独生产任务。当前可以审阅交付物，无需为本次本地演练追加生产授权。
