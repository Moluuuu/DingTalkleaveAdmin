# LA 多假种 API 变更契约（第一阶段草案）

2026-11-13；供 leader 审阅后下发第二阶段。本文不代表端点已实现，不修改 employee-identity 或联系人接收口。表结构/发布闸门见 [迁移方案](multi-kind-schema-migration.md)，具体 SQL 见 [改造清单](multi-kind-sql-inventory.md)。

## 1. 共用类型、金额和错误

- 通用账务读写显式传 `kind`（`public|annual`）和 `period`。public=`YYYY-MM`，annual=`YYYY`；缺字段/未知假种/日期格式不匹配 → 422，不静默默认 public。
- 原账务接口继续兼容 `days` 字段名，**单位仍为分，即天数×100**。新增响应优先标明 `balance_x100` / `amount_units`，不能把 Excel 的 7.5 天原样传给接受 x100 的扣减端点。
- 余额/流水/证据返回 kind、period；历史公休流水 period 为 NULL 时如实返回，不根据创建时间伪填。annual 新写必须带确定年份。
- 原 `ref_id`、原扣/销假关系、身份检查及事务幂等保留；把 kind/period 纳入证据核验。同一逻辑操作重放改变 kind/period 或金额必须拒绝，不能靠新维度产生第二笔扣减。
- LA 现有账务端点保留 X-Auth；退款取消保留 X-Cancellation-Auth 和既有调用方限制。当前联系人接收口是独立 Bearer/corp 契约，由 intake worker 负责，不按旧设计稿改成 X-Auth。

## 2. 既有路由逐项变更

行号为当前盘点 main.py 的定位提示；实现按路由和模型名重定位。

| 路由 / 定位 | 参数及行为变更 |
| --- | --- |
| GET /api/leave/balance（395） | userid、kind、period 必填；返回该账本余额。annual 只读指定年度，不调用公休 lazy carryover；没有该员工年度行时表现为无额度，不能复制上一年余额。 |
| GET /api/leave/check（427） | 加 kind/period；public 继续现有 OA 半天、公休预占/日期算法；annual 只提供账本事实，规则判断由休假服务负责，不套用公休跨月/特殊季节规则。 |
| POST /api/leave/deduct（489） | 请求增加 kind/period；public 的既有扣减/预占保留并固定 public；annual 对该年份原子扣减并写同 kind/period 流水，不进入未来公休预约。 |
| POST /api/leave/refund（511） | 增 kind/原 period；按原扣证据返还，不能从退款发生日期推导年份。 |
| POST /api/leave/refund-cancelled（526） | 已有 period，增加 kind；核验原扣 kind/period、销假幂等键；保留独立取消认证。年假维护开关不阻断退款。 |
| GET /api/leave/all（608） | kind/period 必填；结果含 kind/period，不把两种余额相加。 |
| GET /api/leave/transactions（615） | userid、kind 必填，period 可用于精确筛选；每条返回 kind/period，包括历史 NULL。 |
| GET /api/leave/operation-evidence（622） | kind/原 period + ref_id；验证原单据人员，响应含真实 kind/period；public 历史 NULL 有明确兼容分支。 |
| POST /api/adjust、/api/adjust-batch、/api/dept-adjust（245/163/283） | 增加 kind、period；沿用原单人/名单/部门筛选与 x100 金额语义。年假支持同一账本更新逻辑，快照/流水/日志均记录 kind；不更新公休 current_balance。 |
| GET /api/quota-logs（318） | 普通查看按 kind；跨种查看必须显式 all，返回 kind，不能混作同一账本。 |
| GET /api/snapshots、/api/snapshots/{batch_id}（339/345） | 列表按 kind；详情含 kind/period；批次只属于一个 kind。 |
| POST /api/rollback、/api/rollback-adjust（355/379） | batch_id + kind；从同 batch/userid/period/kind 恢复，保留 has_record 语义。旧客户端若有兼容期，须由 leader 明确仅映射 public，不能默默承接 annual。 |
| GET/POST /api/rules（298/310） | 加 kind；本轮编辑/发放绑定 public。不存在 annual 规则时返回空而不是把 public 规则复制过去；保留人工 days。 |
| POST /api/leave/reset（565） | 明确只接受 public，校验 period；annual 不得由旧月度 reset 定时清零。 |
| GET /api/balance/{userid}（132） | 旧管理便利接口保持公休语义；不得将 employees.current_balance 当年假余额。年假界面调用显式 kind/period 接口。 |
| POST /api/batch-monthly（256） | 公休专用、固定 public；其规则查询和任务参数同样固定。 |
| POST /api/annual-dept-reset（269） | 旧名字不等于新的 annual 账本；不把现有操作自动改成年假年度清零。保留已有公休用途，annual 调账走显式 API。 |

保持用途和主要行为的端点/流程：人员及部门查询、认证、通讯录同步；GET /api/employees 的 dept/job 参数和完整部门成员筛选；任务管理 CRUD；GET /api/future-reservations、POST /api/apply-future-reservations、/api/future-reservations/retry 均为 public；POST /api/cleanup-snapshots 是全局 TTL 清理。内部 SQL 仍须按适用范围补隔离，不能因“端点不变”省略。

现原仓还存在 approval-detail/register-manual/release-terminal 假勤旧入口，另有 la-pure 的退役变更。此阶段不替 leader 合并退役或改接收口；若联合发布后仍保留，原扣证据须验证 kind/period，不让其成为旁路。

## 3. 年假有效期间与额度查询

建议新增 LA 只读端点 `GET /api/annual/effective-period`（拟定路径，不是当前已存在能力），保持 X-Auth：

```sql
SELECT MAX(period) FROM leave_balances
WHERE kind='annual' AND period <= :shanghai_current_year;
```

年份必须先满足四位年份格式。`:shanghai_current_year` 使用 `ZoneInfo('Asia/Shanghai')`，不依赖机器本地时区；数据库里的 created_at/updated_at 如果表示时刻仍按既有 UTC 约定，不一刀切改时区。

响应示例：`{"kind":"annual","period":"2026"}`；没有有效年度则 `period:null`，调用方显示无可用额度并阻止新申请。未来年份不能提前生效；员工在当前有效 period 没有行时额度为零，不能对该员工单独回退到更老年份。新年度导入后的新单用新有效期，已接收的在途单仍使用其保存的旧 kind/period。

具体额度仍使用 `GET /api/leave/balance?userid=...&kind=annual&period=2026`。写接口不接受省略 period 后由 LA 猜有效年；休假服务在受理时确定并冻结 kind/period，后续扣减、完成、取消、恢复、复核均透传原值。

## 4. xlsx 预览与确认导入

保留设计稿的 `POST /api/annual/import`，补充 `POST /api/annual/import/preview`。两者为待实现端点，使用 X-Auth。建议直接发送原始 xlsx body，Content-Type 为 `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`，查询参数 period、operator；确认请求再带 preview_token 和 `confirm=true`。这样不额外引入 multipart 依赖。浏览器发送 File 的 ArrayBuffer 即可。

### 4.1 解析与整批校验

依赖方案为 openpyxl==3.1.5，读工作簿使用 read_only 模式、保留公式类型以便拒绝公式；不用缓存公式结果当额度。解析的工作表选择必须固定并呈现在模板中，不能悄悄拼接多个名单；建议模板仅有一张数据表，多张含数据表作为格式错误拒绝，第二阶段模板一起定稿。

有效表头两列：`userid`、`年假额度`，缺失/重复/错列数整批拒绝。只包含格式但无值的尾列/尾行不算内容；完全空行可忽略，部分字段缺失的行不得忽略。错误包含 Excel 的真实行号（表头是第 1 行）。

- userid 单元格必须是**文本**。数字单元格即便显示格式为补零也拒绝，提示设为文本后重填；不能把 00123 读成 123 再猜测补回前导零。文本规范化规则须一致，重复检测使用同一规范化后的 userid。
- userid 不存在 → 整批拒绝；同 userid 出现两次 → 整批拒绝并报告两行。不能只保留最后一行。
- 额度必须是有限的非负数字，且天数×2 为整数；0、7.5 合法，7.33、负数、空单元格、布尔、公式和非数字均拒绝。用 Decimal 等明确精度路径判断，不能先 round 再校验。
- 天数×100 后存原 x100 单位，无业务上限。不能擅自加 365 等上限。既有 REAL 对极大数的表示能力不足时不能静默溢出或舍入，须明确报存储能力错误并回报 leader；任意精度存储不是本次暗改字段的理由。
- period=`YYYY` 为三月该次导入所属年份；界面明确展示归属年，不引入有效期或跨年结转。

错误示例：`{"code":"annual_import_invalid","errors":[{"row":8,"field":"userid","code":"unknown_userid"}]}`。全批先完成校验；任何错误都不更新余额、不建批次。

### 4.2 预览内容与人数口径

导入覆盖范围为当前 LA 人员花名册。文件中的未知人员不能自动建档。若发现“有年假余额但人员已删除”的孤儿行，预览前报数据一致性冲突，先由相关人员清理流程对账；不得隐式扩大名单或保留孤儿额度。

预览冻结 period、目标花名册、文件规范化内容及现有该年余额，返回：

```json
{
  "kind":"annual",
  "period":"2026",
  "update_count":964,
  "zero_count":20,
  "omitted_zero_count":15,
  "listed_count":949,
  "preview_token":"<opaque>",
  "confirm_required":true
}
```

上面人数只是口径示例，不是生产实测。N=本次花名册内将覆盖写入的人数；M=写入后额度为 0 的人数（包含文件显式填 0 及缺席归零）；K=不在文件而将清零的人数，K 是 M 的子集。额外 listed_count 避免把“文件行数”误当覆盖人数；可另显示原余额非零而被清零的人数帮助操作员核对，但不能替换用户要求的 N/M/K。

预览只读、无余额/批次写入。页面必须同时显示 N/M/K、年份、名单外清零含义，操作员确认后再调用 import。空名单也不能跳过预览而直接全员清零。

### 4.3 确认、并发与幂等

确认请求重传同一文件、period、operator、preview_token、confirm=true；token 绑定规范化内容和预览时花名册/该年余额版本，不能只绑定文件名。token 实现由第二阶段使用现有安全设施完成，不把文件明细持久化到 batches 表。

确认时在同一 `BEGIN IMMEDIATE` 写事务重新核对预览依据。花名册、年度余额或输入内容已变 → 409 `preview_stale`，**零写入，重新预览**；缺确认 → 拒绝。不能把用户确认过的 N/M/K 换成更新后的集合后继续写。

成功只更新 annual + 该 period：名单内写换算后的值，名单外写 0；公休余额、规则、其他年份、employees.current_balance 不动。余额变更与 annual_import_batches 同事务；中途错误全回滚。batch_id 从服务端预览凭证绑定的唯一批次生成；重复确认同一有效批次返回同一结果，不重新执行覆盖。凭证必须绑定请求内容，不能让客户端自选同一 batch_id 覆盖不同文件。

响应：`{"batch_id":"...","kind":"annual","period":"2026","affected_count":964,"zero_count":20,"omitted_zero_count":15}`。只存批次元数据，不保存上传文件和逐行撤销记录；批次表不承担可逆导入的承诺。导入后的纠错通过显式年假调账或再次预览覆盖，不提供伪造“无损撤销”。

## 5. 核对窗口开关（休假服务持有，非 LA 写接口）

开关归属 employee-identity，在其现有持久配置内保存；不使用进程内布尔值，不让 LA 反向依赖休假服务。本阶段只列跨仓契约，另一个 worker 实现。

建议接口名 `GET/PUT /api/leave/annual-maintenance`（休假服务内部管理端点，路径待 leader 集成定稿）：管理 GET 返回 `enabled`，PUT 显式传 `enabled:true|false` 并使用现有管理认证；默认及兼容策略由既有设计/配置决定，不借本阶段暗设线上开关值。面向员工的设置读取可只返回是否可新申请及提示，不暴露管理认证。

enabled 时阻止**新年假申请**，提示正在核对额度；public 及其他假种不受影响。已经接收的年假单继续审批/完成/扣返/恢复，LA 不在这些端点重新检查开关。开关不是导入事务锁；导入预览的并发核对仍独立必要。关闭后按当前有效年度余额恢复新申请。

## 6. 离职与单次年假调账

人员删除通知由 intake worker 维护现有受保护接收口，不新建与其认证冲突的旁路。通知保留 event_id 的幂等语义；人员删除后新申请失败，在途单继续按原账务证据结束。quota_logs/balance_snapshots 按 userid 清理所有 kind，不能仅删 public。需由 leader 联合确认“在途退款落账”和“删除人员不被重新创建”均成立。

现任务系统的 annual_adjust_once 使用显式 kind=annual、period 和现有调账逻辑，成功自动停用，不新增每年清零 cron。本阶段不改任务实现。设计稿尚未决的“排程时冻结筛选名单还是执行时重新查询”不能让机械改造 worker 自行选；应在该后续任务放行前由 leader 定稿，不影响本次 schema/清单交付。

## 7. 本阶段验证边界

已交付的是路由变更和新契约草案；未新增端点、未改模型/调用方、未安装 openpyxl、未跑生产或真实钉钉。第二阶段必须联测 LA 与休假服务的查询、受理、完成、取消、恢复、复核六条链路，不能以 LA 单仓 SQL 改造代替整链验收。
