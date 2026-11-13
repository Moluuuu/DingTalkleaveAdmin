# DingTalkleaveAdmin - 企业公休余额管理后台

![](https://img.shields.io/badge/GPT%20Assisted-100%25-00a67d?logo=openai)
![](https://img.shields.io/badge/DeepSeek%20Assisted-100%25-00a67d)

基于 FastAPI + SQLite 的企业假期余额管理后台，支持余额个性化管理、网关通讯录同步、钉盘备份和 Windows 灾备恢复。

## 项目结构

```text
.
├── leaveadmin/                 # 应用源码包
│   ├── main.py                 # FastAPI 主服务
│   ├── database.py             # SQLite 数据层
│   ├── dingtalk_ops.py         # 网关通讯录同步、本地假期额度操作
│   ├── contact_event_receiver.py # 底座离职事件预留接收端（未接线）
│   ├── scheduler.py            # APScheduler 独立调度进程
│   ├── dingpan_backup.py       # 钉盘备份/校验/保留策略
│   ├── windows_restore_leave_balance.py  # 灾备恢复核心逻辑
│   └── templates/admin.html    # 单页管理后台
├── scripts/                    # 运维入口脚本，不混在源码根目录
│   ├── backup_db.sh
│   ├── run_dingpan_backup_cron.py
│   └── windows_restore_gui.pyw
├── tests/                      # pytest 测试
├── config.example.json
├── constants.example.yaml
├── dingpan_backup_config.example.json
├── .env.example
└── requirements.txt
```

## 功能

- 通过内部网关同步员工/部门通讯录，只增不减，完整部门集合用于规则匹配；历史离职候选保留人工审核
- 余额查询、扣减、退回、重置，全链路使用 ×100 单位：1 天 = 100，0.5 天 = 50
- `ref_id` 幂等，防止同一审批单重复扣减或重复退回
- 月初额度发放、下月公休预占、特殊部门年度额度
- 自管定时任务，后台 UI 增删改，无需 SSH 改 crontab
- 钉钉余额推送及离职缺席扫描已废止；离职改由底座事件驱动（当前仅预留接口，未接线）
- 钉盘 24 小时滚动备份
- Windows 紧急恢复工具，默认 dry-run，真实覆盖需显式确认

## 数据权威说明

`leave_balances` 是唯一权威余额表。余额写入只落本地 SQLite，不再定时向钉钉推送镜像，也不提供 `/api/push-dingtalk`。

启动时参数化更新旧 `scheduled_tasks` 的 `push_dingtalk` / `departed_scan` 记录为禁用，不删任务或历史数据。新建、编辑、启用与手动执行拒绝这两类任务；调度器过滤旧记录，并忽略已缓存的旧回调。旧扫描与自动确认开关的 API/UI 均已移除；历史候选仍可人工查看、确认或忽略。

## 环境要求

- Python 3.10+
- SQLite3
- 钉钉开放平台应用，需要通讯录、假期管理、钉盘等相应权限

## 快速启动

以下用于本地开发。现有生产实例的发布请使用 [部署适配说明](deploy/README.md) 和 `requirements-production.txt`，不要覆盖生产配置或直接安装开发依赖。密码必须填写有效值，`change-me` 和空值会阻止启动。

```bash
git clone https://github.com/Moluuuu/DingTalkleaveAdmin.git
cd DingTalkleaveAdmin

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp config.example.json config.json
cp constants.example.yaml constants.yaml
cp dingpan_backup_config.example.json dingpan_backup_config.json
cp .env.example .env
```

编辑 `config.json`、`constants.yaml`、`dingpan_backup_config.json` 和 `.env` 后启动：

```bash
# API 服务
python -m uvicorn leaveadmin.main:app --host 0.0.0.0 --port 18001

# 另开一个进程启动调度器
python -m leaveadmin.scheduler
```

## 配置

### `.env`

```bash
LEAVEADMIN_AUTH_PASSWORD=change-me

# 可选：运行目录和配置路径。部署到 /opt/leaveadmin 时建议显式设置。
LEAVEADMIN_HOME=/opt/leaveadmin
LEAVEADMIN_DB_PATH=/opt/leaveadmin/admin.db
LEAVEADMIN_CONFIG=/opt/leaveadmin/config.json
LEAVEADMIN_CONSTANTS=/opt/leaveadmin/constants.yaml

# 可选：钉钉机器人通知。为空则不推送。
DINGTALK_NOTIFY_USERID=
DINGTALK_ROBOT_CODE=

# 可选：灾备恢复默认值。也可以在 GUI/CLI 中手动填写。
DINGTALK_LEAVE_CODE=
DINGTALK_OP_USERID=

# 假勤取证/登记与销假返还的专用凭据（空值 = 拒绝全部请求，fail-closed）
LEAVEADMIN_ATTENDANCE_AUTH=
LEAVEADMIN_ATTENDANCE_CORP_ID=
LEAVEADMIN_ATTENDANCE_PROCESS_CODE=
LEAVEADMIN_ATTENDANCE_USERIDS=
LEAVEADMIN_ATTENDANCE_INSTANCE_ID=
LEAVEADMIN_CANCELLATION_AUTH=
LEAVEADMIN_CANCELLATION_USERIDS=
```

> 这 7 项为空时不会"放行"，而是**拒绝全部**请求。逐项语义、以及它与 EI 侧
> `ATTENDANCE_SOURCE_USERIDS`（空 = 全员走网关）的反向差异，见 [`docs/env-security-vars.md`](docs/env-security-vars.md)。

### `config.json`

```json
{
  "appKey": "钉钉应用 AppKey",
  "appSecret": "钉钉应用 AppSecret"
}
```

### `constants.yaml`

```yaml
leave_code: "YOUR_DINGTALK_LEAVE_CODE"
quota_rules:
  normal:
    hourly: 5
    six_day: 6
    other: 4
    me: 8
```

## 常用入口

```bash
# API 服务
python -m uvicorn leaveadmin.main:app --host 0.0.0.0 --port 18001

# 调度器
python -m leaveadmin.scheduler

# 钉盘备份 runner
python scripts/run_dingpan_backup_cron.py

# Windows GUI 恢复工具
python scripts/windows_restore_gui.pyw
```

## API 概览

| 接口 | 方法 | 说明 |
|---|---|---|
| `/api/leave/check` | GET | 余额校验，支持 `leave_start_date` 跨月 |
| `/api/leave/deduct` | POST | 余额扣减，当前月直接扣，下月写预占 |
| `/api/leave/refund` | POST | 余额退回 |
| `/api/leave/reset` | POST | 月初重置，绝对值 |
| `/api/leave/all` | GET | 全员余额查询 |
| `/api/future-reservations` | GET | 下月预占查询 |
| `/api/apply-future-reservations` | POST | 月初应用预占扣减 |
| `/api/internal/contacts/user-left` | POST | 预留底座离职事件接收，独立鉴权；合法请求仍返回 501 |
| `/api/employees` | GET | 员工列表 |
| `/api/sync` | POST | 触发通讯录同步 |

除 `/`、`/api/auth` 及精确的 `/api/internal/contacts/user-left` 外，API 需要 `X-Auth` header，值为 `LEAVEADMIN_AUTH_PASSWORD`。事件接口使用下述独立鉴权，其他内部 API 及该路径的尾斜杠变体仍受 `X-Auth` 保护。

### 通讯录网关与离职事件（尚未接线）

通讯录同步使用内部网关 `GET /contacts/departments` 与 `GET /contacts/users`，通过 `GATEWAY_BASE_URL`、`GATEWAY_CLIENT_ID`、`GATEWAY_CLIENT_SECRET` 配置 HMAC 鉴权（均由部署环境提供；示例只留空值）。网关不得回退为直调钉钉。员工的 `dept_ids` / `dept_names` 集合存于 `employees.dept_ids_json` / `dept_names_json`；原单部门字段仅用于兼容展示。旧行空集合读回时回退原单部门，不改变 `leave_balances` 或假种。

`POST /api/internal/contacts/user-left` 仅是未激活的接收边界，不是可删除员工的服务：

- 环境变量 `LEAVEADMIN_CONTACT_EVENTS_TOKEN`、`LEAVEADMIN_CONTACT_EVENTS_CORP_ID` 默认留空；任一缺失返回 HTTP 503。
- 使用专用 `Authorization: Bearer <service-token>`，恒时比较；不接受管理口令 `X-Auth` 代替。缺失或错误凭据返回 HTTP 401。
- JSON 必须且只能包含 `event_type`（仅 `user_leave_org`）、`event_id`、`corp_id`、`userid`、`occurred_at`。三个 ID 为无空白字符串（1–256 字符）；`occurred_at` 为含时区的 RFC3339 时间字符串，例如 `2026-11-13T13:00:00+08:00`。无效字段返回 HTTP 422，错误不回显人员报文。
- `corp_id` 必须绑定配置企业，否则 HTTP 403；已认证且合法的请求一律 HTTP 501，`{"detail":"not_connected"}`，不持久化事件、不删人、不屏蔽、不改余额，不返回假成功。
- 后续须由底座明确接线、补持久幂等与投递确认，并定稿真实删除语义及历史审计/余额处理，才能开放业务效果。当前不得让底座将此 501 当作已消费成功。

## 测试

```bash
python -m pytest tests -q
```

测试使用临时 SQLite 数据库和 fake client，不连接生产环境。

## 安全说明

- 不提交 `admin.db`、日志、备份包或真实配置文件
- `config.json`、`constants.yaml`、`dingpan_backup_config.json`、`.env` 均在 `.gitignore` 中
- 公开仓库只保留 example 配置和占位符
- 管理后台密码、通知接收人、灾备恢复 leave code / operator userid 均通过环境变量或运行时输入提供

## AI 协作声明

本项目由 GPT 和 DeepSeek 协作整理发布。

- GPT：系统架构设计、余额权威翻转、未来月份预占、员工余额初始化、验收与发布整改
- DeepSeek：脱敏发布包初版构建、README 初稿、GitHub 仓库部署

---

公休不公休的，代码说了算。
