# LA 多假种：表结构、迁移与对账方案（第一阶段）

状态：2026-11-13，待 leader 审阅。本文及同目录 SQL 均为**未执行草稿**；本阶段不改业务实现、不改依赖、不访问生产库、不执行 DROP、不部署。源仓为 DingTalkleaveAdmin，HEAD `964ff8f3d1143486a7b62d690f06f81bdf67f463` 加现有未提交改动；不是 la-pure。

配套交付：

- [正向迁移草稿](multi-kind-schema-up.sql)
- [反向迁移草稿](multi-kind-schema-down.sql)
- [SQL 与调用方清单](multi-kind-sql-inventory.md)
- [API 变更契约](multi-kind-api-contract.md)

依据：`multi-kind-quota-design-v2.md`、`.tmp/contract-audit.md`、`direct-call-cutover-report.md`，以及本次用户已确认的新口径。设计稿里的待定项以本文和 API 契约中的已确认决策为准。

## 1. 已确认口径

1. Excel 使用 xlsx，额度填天数，内部乘 100。允许 0、半天；必须是非负的 0.5 倍数，无业务上限。不能将 7.33 四舍五入为合法额度。
2. 导入是完整花名册覆盖：文件中人员更新，名单外人员本年年假清零；重复 userid、未知 userid、格式/数值校验失败均整批拒绝。先预览 N/M/K，确认后写入。
3. 年假归属三月导入的年份，period=`YYYY`；不引入跨年或到期清零。当前生效年假 period 是数据库里不晚于北京时间今年的最大年份，不是按人各自回退。
4. 离职人员在途单自然结束，删除后不能再申请；人员清理不保留 `quota_logs` / `balance_snapshots` 审计。删除与在途扣返衔接需要相关 worker 在第二阶段共同验收。
5. `quota_rules` 增加 kind，历史全为 public；本轮没有 annual 规则种子。生产规则必须原样复制，禁止用仓库种子覆盖。

## 2. 目标结构

`leave_balances` 保留原七列的类型与含义，加：

```sql
kind TEXT NOT NULL CHECK (kind IN ('public', 'annual')),
PRIMARY KEY (userid, period, kind)
```

`userid`、`period` 为 NOT NULL。`balance` 继续是 REAL、单位继续为分（天数×100），不在结构迁移中重新计算、舍入或改变余额。历史全部 `kind='public'`，原 period、name、month_type、时间戳原样保留。主账 kind **不设默认值**，遗漏调用方应明确失败。

`quota_rules` 保留 `month_type TEXT, category TEXT, days INTEGER, updated_at TEXT`，新增 `kind TEXT NOT NULL DEFAULT 'public' CHECK(kind IN ('public','annual'))`，主键改为 `(month_type, category, kind)`。缺省 public 保证旧版启动种子省略 kind 时仍能按公休插入；种子及迁移复制均使用 `INSERT OR IGNORE`，既有生产规则不被覆盖。注意 SQLite 的 `OR IGNORE` 会跳过 NOT NULL 违规行，原草稿缺 DEFAULT 的准确风险是缺失规则被静默跳过，不能据此断言启动必然抛错；普通 INSERT 则会报错。复制前后仍须逐行双向比对，不能忽略少行。

其余三表用 ADD COLUMN，避免重建自增 ID 与既有索引：

| 表 | 增列 | 历史处理 |
| --- | --- | --- |
| balance_transactions | kind TEXT NOT NULL DEFAULT 'public' CHECK(...); period TEXT | kind=public；**period 留 NULL**，不从 created_at 推测 |
| quota_logs | kind TEXT NOT NULL DEFAULT 'public' CHECK(...) | kind=public |
| balance_snapshots | kind TEXT NOT NULL DEFAULT 'public' CHECK(...) | kind=public；原 period/version/has_record 不变 |

默认 public 仅用于历史兼容。新代码的新增流水、快照、日志必须显式传 kind；新流水还须显式传 period。禁止以默认值代替跨系统契约。

新建：

```sql
CREATE TABLE annual_import_batches (
    batch_id TEXT PRIMARY KEY NOT NULL,
    period TEXT NOT NULL,
    operator TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    affected_count INTEGER NOT NULL CHECK (affected_count >= 0)
);
```

此表只存批次元数据，不保存原始 Excel、逐人撤销记录或人员明细。导入与批次记录同事务。导入期格式及对应年份在 API 边界验证，不给旧公休 period 强加新格式 CHECK。

保留现有 transactions 索引。新增 `(kind,userid,period,id)`、`quota_logs(kind,id)`、`balance_snapshots(kind,batch_id,id)` 非唯一索引；不凭空引入历史数据可能违反的唯一幂等索引。幂等动作需按 kind/period 匹配原业务键，见 SQL 清单。

`employees.current_balance` 仍只镜像公休；年假不能写该列。future_reservations 仍为公休专用，本阶段不增加年假未来预约模型。

## 3. 正向迁移步骤与执行器契约

SQLite 不支持 ALTER 主键。官方安全重建顺序依据：<https://www.sqlite.org/lang_altertable.html>。本次不运行 SQL，以下是后续获准执行时必须遵守的步骤。

1. 停掉所有本库写入方并验证无活跃写连接：HTTP、任务调度、联系人接收口、运维/恢复脚本等均在内。不能在旧进程运行时只换表。
2. 用 SQLite backup API 或停写后的可靠一致性备份建立整库备份；WAL 数据必须纳入一致性快照。记录备份校验和、schema/version、行数及逐行基线。不能只复制活跃的主 DB 文件。
3. 预检数据库确为预期旧结构：五表列名/类型、两张旧 PK、索引、触发器、视图、外键、schema_version；新列/annual_import_batches/重建临时名均未存在。检查 userid/period 空值、复合键重复、integrity_check、foreign_key_check。发现额外列/索引/触发器/依赖视图或入向 FK 时停止，先补入迁移方案；不得静默丢弃。不能仅凭 IF NOT EXISTS 认为已经迁移。
4. 保存连接原 `PRAGMA foreign_keys`，**在事务外**关闭，然后 `BEGIN IMMEDIATE`。事务内保存旧表的 TEMP 基线，先建新表，再复制，再双向比较。
5. 余额、规则逐行相等后，删除旧表并把新表改为原名。不要先改名旧表再创建新表，以免 SQLite 自动改写依赖对象的引用。按预检结果恢复索引/触发器/视图；草稿只覆盖当前代码已知结构。
6. 三张历史表 ADD COLUMN；建批次表及新索引。历史 period 留空。**不执行种子覆盖、不触碰 employees、future_reservations、历史假勤效果表。**
7. 同一事务检查：主账和规则双向 EXCEPT、总行数/逐人逐期数据、三张历史表旧列与 ID、kind 回填、历史 period NULL、FK。任何语句或校验失败，立即 ROLLBACK，不再执行后续语句。
8. 校验全通过才 COMMIT；在 finally 恢复原 foreign_keys 设置，并核验连接状态。完整验收后才启动已支持 kind 的新代码。

脚本只能通过逐条执行的受控 runner 运行，禁止 `executescript`，禁止遇错继续。下列参考函数给出可执行的异常处理和提交门禁；它是文档中的参考实现，尚未作为运维入口落地或执行。调用前仍须完成上文停写、备份及精确 schema 预检；`validate_result` 必须实际校验目标列/主键/索引与未触碰表的外部基线，并成功返回 True，不能使用空回调。

- 正向预期 **18** 条守卫，回退预期 **16** 条。名称清单固定在 runner 中，不能从本次实际 INSERT 数量或已插入行动态推导。
- 每条语句单独 `execute`；任意 SQL 异常、校验异常、缺失/重复守卫立即停止，当前事务立即 ROLLBACK，调用方退出非零。
- COMMIT 前检查守卫行数等于固定值、名称集合完全相等且每行 ok=1；失败的 INSERT 不留行，因此缺行就是失败。行数相等但名称不对也不能提交。
- 两个 SQL 草稿的最后一条可执行语句均为 COMMIT；恢复 foreign_keys 由 runner 的 finally 在事务外执行并回读，原值为 OFF 时也不得擅改为 ON。

```python
import re
import sqlite3

UP_PHASES = (
    "balance keys", "rule keys", "balance copy before rename", "rules copy before rename",
    "leave_balances preserved", "leave_balances public only",
    "quota_rules preserved", "quota_rules public only",
    "balance_transactions preserved", "balance_transactions public only",
    "quota_logs preserved", "quota_logs public only",
    "balance_snapshots preserved", "balance_snapshots public only",
    "historical transaction period stays NULL", "no annual batches",
    "sequence unchanged", "foreign keys",
)
DOWN_PHASES = (
    "leave_balances public only", "quota_rules public only",
    "balance_transactions public only", "quota_logs public only", "balance_snapshots public only",
    "no import batches", "no new transaction period", "balance reverse copy", "rules reverse copy",
    "leave_balances restored", "quota_rules restored", "balance_transactions restored",
    "quota_logs restored", "balance_snapshots restored", "sequence unchanged", "foreign keys",
)

def reviewed_statements(sql):
    # Only the reviewed drafts: statements end on line boundaries; comments use --.
    pending = ""
    for line in sql.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ""
    if re.sub(r"(?m)^\s*--[^\n]*", "", pending).strip():
        raise RuntimeError("incomplete SQL statement")

def run_checked(conn, sql, direction, validate_result):
    # Caller opens ONE fresh connection with isolation_level=None; never executescript.
    if conn.in_transaction or conn.isolation_level is not None:
        raise RuntimeError("fresh explicit-transaction connection required")
    if direction == "down" and sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError("SQLite >=3.35 required for DROP COLUMN")
    table, expected, count = {
        "up": ("_mk_guard", UP_PHASES, 18),
        "down": ("_mk_down_guard", DOWN_PHASES, 16),
    }[direction]
    statements = list(reviewed_statements(sql))
    codes = [re.sub(r"(?m)^\s*--[^\n]*", "", s).strip().upper() for s in statements]
    if (not codes or codes[-1] != "COMMIT;" or codes.count("COMMIT;") != 1
            or codes.count("BEGIN IMMEDIATE;") != 1):
        raise RuntimeError("unexpected transaction layout")
    original_fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    try:
        for statement, code in zip(statements, codes):
            if code == "COMMIT;":
                rows = conn.execute(f"SELECT phase,ok FROM {table}").fetchall()
                if (len(rows) != count or len(expected) != count
                        or {phase for phase, _ in rows} != set(expected)
                        or any(ok != 1 for _, ok in rows)):
                    raise RuntimeError("missing, duplicate or failed migration guard")
                if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("integrity_check failed")
                if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("foreign_key_check failed")
                if validate_result(conn) is not True:
                    raise RuntimeError("schema or external baseline check failed")
            conn.execute(statement)
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise  # CLI must propagate failure as a nonzero exit; never continue.
    finally:
        conn.execute(f"PRAGMA foreign_keys={int(original_fk)}")
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != original_fk:
            raise RuntimeError("foreign_keys restoration failed")
```

调用方不得吞掉上述异常并返回成功；命令行入口必须以非零状态退出。finally 若在 COMMIT 后恢复连接设置失败，也必须报非零并明确“结构已提交、连接恢复失败”，不能声称事务已回滚。正式 runner 还须在获准隔离验证时覆盖：任意语句异常、删除一条守卫、重复守卫、错误名称、CHECK 失败、外部基线失败，均不得提交；本轮未执行这些故障注入。
## 4. 规则值保护

leader 提供的生产基线（本会话未连库核实）：

| month_type | other | hourly | six_day | me |
| --- | ---: | ---: | ---: | ---: |
| normal | 4 | 5 | 6 | 8 |
| special | 16 | 19 | 22 | 26 |

迁移不重新生成这八行，而是复制实际表里的全部行（包括人工更新值、updated_at）。仓库种子 special 中的 0/20/18/0 不能拿来覆盖上表。后续 init_db 对 public 缺失行只能 `INSERT OR IGNORE`，冲突目标为三元键；不能 UPSERT 改 days。验收必须核对迁移前后的所有规则行，不仅比对这八个数。若现场与上述基线不同，应记录实际差异并核验来源，不能自动“修回”任一版本。

## 5. 迁移对账与通过条件

“964 人”是背景口径，不代替迁移窗口的实测。备份、迁移前与迁移后需使用同一停写窗口；记录余额总行数、distinct userid、各 period 人数/总分。若人数不是 964，先解释增减来源，不做硬编码删除或补齐。

必须通过的检查：

- leave_balances：行数相同；旧七列的多列双向 EXCEPT 均为空；旧复合键无重复；所有新 kind=public，annual 行为 0。逐 userid/period 的余额、姓名、month_type、created_at、updated_at 完全相等；REAL 值不 round。不能仅凭 SUM 相等通过。
- quota_rules：行数相同；旧四列双向 EXCEPT 为空；所有 kind=public；生产自定义 special 值及时间戳保持；没有 annual 规则。
- balance_transactions/quota_logs/balance_snapshots：旧列、旧 ID、行数和 sqlite_sequence 水位不变；历史 kind 全 public；历史 transaction.period 全 NULL；快照 version/has_record/period/expires_at 不变。脚本使用 ALTER，因此不会重排旧 ID。
- employees（含 current_balance）、future_reservations、所有假勤历史效果表：迁移前后逐行摘要一致。没有创建/删除人员，也没有新增业务流水。
- annual_import_batches 空；integrity_check 返回 ok；foreign_key_check 无行；旧索引存在、新索引存在、两主键顺序正确、kind NOT NULL/CHECK 生效。

示例核对 SQL（before 为备份只读连接/同一事务临时基线；两个方向都必须执行）：

```sql
SELECT userid,name,balance,period,month_type,updated_at,created_at
FROM before.leave_balances
EXCEPT
SELECT userid,name,balance,period,month_type,updated_at,created_at
FROM main.leave_balances WHERE kind='public';
-- 反向 EXCEPT 也必须返回 0 行，并单独比较 COUNT(*)。
SELECT period, COUNT(*), SUM(balance) FROM main.leave_balances
WHERE kind='public' GROUP BY period ORDER BY period;
SELECT month_type,category,days,updated_at FROM main.quota_rules
WHERE kind='public' ORDER BY month_type,category;
```

业务验收与结构对账分开：后续第二阶段需要回归同一 userid 同时有公休月行、年假年行的扣返/幂等、零余额初始化、12 个月结转、快照回滚、迟到撤销返回原年、规则读取和 Excel 整批失败。第一阶段没有业务改动，不在此伪报全量测试通过。

## 6. 回滚

- COMMIT 前：任意错误立即 ROLLBACK，恢复 foreign_keys；核实旧表/PK和基线仍在。结构迁移失败不能继续启动应用。
- COMMIT 后、尚未开放写入：优先恢复已验证的整库备份。也可审查配套 down 草稿；它只允许所有 kind=public、无导入批次、transaction.period 全 NULL、无新业务写入的状态，并需外部基线证明无新流水。仅看 annual 行为 0 无法证明可安全降级。
- 已开放新写入或导入过年假：**不能直接删 annual 再降级**。先停止写入、导出迁移后新增扣返和导入批次、对账并制定重放计划；优先前向修复。恢复旧备份会丢新流水，不是无损回滚。down 的闸门不满足时必须中止，不会自动删除业务数据。
- 代码、数据库、依赖一起回退：旧代码的双列 ON CONFLICT 无法运行于新 PK；新代码也不能假设旧 schema 已迁。必须按预检结果成对切换。

### down.sql 的准确执行步骤（5 步）

1. 停写并备份，外部基线证明迁移后无业务写入；检查全部 public、批次空、流水 period 全 NULL；保存 foreign_keys、事务外关闭后 BEGIN IMMEDIATE。
2. 保存五表旧列与三张历史表 sqlite_sequence；新建不含 kind 的 leave_balances_old_new / quota_rules_old_new，恢复旧 PK 并复制全部旧列，逐行双向比对。
3. 删除两张带 kind 的主账/规则表并改名旧结构新表；它们不是 AUTOINCREMENT，主账新增 kind-period 索引随原表删除，旧主键自动索引由旧 DDL 重建。
4. 先删除三张历史表新增的 kind 索引，再 DROP COLUMN kind（流水再删 period），最后删除已证实为空的批次表；历史表本体/旧索引/ID 保留，sqlite_sequence 必须与基线逐值一致。
5. 16 条固定守卫、旧 schema/索引、未触碰表基线、integrity_check/FK 全过才 COMMIT；失败立即 ROLLBACK；finally 在事务外恢复并回读 foreign_keys。

因此 down 采用**两表重建 + 三表 DROP COLUMN**，并非重跑 up。建 TEMP 基线、保护规则值、双向 EXCEPT 等检查与 up 共用思路，但目标表名为 *_old_new、旧主键不含 kind，历史表执行删列而非加列。不能用“DDL 前半段看起来相似”推断迁移方向。SQLite 的 DROP COLUMN 会重写受影响表数据；既有索引若依赖待删列，必须先解除依赖，否则操作失败并由 runner 回滚，不会强行删依赖。草稿只删除本次新增索引；预检发现额外索引、触发器、视图或入向 FK 即停止，不能宣称未知依赖会自动保留。两张重建表没有自增序列，三张历史表没有重建或重新插入，因此不重置序列，并额外逐值验证 sqlite_sequence。外键开关在事务外处理，事务内检查 foreign_key_check，最终恢复原开关。

## 7. 部署变更：xlsx 依赖

第二阶段拟在 `requirements.txt` 与 `requirements-production.txt` 均增加 **`openpyxl==3.1.5`**，不使用浮动版本。本阶段不修改实际依赖文件或安装包。openpyxl 的官方安装/读取文档：<https://openpyxl.readthedocs.io/en/stable/tutorial.html>。

生产 requirements-production.txt 是 pinned、只读 venv 基线；这次不是只替换 Python 文件。部署时必须另建与现基线一致的候选 venv，并安装上述固定版本，或经批准向目标 venv 单独安装；同时锁定并核对其传递依赖。保留旧 venv 供回退，验证 Python 3.12 导入、xlsx 解析、现有 urllib/requests 路径和服务解释器配置后才切换。不得把 requirements.txt 的开发浮动依赖混装进生产基线。

API 草案采用原始 xlsx HTTP body，避免为 multipart 额外引入未确认依赖；如实现选择 multipart，则须另列 python-multipart 的锁定与部署变更，不能只加 openpyxl 后假设上传可用。

## 8. 风险最高的三项

1. **静默串账**：public 的 12 个月范围会覆盖 annual 的 YYYY；init 的 NOT EXISTS、月发放幂等、快照与证据查询也可能跨 kind。仅改七个 ON CONFLICT 不够，必须逐项完成 SQL 清单。
2. **原数据/规则被改写或在线混跑**：SQLite 换 PK 需要重建；复制漏列、覆写 special 生产规则或旧进程继续写都会破坏对账。必须停写、逐行比较、保留一致性备份并配套发布。
3. **年假覆盖导入和迟到扣返**：预览后余额/花名册变化必须重新预览；导入不得覆盖未确认的人数范围；已确认单据必须带原 kind/period，不能在年切换或离职后把退回额度写到当前公休或新年。

未验证：生产实际 schema/964 人快照/生产规则、SQL 执行及回滚、xlsx 依赖安装、业务全量测试、真实钉钉和部署。第二阶段放行前，本交付不代表已具备上线能力。

## 9. 第二阶段补充：已建档但未初始化公休额度

状态：仅方案，待 leader 放行。此次不修改 dingtalk_ops.py、database.py、contact_event_receiver.py 或任何业务实现。

现有缺口定位：`dingtalk_ops.py:352-358`，同步先 `is_new, _ = await upsert_employee(emp)`，随后 `should_init = is_new or (category == 'hourly' and await needs_hourly_initialization(userid))`。通知接收口已建 employees 时，非小时工 is_new=False，直接跳过；建档成功不能证明已有额度。实际初始化在 `init_employee_balance`（当前约 212 行），其中写主账约 248 行、零余额冲突更新及流水子查询均须与 A 类 kind 守卫一起处理。行号会随并发改动漂移，按函数名和 SQL 片段定位。

建议实现边界：

1. `is_new` 只用于统计新增档案。非小时工新增 `needs_public_initialization(userid)` 判据：在既有部门/停用过滤后，该 userid **没有任何 public 主账行，且没有 public 账务流水证据**，才是“已建档但从未初始化”的候选。只查 employees 存在性、只查本月缺行或只看余额为 0 均不足够。已有 public 历史但本期缺行，应留给既有结转/月发放路径，不能按新员工再发一遍；有流水却无主账的异常应报告核对，不自动补额度。未迁旧 schema 用现有结构探测兼容；迁后所有判据显式限定 public，annual 行/流水不能阻止公休初始化。
2. **0 天也有公休账行**，视为已初始化：入职日导致的 0、人工清零、扣光余额都不能因下次同步再补发。对已存在的 0 行若无法证明属于未初始化，不自动改写；本次补缺仅覆盖通知先建档且尚无公休账务证据的明确场景。小时工继续既有 `needs_hourly_initialization` 业务政策，本次仅补 public 过滤，不擅自改变其专门政策。
3. 候选检查只是提示。非小时工真正落账时，在同一 `BEGIN IMMEDIATE` 写事务内重新检查上述 public 主账/流水条件；已有任何公休记录则退出，不走“零余额即可覆盖”的通用冲突分支。首次额度仍沿用现有 category/default_quota/入职日期计算，缺失入职日期沿用失败记录及后续重试，不猜日期、不默认额度；年假不参与此路径。
4. 初始化主账、回读实际 public 余额并更新 `employees.current_balance` 必须保持一致；事务失败不留“已初始化”假象。并发同步、月发放或人工调整先写入时，重新检查后保留该真实账行。成功初始化 0 天仍算“初始化完成”，统计须与“发出正额度人数”区分，不能继续以 returned_days>0 作为是否完成的唯一证据。
5. 同一文件只安排一名执行者：建议由负责 A 类的 LA-migration-deepseek 将同步判据、init SQL 的 kind 过滤与事务内复查一并合入，结构方案侧只提供规格和验收；须等 leader 明确第二阶段放行，不另派人在 dingtalk_ops.py 上并行改同段。

第二阶段必要验收（本轮未执行）：通知先建档后非小时工仍能首次初始化；普通月非小时工入职日 <10 与 >=10 分别沿用既有额度/0 天政策且 0 天有行；重复同步/人工清零/扣光均不重复补发；annual 独立记录不误挡 public，public 历史不误判为新人；小时工既有政策不回归；缺失入职日期/停用人员保持原处理；两个同步及同步与月发放竞争只保留一份真实账务结果，失败回滚时主账与人员镜像一致。
