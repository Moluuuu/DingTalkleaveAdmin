# LA 多假种 SQL 改造交接清单（第一阶段）

2026-11-13；方案交付，**未修改下列实现**。交给 LA-migration-deepseek 在 leader 放行后执行。范围为原 DingTalkleaveAdmin，不是 la-pure；不修改 employee-identity、contact_event_receiver.py。

定位基准：当前工作树（HEAD `964ff8f` 加未提交修改）的首次盘点，database.py 约 2160 行。并行改动会使行号漂移，实施必须同时按**函数名 + SQL 片段**重新定位。表中 SQL 为当前语句的识别片段；`...` 是本清单省略的列/动态占位符，不是新 SQL。dingtalk_ops.py 的最新快照比最初盘点增加约 7 行，下面采用新行号；backup 的最新快照已出现 public_scope 守卫，不能将旧报告当作未改动结论。

规则：P=固定公休 `kind='public'`；K=函数显式接受并验证 kind、period；同一写事务中的查询/更新/日志/流水必须使用同一 K。历史流水 period=NULL 的兼容只适用于 public，不能让新 annual 流水也漏 period。**不是给每条 SQL 机械拼 WHERE**：主键 ID 查询、全库备份、过期清理、人员彻底删除另有说明。

## 1. 优先顺序

1. 配套 DDL 和 init_db：主账无 kind 默认值，PK 变三元组，旧冲突目标会立即失效。
2. 核心扣返、证据和幂等 helper：kind/period 必须从调用入口传到底；先闭合账务再开放 annual。
3. 公休专用初始化、12 个月结转、月初/小时工发放、未来预约：每一条读写和子查询固定 P。
4. 管理查询、快照/回滚、规则、日志、任务参数与镜像：防止静默跨假种。
5. 开放年假预览/覆盖导入；没有完成前四项时不能往混合表写 annual。

## 2. Schema/init：database.py

| 定位 | 当前 SQL / 结构 | 必需改动 | 漏改后果 |
| --- | --- | --- | --- |
| init_db:65 | CREATE TABLE quota_logs(...) | ADD kind；新写显式带 K | 年假日志被误标 public |
| init_db:83、101–105 | CREATE/ALTER balance_snapshots(...) | ADD kind，保留原兼容列 | 批次查询/回滚混入不同假种 |
| init_db:130 | quota_rules PRIMARY KEY(month_type,category) | 重建为三元 PK，历史 public | 规则无法分假种 |
| init_db:152 | INSERT OR IGNORE INTO quota_rules(month_type,category,days,updated_at) VALUES(?,?,?,?) | 显式 public；只补缺失，不改已有 days | 缺 kind 硬失败；种子覆盖会破坏人工规则 |
| init_db:159 | leave_balances PRIMARY KEY(userid,period) | 按 up 草稿重建；旧值逐行复制 | ALTER 不能改 PK；新代码与旧表不兼容 |
| init_db:172、186–187 | CREATE balance_transactions；既有 userid/ref_id 索引 | ADD kind、nullable period，保留旧索引并加新非唯一索引 | 幂等/证据无法区分假种与归属期 |

**7 处主账 ON CONFLICT 目标**必须由 `(userid,period)` 改为 `(userid,period,kind)`：database.py 的 rollback_snapshot:683、set_leave_balance_abs:963、apply_hourly_monthly_reset:1291、refund_leave_balance:2030、reset_leave_balance:2053；dingtalk_ops.py 的 init_employee_balance:248、_apply_monthly_quota:804。

**2 处主账纯 INSERT**也必须加 kind：database.py:1391、dingtalk_ops.py:117。不能只检索 ON CONFLICT。这里的计数只针对 leave_balances，不包含规则、流水和快照 INSERT。

## 3. 公休专用路径：范围、子查询和发放

| 定位 | 当前 SQL 片段 | 改法 | 漏改后果 |
| --- | --- | --- | --- |
| dingtalk_ops.py carryover_balance_if_missing:90 | SELECT balance FROM leave_balances WHERE userid=? AND period=?{kind_sql} | 固定 P；检查 kind_sql 在新 schema 下确实生效 | 无 kind 隔离，兼容守卫不能掩盖缺失迁移 |
| 同函数:96 | UPDATE leave_balances SET month_type=? WHERE userid=? AND period=? | WHERE 加 P | 更新可能跨 kind |
| 同函数:105 | SELECT balance,period ... WHERE userid=? AND period>=? AND period<? AND COALESCE(name,'')<>''{kind_sql} ORDER BY period DESC LIMIT 1 | **范围查询加 P**，不要仅靠 period 字符串格式 | 年假 `2026` 会落入 `'2025-07'..'2026-07'`，被当公休结转 |
| 同函数:117 | INSERT INTO leave_balances(userid,name,balance,period,month_type,updated_at,created_at) ... | 增列并传 public | kind NOT NULL 报错 |
| dingtalk_ops.py init_employee_balance:248 | INSERT ... ON CONFLICT(userid,period) DO UPDATE ... WHERE leave_balances.balance=0 AND NOT EXISTS(SELECT 1 FROM balance_transactions ...) | 主账三元冲突、写 P；**NOT EXISTS 内也加 P**，按原业务条件保留动作/时间过滤 | 年假流水使公休初始化永久被判不可初始化，静默少发 |
| dingtalk_ops.py _apply_monthly_quota:788 | SELECT 1 FROM balance_transactions WHERE userid=? AND ref_id=? AND action='monthly' | 固定 P；新流水写确定 period | 跨假种同 ref_id 被判已发放 |
| 同函数:796 | SELECT balance FROM leave_balances WHERE userid=? AND period=? | 固定 P | 月发放读取错误余额 |
| 同函数:804 | INSERT ... ON CONFLICT(userid,period) DO UPDATE ... | 增 kind、三元冲突；镜像只写公休 | 硬失败，或污染公休镜像 |
| 同函数:814 | UPDATE quota_logs SET status=?,error_msg=? WHERE batch_id=? AND userid=? | 批次/人员条件再加 P | 混合批次状态串改 |
| database.py apply_hourly_monthly_reset:1280 | SELECT balance FROM leave_balances WHERE userid=? AND period=? | P | 小时工重置取错余额 |
| 同函数:1291 | INSERT ... ON CONFLICT(userid,period) DO UPDATE ... | P + 三元冲突 | 硬失败 |
| 同函数:1303、1309 | INSERT balance_transactions(...); INSERT quota_logs(...) | 显式 P；transaction 带 period | 公休写入无法被新幂等定位 |
| database.py needs_hourly_initialization:1347 | SELECT balance,created_at FROM leave_balances WHERE userid=? AND period=? | P | 判定初始化状态串种 |
| 同函数:1360 | SELECT 1 FROM balance_transactions WHERE userid=? AND created_at>=? ... | **流水也加 P**，不是只改主账 | 年假流水阻止公休初始化 |
| database.py _carryover_in_transaction:1372、1382 | SELECT balance,name FROM leave_balances WHERE userid=? AND period=? | 当前/前期两次均 P | 结转读错行 |
| 同函数:1391 | INSERT INTO leave_balances(...) VALUES(...) | 纯 INSERT 加 public | NOT NULL 硬失败 |
| database.py create_future_reservation:1541 | SELECT ... FROM balance_transactions WHERE userid=? AND ref_id=? AND action='deduct' | 固定 P，兼容历史 NULL period 要显式 | 年假流水被认作未来公休原扣 |
| database.py create_future_reservation:1598 | SELECT days FROM quota_rules WHERE month_type=? AND category=? | P | 读到其他假种规则 |
| database.py cancel_future_reservation:1622 | SELECT ... balance_transactions ... deduct | P + 正确原期 | 取消预约证据串种 |
| 同函数:1633 | SELECT ... FROM balance_transactions WHERE id=? | id 本身唯一；核验返回行的 userid/ref/action/P/period，不能只信外部 ID | 引用不属于本操作的扣减 |
| 同函数:1643 | SELECT ... balance_transactions WHERE ... ref_id ... refund ... | P，按原业务键查重 | 跨种退款误判已完成 |
| 同函数:1651、1661 | SELECT balance ...; UPDATE leave_balances SET balance=... WHERE userid=? AND period=? | 两条均 P | 公休退款写错账 |
| database.py apply_future_reservation:1764、1774 | SELECT ... leave_balances ...; UPDATE leave_balances ... | P；共用 helper 也要显式 P | 年假误入公休未来预约 |

kind_sql 若是“有列时加条件、无列时兼容旧库”的临时守卫，只能用于既有 public 迁移窗口；新 annual 入口必须要求 schema 已完成，不能走无 kind 分支。valid annual period 是 YYYY，valid public 是 YYYY-MM；两者通常不会同 period 碰撞，但**范围、按 userid 聚合、按 ref_id 查重不受这个保护**。

## 4. 通用账务与证据：database.py

| 定位 | 当前 SQL 片段 | 改法 | 漏改后果 |
| --- | --- | --- | --- |
| set_leave_balance_abs:963 | INSERT ... ON CONFLICT(userid,period) DO UPDATE SET balance=... | K + 三元冲突；annual 不写 employees.current_balance | 硬失败或镜像串账 |
| get_leave_balance:1423 | SELECT balance,name FROM leave_balances WHERE userid=? AND period=? | K；annual 只读其有效年，不执行 lazy carryover | 年假被公休月结转路径自动建错期 |
| _find_transaction:1823 | SELECT balance_after,days,created_at FROM balance_transactions WHERE userid=? AND ref_id=? AND action=? ORDER BY id ... | 加 K/原 period；返回 period/kind；public NULL 历史单独兼容 | 同 ref_id 不同假种/归属期互认 |
| _check_idempotent（调用 _find_transaction） | 无独立 SQL | 函数签名贯穿 kind/period；拒绝同操作键内容漂移，不只是加 SQL 参数 | 重放变成跨种成功 |
| _insert_transaction:1838 | INSERT INTO balance_transactions(userid,name,action,days,balance_before,balance_after,reason,ref_id,created_at) ... | 新增 kind、period；所有调用点必传 | 新年假记录被默认成公休且无法退回原年 |
| deduct_leave_balance:1891 | UPDATE leave_balances SET balance=... WHERE userid=? AND period=? ... | WHERE 加 K；余额判定和原子扣减用同一行/事务 | 扣减、余额和流水可能不一致 |
| refund_leave_balance:1929、1957 | SELECT ... FROM balance_transactions WHERE ... ref_id ... action='deduct' | K + 原期定位；历史 public NULL 明确分支 | 把年假原扣当公休 |
| 同函数:1982 | SELECT userid,action,days,created_at,ref_id FROM balance_transactions WHERE TRIM(ref_id) IN (?,?,?) | 带出 kind/period，按原单据范围核验 | 终态退款证据不完整 |
| 同函数:2007 | SELECT days FROM balance_transactions WHERE userid=? AND ref_id=? AND action=? | K + 原 period | 跨种同键错误查重 |
| 同函数:2022 | SELECT balance FROM leave_balances WHERE userid=? AND period=? | K，annual 使用原 debit period | 年切换后退到错误年度 |
| 同函数:2030 | INSERT ... ON CONFLICT(userid,period) DO UPDATE ... | K + 三元冲突；不能 annual 套用公休特殊时段规则 | 硬失败或错误归属 |
| reset_leave_balance:2053 | INSERT ... ON CONFLICT(userid,period) DO UPDATE ... | 现任务固定 P；若以后通用化另立接口契约 | 老月任务覆盖年假 |
| get_all_leave_balances:2070 | SELECT * FROM leave_balances WHERE period=? ORDER BY name | K + period；显式列/映射，返回 kind/period | 管理页口径不明，新增列影响依赖 SELECT * 的返回映射 |
| get_balance_transactions:2081 | SELECT * FROM balance_transactions WHERE userid=? ORDER BY id DESC LIMIT ? | kind、可选精确 period；显式返回列并含新字段 | 管理查询混账、对账无归属期 |
| get_leave_operation_evidence:2103 | SELECT id,userid,action,days,balance_before,balance_after,ref_id,created_at FROM balance_transactions WHERE ref_id IN (?,?,?) OR id=? ORDER BY id | **WHERE (ref_id IN (...) OR id=?) AND kind=? ...**；返回 kind/period 并核验 userid/原期 | 不加括号时 AND 只约束 OR 一侧，证据仍可串种 |

现 refund 根据 `created_at[:7]` 推导 debit_month，并有公休当前月/特殊时段校验。该分支只能保留给 public 历史；annual 必须使用原流水显式 period，不能拿退款发生月份或当前有效年替换。新年度导入不会改变在途单的原 kind/period。

## 5. 快照、日志、规则：database.py

| 定位 | 当前 SQL 片段 | 改法 | 漏改后果 |
| --- | --- | --- | --- |
| create_balance_snapshot:357 | SELECT 1 FROM balance_snapshots WHERE batch_id=? LIMIT 1 | batch_id 绑定一种 kind；查询/拒重按该契约核验 | 其他种批次被误认已建 |
| 同函数:383 | SELECT userid,balance,name FROM leave_balances WHERE period=? AND userid IN (...) | 加 K | 快照取值混种 |
| 同函数:423 | INSERT INTO balance_snapshots(batch_id,userid,name,balance,balance_x100,has_record,period,version,snapshot_type,created_at,expires_at) ... | 显式写 kind | annual 快照默认成 public |
| get_snapshots:462 | SELECT batch_id,snapshot_type,COUNT(*),MIN(created_at),MIN(expires_at),MIN(period),MIN(version) ... GROUP BY batch_id ... | 先按 K 过滤；必要时 group by kind,batch_id；响应带 kind | MIN(period)/人数掩盖混合批次 |
| rollback_snapshot:521 | SELECT id,batch_id,userid,...,period,version,... FROM balance_snapshots WHERE batch_id=? ORDER BY id | 核验批次全为请求 K，带出 kind | 公休回滚误用年假快照 |
| 同函数:627 | SELECT ... FROM leave_balances WHERE period=? AND userid IN (...) | K | 回滚前余额和审计取错 |
| 同函数:653 | INSERT INTO balance_snapshots(...) ... | 回滚前快照也写 K | 再次回滚不能正确定位 |
| 同函数:683 | INSERT ... ON CONFLICT(userid,period) ... | K + 三元冲突 | 硬失败 |
| 同函数:692 | DELETE FROM leave_balances WHERE userid=? AND period=? | 加 K，保留 has_record 原语义 | 删除另一种余额行 |
| 同函数:706、717 | INSERT balance_transactions(...); INSERT quota_logs(...) | K；新 transaction.period 必填；镜像仅 public | 恢复值与流水归属不一致 |
| get_snapshot_detail:761 | SELECT ... FROM balance_snapshots WHERE batch_id=? ... | 返回并验证 kind、period | 详情无法支撑可靠回滚 |
| add_quota_log:1128 | INSERT INTO quota_logs(...) ... | 显式 K | 年假日志误标 public |
| update_quota_log_status:1144 | UPDATE quota_logs SET ... WHERE id=? | ID 全局唯一，不需为了隔离硬改 PK；校验归属或仅接受服务端生成 ID | 错传 ID 仍可能改错日志 |
| get_quota_logs:1153 | SELECT * FROM quota_logs ORDER BY id DESC LIMIT ? | 普通页面按 K；跨种管理必须显式 all 并返回 kind | 年假/公休日志混展示 |
| get_quota_rules:1223 | SELECT * FROM quota_rules | 按 K 读；现调用默认绑定 public，不合并成同一个 month_type/category 字典 | 字典覆盖、错误发放 |
| update_quota_rule:1234 | UPDATE quota_rules SET days=?,updated_at=? WHERE month_type=? AND category=? | 加 K；本轮仅 public 可编辑 | 同月同类别规则跨种更新 |
| get_rule_days:1243 | SELECT days FROM quota_rules WHERE month_type=? AND category=? | 固定 P；同步所有调用点 | 月发放读错规则 |

## 6. 原仓残留调用、模板与备份

- `leaveadmin/attendance_effects.py:201`：send_public_leave_once 的原登记链路的 balance_transactions 原扣/证据 SELECT；若本次发布仍保留路由，须要求并核验 kind/原 period。不能因为 la-pure 已退役就假设原仓已删。
- `leaveadmin/attendance_cancellation.py:111`：cancel_public_leave_once 中 TRIM(ref_id) 的扣返流水 SELECT 同理。假勤外呼不属于此次机械改造；保留证据取值和 kind 核验的边界即可，实际退役由 leader 合并既有退役变更。
- `leaveadmin/main.py:395/427/489/511/526/608/615/622`：余额、检查、扣返、列表、流水、证据路由必须传递 K/period；管理快照/回滚/规则/日志入口见 API 契约。不能只改数据库函数而保留丢参数的路由。
- `leaveadmin/main.py:610` → get_all_leave_balances → `leaveadmin/templates/admin.html`：页面筛选、余额显示和批量操作必须绑定 kind/period；模板没有直接 SQL，不存在“改模板 SQL”。原有 current_balance 只能显示公休。
- `leaveadmin/dingpan_backup.py build_manifest`：旧盘点 MAX(period)/COUNT(*) 在 628–630；最新工作树约 641–643，已有 `{public_scope}`。public period 字段仍按公休月口径；总账记录数要明确是全表还是 public。整库备份必须包括两种余额及新批次表；不能为修 manifest 顺手过滤掉 annual。`MAX(id) FROM balance_transactions` 若表示整库水位可继续全表，需注明语义。
- `leaveadmin/windows_restore_leave_balance.py:19/37/44`：表名/COUNT(*) 的整库恢复校验，不是逐人账务 SQL。不要机械加 public，恢复必须包含 annual；需要识别新 PK/新表并防止新库误由旧代码打开。
- `leaveadmin/scheduler.py` 没有主账直读 SQL；风险在其 dingtalk_ops 回调和任务 payload。现公休定时任务固定 public；年假导入不是定时清零任务。RETIRED_TASK_TYPES 残留名字不是可调用函数。
- 当前全仓无 `def push_balances_to_dingtalk`、`def set_balance`，不要依设计稿旧名字创建新实现。

## 7. 有意保持跨 kind 的操作

- cleanup_expired_snapshots:445/451 的 `DELETE ... WHERE expires_at<?` / 老版 created_at TTL：全局过期清理可保留跨种；不能把“清理某批次”混成全局清理，回滚仍按 kind。
- 全库 backup/restore 的行数、事务全局 MAX(id)、schema 检查：保留全表语义；如展示 public 月口径，另立有名称的 public 指标，不能改备份内容。
- 真正的人员彻底删除：用户要求所有 kind 的余额与 quota_logs/balance_snapshots 一并清理，所以该类 `WHERE userid=?` 删除不应被固定 public。在途单自然结束的扣返由原单据 kind/period 定位；不得借此次清理改 contact_event_receiver.py 或重新创建可申请人员。
- 按自增唯一 id 精确更新不是同 userid 的多种行聚合；隔离应核验 ID 的业务归属，不必机械给所有 ID 查询加新冲突目标。

## 8. 第二阶段验收断言

1. 同一员工存在 public `2026-07` 和 annual `2026`，结转绝不取 annual；原 public 行和值不变。
2. 只有 annual 流水时，public 零余额首月初始化及月发放不被 NOT EXISTS/幂等查询阻挡；重复的同 kind/period 操作仍只执行一次。
3. annual 扣返只改原 annual period；年切换后退款不流入新年；public 旧 period=NULL 流水兼容不外溢到 annual。
4. 两种快照/日志/证据分开；OR 证据查询的两个分支均受 kind/归属期约束。
5. 主账所有 INSERT 显式 kind、七处冲突目标全改；新流水 kind/period 非遗漏；规则人工值原样保留。
6. xlsx 校验失败和预览过期均零写入；确认后全量覆盖/名单外归零/批次元数据原子完成，public 与 employees.current_balance 不动。

以上是必须新增/更新的业务验证点，不是本阶段已执行结果。行号、当前 SQL 与函数名需在实施 diff 中复核，尤其并行修改的 dingtalk_ops 和 backup 守卫；发现契约变化先回报 leader，禁止顺手改他人接收口。
