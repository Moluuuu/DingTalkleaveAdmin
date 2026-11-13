# LA 直连收口改造报告

日期：2026-11-13

## 结论

改造已完成本地代码与隔离测试。LA 的通讯录、审批详情读取改走网关；钉钉余额写回路径和每日离职扫描入口已退役；钉盘备份保留；机器人单聊保留；离职事件接收端已注册但保持 `501 not_connected`，不会删库。Windows 工具已改成 LA 本地 SQLite 灾难恢复工具，不再向钉钉写余额。

尚未部署，也未连接真实钉钉、真实网关或生产数据库。全量测试有 1 个改造前已经存在的失败，证据见下文；本次改造相关定向测试全部通过。

## 1. 本轮改动

- `leaveadmin/gateway_client.py:1-95`：新增网关只读 HMAC 客户端，调用 `GET /contacts/departments`、`GET /contacts/users`、`GET /contacts/users/{userid}`，校验响应字段并支持通讯录分页。
- `leaveadmin/dingtalk_ops.py:183-200,273-376`：`_get_all_depts`、`fetch_user_detail`、`_pull_active_contacts` 改走网关；保存完整 `dept_ids` / `dept_names`，部门规则采用任一部门命中；入职日期使用网关 `hired_date`，缺失时不伪造创建日期。
- `leaveadmin/attendance_registration.py:23-27`：审批详情读取改走网关 `GET /approvals/{processInstanceId}`。
- `leaveadmin/database.py:54-56,776-812,870-876`：增加部门集合 JSON 元数据的兼容读写和任一部门命中筛选；保留旧单部门字段用于页面兼容，并保留旧数据回退。
- `leaveadmin/dingtalk_ops.py`：删除 `set_balance`、`push_balances_to_dingtalk` 及其余额推送路径。机器人 `send_notify` 保留。
- `leaveadmin/main.py:44,59-60,80-83`、`leaveadmin/scheduler.py`、`leaveadmin/templates/admin.html`：移除余额推送和离职扫描的路由、调度、执行及 UI 入口；启动时停用存量旧任务回调，避免数据库中已有 `scheduled_tasks` 行继续执行。
- `leaveadmin/contact_event_receiver.py:1-54`：新增 `POST /api/internal/contacts/user-left` 接收边界，独立 Bearer、corp 绑定、严格 DTO；当前合法请求返回 `501 not_connected`，不访问数据库、不删除人员，等待底座通知通道完成后再接线。
- `leaveadmin/windows_restore_leave_balance.py:1-191`：删除钉钉额度客户端、token/额度 payload、SSH 远程备份和钉钉写回；改为校验完整 SQLite 快照，默认预览，执行需要明确确认，覆盖前在同目录生成回退快照并原子替换。
- `scripts/windows_restore_gui.pyw:1-309`：GUI 文案和操作改为“LA 本地灾难恢复工具”；保留显式钉盘下载与 manifest 展示，恢复目标必须由用户选择，并提示先停止 LA 服务及数据库访问者。
- `docs/windows-local-restore.md`：记录本地恢复、回退和恢复后对账要求。
- `leaveadmin/local_backup_retention.py`、`scripts/retain_local_backups.py`、`scripts/run_dingpan_backup_cron.py`：保留钉盘备份，同时接入本地小时备份保留策略；云端 `keep` 与本地固定保留 24 份分开处理。

## 2. 残留扫描

源码扫描结果：

- `push_balances_to_dingtalk`：0 个实现残留。
- `set_balance`：0 个实现残留。
- `quota_update_url`：0 个残留。
- `quota_list_url`：0 个残留。
- `DingTalkQuotaClient`、`QUOTA_UPDATE_URL`、`TOKEN_URL`、`create_remote_backup_via_ssh`：0 个实现残留。
- `scan_departed_candidates`：0 个实现残留；测试仅保留 `assert not hasattr(...)` 的负向断言。

`docs/direct-call-inventory.md` 仍包含改造前盘点中的旧扫描文字，这是历史记录，不是运行代码；正文已增加更新说明并指向本报告。

## 3. 通讯录字段映射

网关端点：

- 部门：`GET /contacts/departments`。
- 分页人员：`GET /contacts/users?cursor=...&limit=200`。
- 单人详情：`GET /contacts/users/{userid}`。
- 审批详情：`GET /approvals/{processInstanceId}`。

字段映射为 `userid`、`name`、`title -> job_title`、`hired_date`、`dept_ids`、部门名称列表。`dept_ids` 和 `dept_names` 完整保存；`dept_id` / `dept_name` 只作为旧页面展示字段，规则判断使用完整列表并采用任一匹配。网关和底座镜像字段能够覆盖 LA 当前同步需要；没有把缺失 `hired_date` 替换成创建时间。

## 4. `set_balance` 处置

`set_balance` 仅服务钉钉额度推送，已删除。用户已废止“LA 挂掉后切到钉钉继续请假”的系统通道，因此不新增网关额度写入能力，也不保留通过改名规避扫描的旧 payload。若生产或其他未纳入本工作树的脚本仍调用旧函数，需要在部署前单独停用并检查日志；当前 LA 源码没有调用方。

## 5. 离职事件接收端

接口：`POST /api/internal/contacts/user-left`。

请求需要独立 Bearer，并绑定 `LEAVEADMIN_CONTACT_EVENTS_CORP_ID`；DTO 要求 `event_type=user_leave_org`、`event_id`、`corp_id`、`userid`、`occurred_at`，拒绝额外字段。未配置凭据时返回 503，凭据错误返回 401，corp 不匹配返回 403，格式错误返回 422，合法但尚未接线返回 501。当前不写数据库、不执行删除、不承诺幂等；底座通道完成并经过单独验证后，才能另行授权接线。

## 6. 实际验证

### 本次改造相关定向测试

命令：

```text
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml LEAVEADMIN_ENV_FILE=/tmp/leaveadmin-cutover-no-env LEAVEADMIN_AUTH_PASSWORD=test-only-cutover /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/test_gateway_contacts.py tests/test_contact_cutover_api.py tests/test_contact_sync_departed_candidates.py tests/test_windows_restore.py tests/test_dingpan_cron_runner.py tests/test_local_backup_retention.py -q
```

原文：

```text
........................................................................ [ 77%]
.....................                                   [100%]
93 passed, 17 subtests passed in 5.58s
```

Windows 本地恢复单独测试原文：`18 passed in 2.19s`。

离职扫描清理与通讯录定向测试原文：`13 passed in 0.82s`。

### 全量测试

命令：

```text
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml LEAVEADMIN_ENV_FILE=/tmp/leaveadmin-cutover-no-env LEAVEADMIN_AUTH_PASSWORD=test-only-cutover /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/ -q
```

原文结果：

```text
134 passed, 1 failed, 17 subtests passed in 7.37s
```

失败为 `tests/test_new_employee_balance_init.py:82`：测试要求 10 号以后入职员工的 `leave_balances` 行不存在，但实际现有实现写入 `(0.0,)`。已在改造前备份 `backups/direct-call-cutover-20261113-130345` 中单独运行同一测试，原文为 `1 failed in 0.41s`，因此确认该失败不是本次网关改接或入口清理引入。本轮未修改公休余额算法、表结构或断言，也没有为了变绿而放宽测试。

### 其他检查

- LA import 与 OpenAPI 路由检查通过：`IMPORT_OK; OPENAPI_POST_CONTACT_LEFT_ROUTE_OK; path_count=49`。
- `git diff --check` 退出码 0；Git 给出 LF/CRLF 转换提示，但没有 diff 错误。
- 未运行 Windows 桌面实机验证、真实钉盘验证、真实网关联调、生产恢复演练。
- 未提交、未部署、未连接真实钉钉或生产数据库。

## 7. 部署注意事项与遗留风险

1. 部署 LA 前配置网关 `GATEWAY_BASE_URL`、`GATEWAY_CLIENT_ID`、`GATEWAY_CLIENT_SECRET`，并确保网关调用方能力和 corp/app 授权匹配；不要把密钥写入仓库或报告。
2. 生产环境不要继续设置或依赖 `quota_list_url`、`quota_update_url` 等旧配置；余额不再写回钉钉。
3. 生产 `/etc/...` 中如仍有旧余额推送或离职扫描的 `scheduled_tasks` 行，部署启动时会停用旧任务；部署后应检查调度日志，确认没有旧入口继续执行。
4. `LEAVEADMIN_CONTACT_EVENTS_TOKEN` 和 `LEAVEADMIN_CONTACT_EVENTS_CORP_ID` 在底座事件通道未完成前保持未配置或保持接口关闭状态；当前 501 是有意设计。
5. 本地恢复必须先停止 LA 服务及所有数据库访问者；恢复是完整快照覆盖，不做合并。恢复点之后的离职、审批和余额变化必须恢复后人工对账。Windows 桌面实机和真实钉盘尚未验证。
6. 本次全量测试仍有一个既有余额测试失败，不能把全量结果表述为全绿；在上线前应由业务拥有者决定修正实现还是修正测试契约，并重新跑全量测试。

## 8. 需要复核的判断

- “钉钉余额写回通道彻底退役”已按用户裁决执行；如仍有外部未纳入本工作树的调用方，应由负责人确认停用窗口。
- 离职接口保持 `501 not_connected`，没有自动删人，符合当前底座事件通道尚未完成的约束。
- `dept_ids` / `dept_names` 的任一匹配和旧字段回退已覆盖定向测试；`six_day_dept_ids` 未修改。
- Windows 工具改为完整快照恢复，不能在运行库仍有连接时执行；真实桌面和生产恢复仍需专门演练。
