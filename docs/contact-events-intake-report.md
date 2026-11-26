---
任务：将 LA 人员通知接收口从固定 501 接通为三类人员事件的幂等事务处理
状态：完成
完成时间：2026-11-13 07:46 UTC
工作目录：D:/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin
改动文件：
  - leaveadmin/contact_event_receiver.py
  - leaveadmin/contact_event_store.py
  - tests/test_contact_cutover_api.py
  - tests/test_contact_events.py
  - docs/contact-events-intake-report.md
测试结果：专项 55 passed；全量 1 failed, 158 passed, 17 subtests passed（唯一失败为 leader 已确认的既有问题，无 skip）
阻塞/待决：
  - 通知先建档与首月额度初始化的衔接，由 leader 已指派的 LA-kind-impl-sol 在第二阶段解决，本轮未改同步代码。
  - 既有 test_init_employee_on_or_after_10th_gets_zero 仍失败，本轮未修改相关代码或断言。
---

## 结论与改动范围

`POST /api/internal/contacts/user-left` 已接通 `user_leave_org`、`user_add_org`、`user_modify_org` 三种人员事件。保留现有路径、独立 Bearer 鉴权、corp 绑定和五字段严格 DTO。接收口不再对合法事件固定返回 501。

本轮只改接收口、增加独立事务存储及专项测试，并更新旧接收口测试的合法事件预期。未改 `database.py`、`main.py`、`dingtalk_ops.py` 或其他 kind 相关代码；未提交、未部署、未连接真实钉钉、底座或生产库。接收口和旧切换测试此前即为未跟踪文件，本轮保留并在其上修改；新增文件同样尚未提交。

| 文件 | 具体处理 |
| --- | --- |
| `leaveadmin/contact_event_receiver.py` | 扩展三种人员事件；鉴权后进行严格 DTO 与 corp 绑定校验；调用事务存储；映射冲突、资料读取失败和 SQLite 错误。 |
| `leaveadmin/contact_event_store.py` | 从网关读取权威资料、构造员工投影；在同一 SQLite 事务中处理人员数据和幂等凭据。 |
| `tests/test_contact_events.py` | 临时 SQLite、ASGI 与 Mock 测试；覆盖事件处理、重投、并发、回滚、范围恢复与鉴权，禁止真实网络。 |
| `tests/test_contact_cutover_api.py` | 将旧 501 预期更新为成功响应；保持 corp 校验先于处理函数、严格 DTO 与时间格式相关断言。 |

## 请求与响应

仍只接收 `event_type`、`event_id`、`corp_id`、`userid`、`occurred_at`。多余字段拒绝，人员资料不通过通知载荷传入。

| 情况 | 响应 |
| --- | --- |
| 首次成功 | `200 {"accepted":true,"duplicate":false}` |
| 同键同内容重复 | `200 {"accepted":true,"duplicate":true}` |
| 同键不同内容 | `409`，`contact_event_conflict` |
| 未知事件类型 | `400`，`unsupported_event_type` |
| `org_dept_*` 部门事件 | `400`，`department_events_not_subscribed`，明确 LA 不订阅部门事件 |
| 多余字段、非法字段类型、非法时间格式 | `422`，`invalid_event` |
| 缺少或错误 Bearer | `401`，`unauthorized` |
| corp 与配置不符 | `403`，`corp_mismatch` |
| 通知 token/corp 未配置 | 保留既有 `503`，`contact_events_disabled` |
| 权威资料读取失败 | `503`，`contact_projection_unavailable`；不记录成功凭据 |
| SQLite 事务失败 | `503`，`contact_event_storage_error`；回滚数据与凭据 |

错误响应使用稳定错误码，不回显通知正文、上游错误正文或 token。

## 幂等与事务边界

独立表 `contact_event_receipts` 以 `(corp_id, event_id, userid)` 为主键，保存 `payload_sha256`、`event_type`、`applied_at`。五字段通知经确定性 JSON 序列化后计算 SHA-256，故同键不同内容会被识别为冲突。表在合法通知处理时通过 `CREATE TABLE IF NOT EXISTS` 建立，没有新增独立迁移脚本或多余索引。

处理前先查已提交凭据：重复事件直接返回，不再请求网关。首次 add/modify 在取得权威资料后才进入 `BEGIN IMMEDIATE`，避免在 SQLite 写锁期间等待网络。事务内再次查凭据，保证并发重复请求只执行一次人员变更。

五表删除或员工投影更新与凭据插入共用同一个连接和同一个事务。凭据插入失败会回滚此前人员变更。并发及回滚证据分别见：

- `tests/test_contact_events.py:142`，`test_concurrent_duplicate_notifications_apply_only_once`：两个并发请求均返回 200，duplicate 分别为 false/true，凭据只有一条。
- `tests/test_contact_events.py:154`，`test_receipt_failure_rolls_back_all_five_deletes`：用触发器使凭据插入失败，断言五表及在途预留的前后快照相同、凭据为空，响应 503。
- `tests/test_contact_events.py:109`，重复离职事件不会删除后来重新建档的同 userid 人员。
- `tests/test_contact_events.py:130`，同键不同内容在产生副作用前返回 409。

## 删除清单与在途保留

只有显式 `user_leave_org` 触发删除，按通知的 `userid` 删除以下五表对应行：

1. `employees`
2. `leave_balances`
3. `balance_transactions`
4. `quota_logs`
5. `balance_snapshots`

保留 `future_leave_reservations`，不对其他申请表发出删除或状态更新。测试 `test_departure_deletes_five_tables_and_preserves_in_flight`（`tests/test_contact_events.py:74`）验证五表目标人员已清空、其他人员仍在、在途预留整行不变。未实测真实在途申请后续完成过程。

## 范围判定的数据来源

| 事件 | 权威资料来源 | 是否按范围处理 |
| --- | --- | --- |
| `user_add_org` | `gateway_client.user` 完整人员详情 + `gateway_client.departments` 部门树 | 使用完整 `dept_ids` 与现有 `ROOT_DEPT_ID` 子树规则；不使用事件中的部门变更片段。 |
| `user_modify_org` | 同上 | 同上。 |
| `user_leave_org` | 已鉴权且 corp 绑定的显式离职通知，仅使用其事件身份和 userid | 不以范围排除推断离职，不拉资料再决定是否删除。 |
| 已有同键同内容重复事件 | 已提交幂等凭据 | 直接确认，不重新读取资料。 |

实现注释明确注明：范围判断使用网关完整人员详情，不能使用变更事件片段。`tests/test_contact_events.py:230` 用多部门员工验证：即使首个部门不在范围内，只要完整部门列表仍包含范围内部门，就保留其范围内投影和完整部门列表。

范围外新人成功接收但不建档。范围外现有人员只标记 `sync_absent`，不删除、不改变 `is_disabled`，保留人工禁用原因。重新回到范围内时，投影 upsert 沿用现有同步的 CASE 语义，清除 `sync_absent` 并恢复；人工禁用仍保留。专项测试覆盖移出后移回及人工禁用两个分支（`tests/test_contact_events.py:206`、`:220`）。

## 建档与首月额度的衔接

新格式入职/返聘通知同时携带 `foundation_received_at`（同事件首次接收时间）及 `entry_hired_date`（本次拉取的有效日期或 null）。额度优先使用本次日期，缺失时按上海时区取接收日，不用镜像保留的旧日期、不回写兜底日期到档案。仅补缺失的当期公休，不覆盖 0 或非零余额及其他假种。旧报文保留原回执和仅新建档初始化行为；缺日期脱敏留痕，不重放或补账。先更新全部 LA 消费实例，再更新底座；回滚先停止新格式入队并核对待发和在途消息。

通知建档只写人员投影，不创建余额、额度流水或额度日志，不发首月额度。岗位与部门变更更新完整部门列表、岗位、分类等字段，并保留既有余额。

已确认的衔接缺口：`leaveadmin/dingtalk_ops.py:352-359` 现有同步只在 `is_new` 或小时工缺初始化时进入初始化；通知先建档后，非小时工下次同步的 `is_new=False`，可能跳过首月额度初始化。这不是测试通过就消失的问题。

leader 已于 2026-11-13 指派 `LA-kind-impl-sol` 在第二阶段统一解决。本轮遵守文件边界，不修改同步代码，也不在通知接收口另发额度。该问题属于 LA 同步侧后续集成，无需底座改变通知载荷。

## 实际执行的验证与原文

### 初次 Windows 启动：环境错误，未执行测试

```text
cd /d "D:\workSpace\pi-def-workSpace\dingTalk\DingTalkleaveAdmin" && set "LEAVEADMIN_CONSTANTS=D:\workSpace\pi-def-workSpace\dingTalk\DingTalkleaveAdmin\constants.yaml" && set "PYTHONDONTWRITEBYTECODE=1" && python -B -m pytest -q tests\test_contact_events.py tests\test_contact_cutover_api.py
```

原文：

```text
C:\Users\admin\AppData\Local\hermes\hermes-agent\venv\Scripts\python.exe: No module named pytest
```

这是测试解释器缺 pytest，不是用例断言失败。未安装任何依赖，随后复用了既有报告中的 WSL 验证环境。

### 通知专项

通过 Windows cmd 后台工具实际执行：

```text
wsl.exe -d Ubuntu-24.04 --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml LEAVEADMIN_ENV_FILE=/tmp/leaveadmin-cutover-no-env LEAVEADMIN_AUTH_PASSWORD=test-only-cutover /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/test_contact_events.py tests/test_contact_cutover_api.py -q
```

原文：

```text
.......................................................                  [100%]
55 passed in 3.51s
```

任务 `b77c6692b`，exit 0，无 skip。

### 全量回归

按 leader 提供的命令执行（cmd 不需要 Git Bash 的 `MSYS_NO_PATHCONV` 前缀）：

```text
wsl.exe -d Ubuntu-24.04 -u postgres --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/ -q --no-header -p no:cacheprovider
```

结果原文：

```text
FAILED tests/test_new_employee_balance_init.py::test_init_employee_on_or_after_10th_gets_zero
1 failed, 158 passed, 17 subtests passed in 13.57s
```

失败断言原文：

```text
>           assert row is None  # 0天不建行
            ^^^^^^^^^^^^^^^^^^
E           assert (0.0,) is None

tests/test_new_employee_balance_init.py:82: AssertionError
```

任务 `ba6145eed`，exit 1，无 skip。失败与 leader 已报告的既有“零余额是否建行”问题一致；本轮没有修改其实现或断言。全量不声明全绿。

完整输出位于本会话证据目录：

- `D:/workSpace/pi-def-workSpace/dingTalk/dingtalk-gateway/.pi/tasks/01a1c46f-8deb-773f-a8cd-128b2768b243-35336/b77c6692b.output`
- `D:/workSpace/pi-def-workSpace/dingTalk/dingtalk-gateway/.pi/tasks/01a1c46f-8deb-773f-a8cd-128b2768b243-35336/ba6145eed.output`

## 底座配合与未验证范围

底座的五字段人员通知与三元组幂等语义已匹配，无需调整人员通知请求体。订阅保持 `CONTACT_NOTIFICATION_TYPES=user_leave_org,user_add_org,user_modify_org`；不订阅部门实体事件。运行时仍需现有通知 Bearer 与 corp 绑定配置，add/modify 另需既有网关人员和部门只读配置及授权。

本轮验证是临时 SQLite + ASGI + Mock 的离线验证。未验证真实跨服务投递、真实员工资料、生产 SQLite 权限、部署重启或真实在途申请自然结束。后续由 leader 协调整体联调与发布。
