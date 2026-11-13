# LA 多假种额度设计（方案 B）

日期：2026-11-13。状态：**设计稿，待主控评审；未实施、未执行迁移、未接触生产数据库。**

本稿沿用用户已定方案 B：公休保留原月度额度池，年假按发放批次，节假日调休按节日事件。新增假种不套用公休的结转、特殊月或默认额度。全文 SQL 是实施时的迁移/约束示例，不是已运行脚本。

## 1. 现状（LA 额度模型，含表结构和关键函数）

### 1.1 已确认的权威与单位

| 对象 | 当前结构/职责 | 设计必须保留的事实 |
|---|---|---|
| `employees` | `userid` 主键，含 `current_balance/default_quota/category/is_hourly/is_six_day/is_me` | `current_balance` 是公休当前月镜像，不是所有假种总余额，也不能反向覆盖权威账本 |
| `leave_balances` | `userid, name, balance REAL DEFAULT 0, period, month_type, updated_at, created_at`，主键 `(userid, period)` | 公休月池权威；主键变化会影响所有 UPSERT 和按月查询 |
| `balance_transactions` | `id, userid, name, action, days REAL, balance_before REAL, balance_after REAL, reason, ref_id, created_at` | 公休扣返/重置等审计流水；目前没有 `kind`，也没有可靠的原扣账期列 |
| `quota_rules` | 按 `month_type/category` 配置 `days` | 公休发放矩阵，不是年假、调休的通用发放规则 |
| `future_leave_reservations` | 下月公休预占及应用状态、原单和扣减流水关联 | 与审批取消、月初补跑一起构成公休业务链，不能借给新假种 |
| `quota_logs/balance_snapshots` | 调整批次日志、危险操作前快照 | 当前按公休解释；通用化时必须区分假种与批次，否则旧回滚会串账 |

代码依据：`leaveadmin/database.py:20`（初始化）、`:155`（余额表）、`:170`（流水表）。

**单位是 `DAY_X100`，1 天 = 100，半天 = 50。** 现有列的 SQLite 声明实际是 `REAL`，不是 `INTEGER`；“整数分”是业务单位，不能据此在迁移中顺便把历史列改为整数。`main.py:462` 的 OA 时段解析返回 `half_days * 50`，`:518` 等展示逻辑除以 100，`database.py:2089` 的证据响应声明 `DAY_X100`。本次保持公休原值、原列类型和历史精度；新建年假/调休表采用整数单位。不要把历史余额再乘 100 或除 100。

### 1.2 关键行为及源码依据

- `_carryover_in_transaction`（`database.py:1347`）：在调用方写事务内补当前月记录，回溯最多 12 个月找最近有姓名的公休记录；找不到创建零余额。增加 `kind` 后回溯也必须限定 `public`。
- `get_leave_balance`（`:1397`）：缺记录返回零；保留公休的返回结构和缺记录语义。
- `deduct_leave_balance`（`:1841`）：`BEGIN IMMEDIATE` 内进行原单去重、惰性结转、余额判断、扣减、流水和镜像同步；不能拆为先查询后无条件更新。
- `_sync_current_balance`（`:1831`）：只有当前月同步人员镜像；未来也只能同步 `public`。
- `refund_leave_balance`（`:1879`）：含原扣核验、整单退款上限、预占和取消门、特殊期跨月返还；这些是公休契约，不可拿来给批次退款选择目标。
- `get_leave_operation_evidence`（`:2067`）：同一只读事务返回原单预占和流水（包括 `future_apply:`、`future_refund:`），明确 `verification_state=unverified`；查到证据不等于许可执行扣返。
- `dingtalk_ops.py:65,74` 的年度整批发放/部门策略以及 `/api/annual-dept-reset` 是**既有公休发放策略**，不能因名称含 annual 就迁移为年假。
- 调度器 `scheduler.py:95-115` 调用月度发放、预占应用、部门调整、推送和年度部门重置；当前没有独立年假/调休批次发放任务。

主控提供的生产快照为 964 人公休，特殊月重置前后总额约 2967.5 → 20980 天。此信息作为背景使用，本轮未查询生产。964 是人员口径，不是 `leave_balances` 历史月份行数，也不是可直接写死的迁移断言。

## 2. 目标（方案 B 的具体形态）

### 2.1 三种额度各有权威，外层统一查询

| kind | 权威 | 选择键 | 可用额 | 发放/结转 |
|---|---|---|---|---|
| `public` | `leave_balances` | 人员 + 月份 | 沿用现有月池及预占逻辑 | 原公休规则原样保留 |
| `annual` | `annual_grants` | 人员 + 明确 `batch_id` | `quota - used - reserved` | 人工核实后显式批次导入；没有默认年终失效或自动按年发放 |
| `holiday` | `holiday_grants` + 节日目录 | 人员 + 明确 `holiday_id` | `quota - used - reserved` | 按明确节日事件核实发放；不自动根据日历给所有人发额度 |

`leave_balances` 的主键扩为 `(userid, period, kind)`，现有记录全部标为 `public`。**第一版不向该表写年假/调休月度副本**：两者从 grants 动态汇总返回；`period` 只是查询/报表时点，不为批次创造每月新余额。以后若建立报表投影，必须声明为可重建缓存，不能供扣减、发放和退款使用，也不能跨月求和。

这保留了方案 B 的 kind 维度和独立 grants，避免出现“两张表都声称自己是年假余额”的双重权威。

### 2.2 “public 一行不改”的兼容边界

公休金额算法、特殊月份、结转、人员分组、预占、取消、返回值及既有默认行为均不改。但是，改复合主键后，原 `ON CONFLICT(userid, period)` 会直接报错，无 `kind` 的 UPDATE/聚合会具备跨假种风险。因此必须修改**SQL 定位条件、冲突键、内部透传及流水过滤**，不是重新实现公休规则。

若“一行不改”被解释为公休相关 SQL/调用文本也绝不能修改，则它与改为三列主键无法同时成立。此处需主控确认接受“业务算法不改、必要 SQL 适配”的解释；若不接受，只能先保留两列主键、增加固定为公休的 kind 列，另行拆分结构迁移，不能声称三列主键已经落地。

### 2.3 已用、预占、流水各自职责

- grants 的 `used` 是已确认扣账的事务性汇总，包含迁移期初已用；`opening_used` 单列记录可核实的期初部分，避免混同为可原单退款的扣减。
- 新流水是审计和重算依据；新业务每次改变 `used` 必须与流水在同一个 SQLite 写事务提交，禁止 UI 直接改 `used`。
- `reserved` 从 LA 的有效预占记录汇总，不把休假服务的只读缓存当扣减依据；`blocked` 预占也计入占用。
- 新假种读接口缺配置返回 `configured=false`，不默认授予零额度/一天额度，不沿用公休“缺行即零且可结转”的行为。
- 所有写入需要业务原单、批次、操作幂等键和请求摘要；同键不同参数返回冲突，不默认为重复成功。

## 3. 表结构变更（含 ALTER/CREATE 语句）

### 3.1 公休表：SQLite 需要重建主键

SQLite 不支持直接 ALTER 更换主键。采用官方通用重建流程：新建目标表 → 显式列复制 → 删除旧表 → 新表改名 → 重建索引、触发器及受影响视图。不要先把旧表改名，否则外键/视图引用可能跟随到临时旧名。

迁移前应读取实际 `sqlite_schema`，保存相关索引、触发器、视图和外键定义；下面示例按本地 `init_db()` 已知结构书写，不能代替实际部署库结构盘点。

```sql
-- 仅为设计示例；停写、备份和前置检查完成后，由版本化迁移执行。
-- 若当前连接启用了外键，必须在事务外保存原开关并按官方步骤处理。
PRAGMA foreign_keys = OFF;
BEGIN IMMEDIATE;

CREATE TABLE leave_balances_v2 (
    userid TEXT,
    name TEXT,
    balance REAL DEFAULT 0,
    period TEXT,
    month_type TEXT,
    updated_at TEXT,
    created_at TEXT,
    kind TEXT NOT NULL DEFAULT 'public'
         CHECK (kind IN ('public', 'annual', 'holiday')),
    PRIMARY KEY (userid, period, kind)
);

INSERT INTO leave_balances_v2
    (userid, name, balance, period, month_type, updated_at, created_at, kind)
SELECT userid, name, balance, period, month_type, updated_at, created_at, 'public'
FROM leave_balances;

-- 此时应对比两表行集及原值；任何差异立即 ROLLBACK。
DROP TABLE leave_balances;
ALTER TABLE leave_balances_v2 RENAME TO leave_balances;

-- 同一事务内执行下文的流水 ALTER、grants、预占表及索引创建。
-- 按迁移前保存的定义恢复依赖对象，不漏掉生产已有对象。
-- foreign_key_check / integrity_check 的结果由迁移程序检查；不通过不能 COMMIT。
PRAGMA foreign_key_check;
PRAGMA integrity_check;
COMMIT;
-- 在事务外恢复原来的 foreign_keys 设置；不要无条件改变既有连接策略。
```

保留旧列类型、默认值和可空性，不夹带历史数据清洗。迁移前如果发现 userid/period 为空、异常月份、重复键或金额单位不明，停止核查，不用 `INSERT OR IGNORE` 或 `OR REPLACE` 掩盖问题。

### 3.2 流水增加假种和明确的资金归属

```sql
ALTER TABLE balance_transactions ADD COLUMN kind TEXT NOT NULL DEFAULT 'public'
    CHECK (kind IN ('public', 'annual', 'holiday'));
ALTER TABLE balance_transactions ADD COLUMN period TEXT;
ALTER TABLE balance_transactions ADD COLUMN bucket_id TEXT;
ALTER TABLE balance_transactions ADD COLUMN operation_key TEXT;
ALTER TABLE balance_transactions ADD COLUMN request_digest TEXT;
ALTER TABLE balance_transactions ADD COLUMN original_transaction_id INTEGER;

CREATE INDEX idx_bal_tx_kind_user_ref
    ON balance_transactions(kind, userid, ref_id, action);
CREATE INDEX idx_bal_tx_original
    ON balance_transactions(original_transaction_id);
CREATE UNIQUE INDEX uq_bal_tx_operation
    ON balance_transactions(kind, userid, operation_key)
    WHERE operation_key IS NOT NULL;
```

历史流水默认 `public`；这是基于原 LA 只管理公休的前提，部署前仍需确认没有旁路写入其他假种。历史 `period/bucket_id/operation_key/original_transaction_id` 保持 NULL，不能根据 `created_at` 臆造扣账月——特殊期退款、历史导入和跨月预占会使时间不等于资金归属。

新年假/调休流水：`bucket_id` 分别为 batch_id/holiday_id；`days` 沿用现有符号约定（扣减为负、返还为正），金额仍是 DAY_X100。`balance_before/after` 表示**本批次已扣账余额 `quota-used`**，不混入随预占变化的可用额。`original_transaction_id` 定位真正原扣；新写入应在应用层强校验原单人员、kind、批次与退款上限。

幂等键含调用来源、原单与操作类型，不能把金额放进键导致改金额变成新扣减。示例语义为 `source:application_id:commit`、`source:cancellation_id:refund`；摘要绑定人员、假种、批次、金额与原扣。历史重复 ref_id 不能直接加唯一约束；只给新增且非空的 operation_key 建唯一索引，兼容历史证据中的重复/冲突检测。

### 3.3 年假和节日事件/发放表

以下 `quota/used/opening_used` 均为整数 DAY_X100；新假种保持休假服务目前半天粒度，`%50=0`。未来若支持更细粒度，需要单独更改业务契约，不能顺便放宽。

```sql
CREATE TABLE annual_grants (
    userid TEXT NOT NULL,
    batch_id TEXT NOT NULL CHECK (length(trim(batch_id)) BETWEEN 1 AND 100),
    quota INTEGER NOT NULL CHECK (typeof(quota)='integer' AND quota>=0 AND quota%50=0),
    opening_used INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(opening_used)='integer' AND opening_used>=0 AND opening_used%50=0),
    used INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(used)='integer' AND used>=opening_used AND used<=quota AND used%50=0),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
    evidence TEXT NOT NULL CHECK (length(trim(evidence))>0),
    source_ref TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (userid, batch_id)
);
CREATE UNIQUE INDEX uq_annual_active_user
    ON annual_grants(userid) WHERE active=1;

CREATE TABLE holiday_events (
    holiday_id TEXT PRIMARY KEY NOT NULL CHECK (length(trim(holiday_id)) BETWEEN 1 AND 100),
    name TEXT NOT NULL CHECK (length(trim(name))>0),
    holiday_date TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0,1)),
    evidence TEXT NOT NULL CHECK (length(trim(evidence))>0),
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE holiday_grants (
    userid TEXT NOT NULL,
    holiday_id TEXT NOT NULL REFERENCES holiday_events(holiday_id),
    quota INTEGER NOT NULL CHECK (typeof(quota)='integer' AND quota>=0 AND quota%50=0),
    opening_used INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(opening_used)='integer' AND opening_used>=0 AND opening_used%50=0),
    used INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(used)='integer' AND used>=opening_used AND used<=quota AND used%50=0),
    entry_at TEXT NOT NULL,
    evidence TEXT NOT NULL CHECK (length(trim(evidence))>0),
    source_ref TEXT NOT NULL,
    operator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (userid, holiday_id)
);
```

字段说明及约束边界：

- `batch_id` 复用已核实的休假服务批次标识，不从当前年份推导；年假当前每人只允许一个活动批次，保留这一约束。无自动到期字段，不新增按年清零规则。
- `holiday_id` 复用既有节日 ID；holiday_date 使用经严格校验的 ISO 日期。entry_at 保存带时区的原入职时间，按 Asia/Shanghai 核验资格。
- `quota` 必须显式传入，不能 DEFAULT 100。迁移现有调休业务时按现有“每节日 100 单位”规则建立；开放任意额度属于待定业务扩展，不随新表自动启用。
- `evidence/source_ref/operator` 记录授权来源、导入批次和操作者，不存凭据或整份人员报文。重复导入同一主键同一内容幂等，不允许覆盖已有用量；变更走独立有审计的调整操作。
- 不增加到 employees 的级联删除外键；人员停用不允许删除历史额度与退款依据。节日目录不能删除已被发放/流水引用的记录。
- 外键需在新增写路径的每个连接上开启；跨表人员/假种/资金桶一致性与额度约束由事务内校验完成。SQLite 不提供 PG 的行级锁，不能照搬 `FOR SHARE`。

### 3.4 支撑跨服务预占的最小记录

如果 LA 成为年假/调休权威，只有 grants 两表不足以替代当前审批占用。必须有 LA 原子预占；否则两个休假服务进程都可能从同一个只读余额通过校验。

```sql
CREATE TABLE quota_reservations (
    kind TEXT NOT NULL CHECK (kind IN ('annual','holiday')),
    userid TEXT NOT NULL,
    reservation_id TEXT NOT NULL,
    bucket_id TEXT NOT NULL,
    amount_units INTEGER NOT NULL CHECK
        (typeof(amount_units)='integer' AND amount_units>0 AND amount_units%50=0),
    state TEXT NOT NULL CHECK (state IN ('held','consumed','released','blocked')),
    request_digest TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    transaction_id INTEGER REFERENCES balance_transactions(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (kind, userid, reservation_id)
);
CREATE INDEX idx_quota_reservation_bucket
    ON quota_reservations(kind, userid, bucket_id, state);
```

`reserved = SUM(amount_units WHERE state IN ('held','blocked'))`。没有自动 TTL 释放：网络超时、审批外发结果未知都必须保留占用。consumed/released 保留墓碑防止旧消息复活；同 reservation_id 不可换批次或金额。多态 bucket_id 不做伪外键，事务内按 kind 校验对应 grants 的存在和归属。

此表仅服务新假种，不替换 `future_leave_reservations`。若暂不建设 LA 预占，则只能停留在新增假种只读展示阶段，不能宣布 LA 已成为可安全写入的额度权威。

### 3.5 其他表的范围

`quota_rules`、公休快照、quota_logs 和 cron 配置第一版继续明确限定 public；不要把旧快照回滚函数扩成“恢复所有假种”。新增 grants 的导入/调整由带 kind/bucket_id 的流水与来源证据记录，预占由专表记录。若后续复用 quota_logs/snapshots，须同时补 kind、bucket_id、原版本与恢复校验，另行设计；本次不通过给旧表加一个 kind 字段就宣称可以回滚批次用量。

## 4. 代码改动清单（文件:函数，改什么）

### 4.1 查询、扣减和退款

建议兼容签名：

```python
get_leave_balance(userid, period=None, *, kind="public", batch_id=None, holiday_id=None)
deduct_leave_balance(userid, days, reason, ref_id="", period=None, *,
                     kind="public", batch_id=None, holiday_id=None,
                     operation_key=None, reservation_id=None)
```

保留原位置参数意义，新增参数均为 keyword-only，不能把 kind 插到 period 前面。`public` 分支保留原算法；新假种分发到独立批次实现，不能调用公休 carryover/future wrapper。新假种内部及新 API 使用明确命名 `amount_units`，只在兼容入口映射旧 `days`；不靠参数名猜单位。

- public 查询维持原缺行零值和返回字段；新假种需明确给出 kind、unit、configured、bucket、quotaUnits、usedUnits、reservedUnits、availableUnits。年假写入必须带实际 batch_id，查询可解析唯一活动批次并返回该 ID；调休写入必须带 holiday_id，未选事件只返回候选列表，不随机挑选或跨节日合并扣减。
- public 额度不足沿用原月池、特殊部门和未来预占规则；annual 按指定批次；holiday 按指定事件并保留已核实的入职/同月等资格规则。禁止跨假种、跨批次自动借余额。
- 年假/调休原子预占：`BEGIN IMMEDIATE` → 查同键/摘要 → 校验配置/身份/额度 → 计算本桶有效预占 → 插入 held → 提交。
- 确认扣账：同一事务验证预占身份及金额，增加 used、写扣减流水、held→consumed；扣减可用额时排除本条预占，不能把自己的冻结再算一次。重放直接返回同一原流水。无预占的管理扣减也必须在同一写锁内校验其他预占。
- 直接扣减示意条件：`UPDATE annual_grants SET used=used+:amount ... WHERE userid=:uid AND batch_id=:batch AND quota-used-:other_reserved>=:amount`，并检查影响行数。`other_reserved` 必须在当前写事务内读取。
- 返还必须按原扣流水定位原 batch/holiday，不按当前活动批次或当前月份返还；累计返还不得超原扣，used 不得跌破 opening_used。没有可核实原扣的期初调整走管理更正，不能伪装为原单退款。
- 审批拒绝/撤回仅在结果确定后释放 held；撤销已登记申请应在外部取消确定后，按原扣返还 used。任何 unknown 保留扣账或预占，不以“失败”自动加回额度。

### 4.2 精确调用点盘点

本地静态检索 `\b(get_leave_balance|deduct_leave_balance)\(`，排除函数定义后：

| 文件 | get 直接调用 | deduct 直接调用 | 位置 |
|---|---:|---:|---|
| `database.py` | 3 | 0 | get：937、1789、2028 |
| `dingtalk_ops.py` | 3 | 2 | get：308、564、1159；deduct：641、649 |
| `main.py` | 1 | 0 | get：458；deduct 经 `deduct_leave_balance_with_future`（565） |
| 其他 Python 文件 | 0 | 0 | 此两函数的直接调用检索未发现其他位置 |
| 合计 | **7** | **2** | 不包含 import、定义及间接调用 |

现有直接调用可借默认 public 保持行为，但都应标明公休用途；新 kind 必须由路由明确分发，不能让 annual/holiday 穿过 `deduct_leave_balance_with_future`。以上数字不是全部 SQL、退款或扣账入口数量。

### 4.3 文件与函数任务表

| 文件:函数/区域 | 必要改动 |
|---|---|
| `database.py:init_db` | 引入显式数据库版本/独立迁移，初始化不能靠吞 duplicate-column 异常完成主键迁移；版本不匹配拒绝启用写接口 |
| `database.py:get_leave_balance/get_all_leave_balances/get_balance_transactions` | 增加 public 默认过滤及新假种查询分发；列表不能重复人员或混成一个总余额 |
| `database.py:_carryover_in_transaction/_sync_current_balance` | 仅 public 可调用，全部回溯/补行/镜像操作限定 public；不更改公休规则 |
| `database.py:deduct_leave_balance/refund_leave_balance/_find_transaction/_insert_transaction` | 原公休逻辑保留、补 kind 过滤；新扣返具备批次和原扣关联、幂等摘要、事务写入 |
| `database.py:绝对设值/重置/快照恢复/预占应用及撤销` | 逐条检查 `WHERE userid/period`、两列 UPSERT、聚合和 `SELECT *`；全部明确 public，避免恢复其他假种 |
| `database.py:get_leave_operation_evidence` | 保留一致性快照和未核实声明，增加显式kind/桶/原扣/预占，保持冲突可见 |
| 新的批次存储模块（文件名实施时定） | 封装 annual/holiday grants、原子预占/确认/释放/退款；不把两千行 database.py 再复制一份 |
| `dingtalk_ops.py:carryover_balance_if_missing/init_employee_balance` | 公休写入、初始化及镜像路径补 kind 定位；新员工不能自动获得年假或调休 |
| `dingtalk_ops.py:check/deduct/refund_leave_balance_with_future` | 明确仅 public；保留特殊月份/特殊部门/次月预占算法 |
| `dingtalk_ops.py:adjust_balance_batch/dept_adjust_batch/rollback_adjustment/set_balance`及发放、刷新、推送路径 | 公休专用；旧日志/快照不能恢复 grants，不把新假种汇总写回钉钉公休额度 |
| `main.py:请求模型及额度路由` | kind 枚举、参数兼容、按种分发、单位标识、服务鉴权；详见第5节 |
| `scheduler.py:run_task` 的各任务分支 | 旧任务只作用 public；特别 annual_dept_reset 保持原义，未获规则确认前不新增年假自动发放 |
| `templates/admin.html`及管理展示 | 未来实施时分清公休月、年假批次、调休事件；不能混用总余额/公休回滚按钮；本稿未修改界面 |
| `employee-identity:annual_leave/holiday_leave/leave_submission/leave_completion/leave_cancellation` | 以后在休假服务独立任务中切为LA额度协议，保留审批事实；不得只改LA就宣布跨服务切换完成 |

重点 SQL 示例：现有 `ON CONFLICT(userid, period)` 出现在 database.py:680、945、1273、2010、2035 等处；还要检查 dingtalk_ops.py:80 起的独立结转 SQL。仅改 get/deduct 的函数签名远远不够。这里是设计清单，不声称已经完整验证每个旁路恢复脚本。

## 5. API 变更清单

下列为 `leaveadmin/main.py` 当前路由的处理建议。旧客户端省略 kind 始终按 public；未知 kind 拒绝，不能退回公休。新增假种写 API 必须显式 kind/批次/单位与幂等身份。新增服务写权限不能等同于管理 UI 密码；保留并扩展现有服务凭据/人员范围校验，不在本稿写任何凭据。

### 5.1 公共额度查询与业务扣返

| 现有路由（method，源码行） | 建议变更 |
|---|---|
| GET `/api/leave/balance`（455） | 增 kind，支持 batch_id/holiday_id；public旧响应兼容，新种返回批次明细和明确单位 |
| GET `/api/leave/check`（487） | 增 kind及桶；public保持OA半天解析和future逻辑；新种独立校验，不复用公休跨月限制或文案；结果仅为检查，不能代替原子预占 |
| POST `/api/leave/deduct`（549） | 模型增加kind/桶/operation_key/reservation_id；public默认路径保持；新种分发至批次扣账，不走future wrapper |
| POST `/api/leave/refund`（571） | 新种必须原扣流水及取消操作身份，禁止任意跨桶返还；public保留兼容校验 |
| POST `/api/leave/refund-cancelled`（586） | 当前受服务凭据、人员范围和公休原扣校验保护。第一版继续public-only，传其他kind明确拒绝；新种退款协议单独启用，不能直接沿用公休账期假设 |
| POST `/api/leave/reset`（625） | 保持public-only；不用于重置annual/holiday used，不因传kind绕过发放审核 |
| GET `/api/leave/all`（668） | 增kind和可选桶；默认原public列表，新种按本种列出配置/用量，不混进人员current_balance |
| GET `/api/leave/transactions`（675） | 增kind默认public，支持bucket_id和原单过滤；返回kind、unit、桶与原扣关联，历史未知账期保持NULL |
| GET `/api/leave/operation-evidence`（682） | 见5.3；默认public兼容，显式annual/holiday返回本种证据；不得把存在流水当成核实成功 |

### 5.2 管理接口、调度和相关流程

| 现有路由（method，源码行） | 第一版处理 |
|---|---|
| GET `/api/employees`（112） | 现有current_balance继续仅public；若展示新种须分字段/明细，不能覆盖原字段 |
| GET `/api/balance/{userid}`（131） | 明确为public余额；其他kind拒绝或引导到统一业务查询，不把原镜像接口悄悄改成全假种总额 |
| POST `/api/refresh-filtered`（142）、`/api/fetch-balances`（149） | public-only，保留原刷新/读取行为 |
| POST `/api/adjust-batch`（162）、`/api/adjust`（300）、`/api/dept-adjust`（343） | public-only；新种管理调整走带桶、证据及版本校验的grant接口 |
| POST `/api/refresh-balances`（278）、GET `/api/refresh-progress`（286） | 原任务仍public，不自动刷新或覆盖grants |
| POST `/api/batch-monthly`（311）、`/api/annual-dept-reset`（324） | public-only，后者不是年假发放接口 |
| POST `/api/push-dingtalk`（336） | public-only；钉钉的额度展示/假种映射另行确认，不把所有kind合计推送 |
| GET/POST `/api/rules`（358/370） | 保持public规则矩阵，显式说明不控制annual/holiday |
| GET `/api/quota-logs`（378）、`/api/cron-logs`（384） | 旧日志保持public语义；新的批次审计不能混用无kind旧日志作权威 |
| GET `/api/snapshots`（399）、`/api/snapshots/{batch_id}`（405） | 旧快照只public，batch_id是快照批次，不是annual batch_id |
| POST `/api/rollback`（415）、`/api/cleanup-snapshots`（428）、`/api/rollback-adjust`（439） | public-only；清理/恢复不能触及新grants和预占记录 |
| POST `/api/apply-future-reservations`（632）、GET `/api/future-reservations`（639）、POST `/api/future-reservations/retry`（650） | 公休专用，不泛化为annual/holiday预占接口 |
| GET `/api/leave/approval-detail`（698）、POST `/api/leave/attendance/register-manual`（735）、`/api/leave/release-terminal`（760） | 当前公休核验/登记/终态释放边界保持；先拒绝其他kind，不能只加参数就承诺支持所有假种 |
| GET/POST `/api/tasks`（783/796）、PUT `/api/tasks/{task_id}`（802）、POST toggle（812）、DELETE task（818）、POST `/api/tasks/run`（828） | 现有任务默认且固定public；不接受用kind覆盖旧任务语义 |

人员同步、停用、离职候选、认证、部门/岗位查询不直接增加额度kind参数。人员停用后的新种剩余额度如何处置属于待定业务规则，不能随同步删除历史grant。

拟新增、尚未存在的接口（具体路径评审时定）：

- 年假批次导入/启停与本批次调整；调休节日目录/发放导入/调整。要求证据、操作者、重复导入校验，不开通通用 `SET used`。
- 内部新种预占、确认扣账、确定结果释放、原扣退款接口；同一幂等身份可查询结果，超时后查结果，不换键重发。
- grants/预占查询用于管理对账。上述是目标能力，不是本轮已实现路由。

### 5.3 operation-evidence 的兼容返回

public 默认仍返回 `ref_id/unit/transactions/reservation/verification_state`，保持 future 前缀查询与重复/冲突行可见性；新增 `kind` 字段。不能在无说明情况下把旧单对象改为三假种数组。

显式查询新种时，建议在兼容包络内返回：

```json
{
  "code": 200,
  "data": {
    "ref_id": "approval-example",
    "kind": "annual",
    "unit": "DAY_X100",
    "bucket_id": "verified-batch-example",
    "transactions": [],
    "reservation": null,
    "quota_reservations": [],
    "verification_state": "unverified",
    "conflicts": []
  }
}
```

所有相关行在同一只读事务获取；每笔交易包含kind、桶、原扣ID、金额与幂等身份。`reservation` 继续只代表旧公休预占；新预占置于独立字段，避免形似字段造成客户端误判。同 ref_id 多人、多桶或跨kind冲突要显式报告，不能简单 LIMIT 1 隐藏；跨kind冲突只报告必要识别信息，仍遵守服务权限。默认只读public不被解释为“其他kind一定不存在”。业务调用方必须按明确kind/原单/单位核实，接口永远不自行赋予执行权。

## 6. 迁移方案（含回滚）

### 6.1 公休数据与SQLite结构迁移

1. 记录当前代码、DB schema版本、实际数据库路径、连接/调度写入源及迁移目标。准备只适配kind隔离、但不改变公休规则的兼容代码；旧二进制不能直接运行于新主键上。
2. 以只读方式盘点每月行数、不同userid数、主键、金额范围/单位/NULL、流水总数与重复原单、镜像，以及全部依赖对象。按部署当时数据核对964人的历史背景，不硬编码人数和天数作为唯一判据。
3. 获独立部署授权后暂停所有写入者：API写入口、cron、脚本和并行旧进程。只停Web而让scheduler继续写不算停写。
4. 在停写窗口使用SQLite在线backup API或一致性备份机制制作可打开核验的备份；记录事务/流水高水位。WAL模式不能只复制主`.db`，忽略未checkpoint的WAL。不要把12小时自动清理的业务快照当数据库结构备份。
5. 按3.1的版本化迁移一次性完成主键、历史public标记、附加列和新空表；不导入/发放annual、holiday，不改特殊月数据。
6. 逐行双向对比旧备份和新表的原字段及数值，按userid+period核对；历史流水条数/原内容/ID不变；镜像不变；所有既有余额行为在离线备份上验证。不能跨月份求和当作“余额总额相等”。运行foreign_key_check、integrity_check、依赖对象检查。
7. 新兼容代码先启用public读写，annual/holiday写保持关闭；确认没有旧进程、旧ON CONFLICT或恢复脚本再放行。新种授予与数据导入另起受控批次。

### 6.2 年假/调休数据迁移与现有审批占用

这与964人公休结构迁移是两件事，不得把所有人员自动发一份年假或调休。

- 冻结休假服务相应假种的新增申请/额度导入/扣退事件处理写入，选取明确切换水位；保留持久事件和原单，停写不丢弃回调。LA相关新种写同样关闭。
- 导出最小必要的已核实额度与申请身份、amountUnits、批次/节日、state/effect_state及原单映射，保留证据；处理敏感数据需单独授权，本轮未导出。
- annual：逐条复制既有 `quota_units` 原值、语义及batch_id，不根据年份重算法定天数。当前PG的quota可能已反映导入时旧系统余额，不能再扣一次导入前历史。技术搬迁时opening_used按0映射，前提是原quota的导入口径及其与facts的时间边界已经由来源证据确认；口径不明的人员/批次只保留只读，不启用LA写入。不得把不明口径的quota解释成“重新发放的全年总额度”。
- holiday：现有 `holiday_leave_opening.used_units` 是导入期初已用，先映射到opening_used/used；不能从100重新开始。必须按(userid,holiday_id)核对期初来源单据与facts不存在重叠：一笔申请若已折入opening，不可再作为本次新增用量计入。来源边界不清、出现重叠或原系统已经重复计入时暂停该桶并单独核实，不自动相减或借迁移释放额度；账务更正须另行授权。事件默认关闭，验证目录、入职资格、个人期初和不重叠证据后才启用。
- 原申请的有效占用谓词是：`state <> 'debit_rejected' AND NOT (state IN ('rejected','withdrawn') AND effect_state='confirmed')`。它包括部分已完成申请，不只是待审批。
- 对该谓词覆盖的每一笔金额建立一次且仅一次映射：能由原单及外部结果证明已经确认扣账的映射为LA扣账流水/used；其余映射为held或blocked预占。不能证明已完成的保留占用，不自动释放。以原申请ID建立稳定迁移身份，后续回调重放命中同一记录。
- 对每个人每个桶同时核对三项：① `新quota = 旧quota`（holiday旧quota为100）；② `新used + 新reserved = 经确认互不重叠的旧opening_used + 旧事实占用`；③ `新quota-新used-新reserved = 旧权威按相同口径计算的原始可用额`。annual期初按已核实导入口径映射，holiday取opening.used_units；缺少来源边界证据不能仅凭等式通过。对比使用未做max(0)截断的值，防止负余额被展示裁剪掩盖。同时逐笔核对唯一映射和原单/桶身份，不能只核对总额。
- 任一桶现有超额、缺批次、未知单位或无法映射都暂停该桶，不通过增quota/清预占把账“修平”。完成后禁用PG额度写入/本地admit权威校验，启用LA权威调用，再从切换水位恢复事件处理。

### 6.3 回滚分界

| 失败时点 | 回滚方式 |
|---|---|
| DDL事务未提交 | ROLLBACK；检查失败原因，原库继续保持停写，确认完整性后恢复原服务 |
| 已提交，但新库尚无任何业务写入 | 停止全部连接，恢复已核验的一致性备份及配套旧代码/配置；处理当前库WAL/SHM必须遵循SQLite恢复流程，不能混用旧db与新wal |
| 已恢复public写入，或新假种已存在写入 | **禁止直接覆盖旧备份或回滚旧二进制**；先停相关写入，保留当前账本和新流水，优先前向修复。若必须回退，需迁移/重放备份高水位后的全部变更并逐桶对账，另行审批 |
| LA与休假服务切换后失败 | 不能简单打开旧PG admit。先冻结相应假种，对齐LA已经成功但客户端未收到的预占/扣返，反向迁移新账务及回调水位后才考虑恢复旧权威 |

给三列主键表额外补一个 `UNIQUE(userid,period)` 并不是可靠兼容方案：它会禁止同一人员同月出现其他kind，并掩盖未完成的调用方适配。也不能靠直接删新表来恢复旧schema。

## 7. 与休假服务的关系

### 7.1 当前是两套不同语义，不可直接共享物理表

当前源码明确由休假服务拥有年假/调休额度：

- `employee-identity/annual_schema.sql:3-13`：`annual_leave_balances(user_id,batch_id,quota_units,active,evidence,created_at)`，每人仅一个active批次；没有used列。
- `annual_leave.py:17-41,58-65`：按batch聚合申请facts中的amountUnits，quota减占用得到可用额；admit在人员事务锁内校验活动批次和额度。导入额度直到显式刷新有效，不按年/月自动过期。
- `holiday_schema.sql:4-16`：节日规则 `id/name/holiday_date/enabled`，个人opening保存entry_at、used_units（0/50/100）和证据。
- `holiday_leave.py:21-27,47-61,65-85`：目录和个人期初同时存在才有资格；入职早于节日当日，同节日月份可使用；可用额为 `100 - opening.used_units - 有效申请占用`。
- 既有占用解除依赖确定的拒绝/撤回状态及effect_state确认；unknown仍占用。

**建议：共享业务标识、单位、证据和幂等协议；不共享物理数据库，也不复制成两个可写权威。** 现有表在PostgreSQL、LA在SQLite，休假服务使用jsonb facts、人员事务锁和FOR SHARE；SQLite需要独立事务实现。部分唯一索引本身SQLite也支持，不能把它误说成不兼容的主要原因。

### 7.2 推荐终态：LA权威、休假服务保留事实和只读投影

LA拥有 grants、预占和扣退流水；休假服务拥有申请、审批、时段互斥、登记与取消结果事实。休假服务的本地quota表可以短期冻结保留用于对账/回滚，或逐步变为明确标记的只读投影；不能再由本地表决定准入与释放。申请facts仍保留annualBatchId/holidayId及LA操作身份，作为后续撤销和审计依据。

仅把LA余额同步给休假服务只读，再继续执行本地admit，不足以保证并发安全。必须由LA原子预占确认可用额。也不能让LA减余额后，休假服务再用同一facts SUM二次减掉一遍。

跨数据库没有原子事务：建议休假服务先持久化稳定申请意图与操作ID，再调用LA预占，确认后再外发审批；崩溃恢复按同ID查询/重放。休假服务本地提交失败不能生成新ID再扣一次。结果未知时保留LA占用，待原单核实后释放；现有业务持久状态和重试机制可复用，不要求另造通用工作流平台。

若只完成LA表而尚未改完此协议，过渡期应继续由休假服务持有annual/holiday的唯一写权，LA只影子导入/展示并关闭这些kind写入；不能同时让两个系统管理同一笔额度。这是阶段边界，不是“两套余额长期并存”的目标。

### 7.3 发放规则：已确认与待定

- **年假按显式批次发放/刷新，年份可作描述，不作为扣减主键。** 初期建议经审核的管理员导入触发，复用现有batch_id/evidence；谁审批、上传格式、计算工龄/法定天数的来源均待定，未确认前不自动算额度。
- 年假切新active批次时，旧批次和原扣永远保留供退款/对账。**退款回旧批次之后如何恢复员工可用额度待定**：不能只更新inactive批次used就宣称员工已重新获得可用额度，也不能擅自把钱转入新批次。该业务规则确认前，第一版禁止停用存在held/blocked预占、或仍可撤销返还的原扣的批次；不能只拦pending/unknown而遗漏已确认但仍可退款的原扣。判定原扣不可再返还必须有明确规则证据，不能靠超时猜测。批次刷新写能力据此受限，初次发放和已核实存量的原批次扣退不受此限制。历史批次可按显式batch_id查询并标明active状态；若以后允许退款转入活动批次，必须另定双桶原子转移、幂等和审计契约。
- **调休按已核实节日事件发放。** 初期建议人工录入或导入现有已核实PG节日目录/个人opening；自动法定节日数据或钉钉事件只能作为候选信息，不能证明个人已获得/尚未使用调休额度。
- 当前调休每节日一天、入职资格和节日当月规则来自现有休假服务，应保持。是否扩展跨月、不同额度、失效日、离职处置、无核实期初人员补录以及多批次年假同时生效均待定；设计不替用户决定。

## 8. 风险清单

| 风险 | 看起来安全但实际会破坏的方式 | 控制 |
|---|---|---|
| **双重额度权威/重复占用** | LA扣一次，PG facts又减一次；或两个系统各允许一笔申请 | 单一写权，LA原子预占；切换逐单映射且冻结旧admit |
| 旧占用被释放 | 将所有held当临时预占，给超时/已完成申请统一过期释放 | 保留当前有效谓词，unknown持续占用，逐单核实 |
| 公休串账 | WHERE只按userid/period，镜像混入其他kind，月度回溯取到新假种 | 全部SQL和调用入口明确public；隔离验证 |
| 主键破坏旧代码 | 仅ALTER加列却声称换了PK，或旧ON CONFLICT继续运行 | 版本化重建和兼容代码，拒绝旧进程写入 |
| 单位/精度损坏 | 将20980天再次乘100、把REAL历史列强制整型/四舍五入 | 保留旧类型与原值，新种显式整数DAY_X100，验证边界 |
| 调休重复发放 | 忽略opening.used_units，缺期初记录默认一整天 | 无证据不发，迁移基线单列并与facts对账 |
| 退款落错桶 | 活动年假批次换了，就返到新批次；特殊期凭created_at猜原月 | 原扣ID+kind+人员+bucket定位；历史不明保持未知 |
| 只读检查并发超发 | 先GET可用再写，各进程都通过 | LA同事务预占/条件更新，检查行数，短事务不跨网络 |
| 幂等被绕过 | 重试换键或把金额放进key，旧消息重新预占 | 稳定操作ID+摘要，终态墓碑，同键异参冲突 |
| 日志/快照假回滚 | 旧公休快照覆盖全假种；数据库恢复丢掉切换后新写入 | 公休恢复范围固定，数据库回滚按写入水位分界 |
| WAL备份不一致 | 复制db遗漏wal，恢复时混用旧db新wal | SQLite一致性备份、停写、可打开核验 |
| annual名称误判 | 将annual-dept-reset当年假发放任务 | 保留公休原义，明确不同kind命名和任务权限 |
| 审批与LA部分成功 | LA预占成功但PG未提交，客户端换ID重试 | 持久意图、原操作ID重放、结果查询，unknown不释放 |
| 非必要规则扩张 | 增表顺手引入年终清零/节日自动发放/跨桶借额 | 未确认规则标待定，禁止默认行为 |

最大风险是**账务权威迁移时，把PG里的“期初已用 + 事实占用”重复计入或漏掉**，其次才是增加kind本身。只看余额总数一致不能证明原单、批次和退款关系正确。

## 9. 分阶段实施建议

1. **设计评审**：确认public算法不变但允许SQL适配；确认LA是最终权威、当前半天粒度、年假单active批次及调休既有规则；列出发放来源、未决批次切换等待定事项。本轮仅交付此稿。
2. **离线迁移演练**：在经授权的备份副本上实现版本化迁移，public逐行数据比对，检查全部写入/回滚/预占SQL。验证普通月、11/12/1/2特殊池、人员类别、当月镜像、跨月取消和历史证据，避免为新功能重写公休算法。
3. **结构与public兼容上线**：独立授权后按停写备份方案切主键和兼容代码，只开放原public业务；新种表为空或影子读。先确认public没有回归。
4. **新种只读灰度**：LA导入经核实的批次、节日及占用映射副本，与PG按人员/桶/原单对账；新种写关闭，PG仍是唯一权威。只读通过不能当作扣退链路通过。
5. **单假种、受控人员写灰度**：先完成LA原子预占/扣退与休假服务协议，在切换水位冻结并迁移一个假种；按明确人员/桶切唯一权威。不做两个系统“双写试试”。验证并发仅一份占用、同键重放、异参冲突、拒绝/撤销/unknown、旧批次退款、网络中断恢复。
6. **扩围与收尾**：逐假种扩大，停用旧额度写入口和本地准入逻辑，保留历史facts/来源/旧表只读用于对账。最后才考虑移除冻结投影；数据删除另行授权，不是灰度完成后的自动步骤。

**方案 B 可行，但有两项不能省略的前提：**允许公休SQL为kind做必要隔离；年假/调休的LA写权迁移必须包含原子占用与原单映射。若只新增两张grants再同步余额，或要求三列主键与旧SQL完全不动同时成立，这两个简化版本不可安全落地。

### 资料与证据边界

- 本轮仅只读核实本地源代码并写此设计文档；未改实现、未生成可执行迁移、未运行测试或数据库命令、未核实生产人数/余额/Schema。
- 主要代码证据：LA `leaveadmin/database.py`、`main.py`、`dingtalk_ops.py`、`scheduler.py`；休假服务 `annual_leave.py`、`annual_schema.sql`、`holiday_leave.py`、`holiday_schema.sql`。文内行号针对本轮工作树，未来修改后应以符号名为准。
- SQLite主键/约束重建依据：[ALTER TABLE官方文档第8节](https://www.sqlite.org/lang_altertable.html#making_other_kinds_of_table_schema_changes)。WAL备份依据：[SQLite Online Backup API](https://www.sqlite.org/backup.html)及[WAL文档](https://www.sqlite.org/wal.html)。
- 后续实施前仍需盘点实际部署库的索引/触发器/视图、旁路维护脚本及前端所有余额展示/恢复行为；本稿没有把设计清单当成运行验证。
