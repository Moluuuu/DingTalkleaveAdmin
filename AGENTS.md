# DingTalkleaveAdmin

> 执行纪律见同目录 [`AGENT.md`](AGENT.md)（四个项目统一，本文件不重复）。
> **本文件只写项目细节：这个系统是什么、怎么跑、哪些红线碰了会出事。**

---

## 这是什么

**休假额度账本 + 审批执行者**（SQLite）。只管账：存额度、加、减、支持人工干预。

**所有休假规则都在 EI，不在 LA。** LA 不判断该不该批、特殊期是哪几个月、跨月能不能撤、半天怎么算 —— 它只接收「扣多少/退多少」并记账。

> 用户原话：「所有假种的额度都归 LA 管，EI 只负责业务」；「公休特殊，别动它」。

---

## 三分钟上手

| 事情 | 位置 |
|---|---|
| 代码 | `D:/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin`（本目录） |
| 生产 | `/opt/leaveadmin/current` → `releases/increment-<sha>-<时间戳>` |
| **数据库** | `/opt/yida/leaveAdmin/admin.db`（**不在 release 目录里**） |
| 服务 | `leaveadmin`（web）、`leaveadmin-scheduler`（定时任务） |
| 环境变量 | `/etc/leaveadmin/leaveadmin.env` |
| 日志 | `journalctl -u leaveadmin` / `-u leaveadmin-scheduler` |

```bash
# 测试（期望：1 failed 已知 + 209 passed + 31 subtests）
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -u postgres \
  --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- \
  env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml \
  /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/ -q --no-header -p no:cacheprovider
```

**已知唯一失败**：`tests/test_new_employee_balance_init.py::test_init_employee_on_or_after_10th_gets_zero`。
零额度行**应当**创建（有行=已建档，无行=未建档），是测试期望过时，**不要改代码迁就它**。其它任何新失败都是真问题。

---

## 本项目的红线

| 红线 | 违反会发生什么 |
|---|---|
| **绝不覆盖 `quota_rules` 特殊月值** | 生产值是用户手工调的（`hourly=24`、`me=36`、`other=20`、`six_day=28`）。迁移/种子必须 `INSERT OR IGNORE`，覆盖即改错全公司额度 |
| **`leave_balances` 读写必须带 `kind`** | 多假种后主键是 `(userid, period, kind)`。漏 `kind` 会在公休和年假间**静默串账**，不报错 |
| **SQLite 只许 `-readonly`** | 只允许 `SELECT` 与 `PRAGMA table_info`。任何写语句必须写进报告由主线程执行 |
| **`-wal` / `-shm` 不能手删** | 未 checkpoint 的提交会丢。要用 `fuser` 检查 + `PRAGMA wal_checkpoint(TRUNCATE)` |

---

## 本项目的坑

| 坑 | 说明 |
|---|---|
| **数据库与代码分离** | 代码回滚只需切软链；但**结构已迁移的库无法用旧代码运行** —— 那种情况必须停两个服务并恢复配套备份 |
| **`scripts/` 必须随 release 部署** | `scheduler.py` 与 `main.py` 硬编码 `scripts/run_dingpan_backup_cron.py`，漏了每天报错 |
| **`GATEWAY_*` 三件套必须有** | `GATEWAY_BASE_URL`/`CLIENT_ID`/`CLIENT_SECRET`，缺了 `sync_contacts` 报 `gateway_not_configured` |
| **双重 `GATEWAY_*`** | EI 的在 `/etc/employee-identity/`，LA 的在 `/etc/leaveadmin/`。检查有没有重复 key |
| **迁移窗口** | 避开每月 1 日 01:45（`monthly_assign`）、02:23（`apply_future_reservations`），每天 00:51（`sync_contacts`） |
| **unit 比对** | Windows 检出 CRLF，比 sha256 前必须 `tr -d '\r'` |

---

## 当前状态（2026-11-20）

- 分支 `main`，工作区干净
- 测试：**1 failed（已知）+ 209 passed + 31 subtests**
- 生产 `leaveadmin` / `leaveadmin-scheduler` 均 `active` + `enabled`
- 数据库已迁移到多假种 schema（`leave_balances` 主键含 `kind`）
- 数据规模参考（2026-11-13 迁移时）：`leave_balances` 5939 行、`balance_transactions` 24538 行、`quota_logs` 7455 行、`quota_rules` 8 行

<!-- TRELLIS:START -->
## Trellis

本项目由 Trellis 管理。工作知识在 `.trellis/`：

- `.trellis/workflow.md` —— 开发阶段、何时创建任务、技能路由
- `.trellis/spec/` —— 按包/层划分的编码规范（写某一层的代码前先读）
- `.trellis/workspace/` —— 每个开发者的日志与会话轨迹
- `.trellis/tasks/` —— 活跃与归档任务（PRD、调研、jsonl 上下文）

如果本平台有 Trellis 命令（`/trellis-start`、`/trellis-continue`、`/trellis-finish-work`），优先使用命令而不是手工步骤。
非 Pi 平台的辅助资产可能在 `.agents/skills/`。

由 Trellis 管理。本块之外的编辑会被保留；本块之内的内容在将来 `trellis update` 时可能被覆盖。
<!-- TRELLIS:END -->
