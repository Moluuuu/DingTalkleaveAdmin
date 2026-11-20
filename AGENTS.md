# DingTalkleaveAdmin — 工作区入口

> 本文件由 harness 自动加载。**完整规则见同目录 [`AGENT.md`](AGENT.md)，动手前必须读完。**

---

## 这是什么

**休假额度账本 + 审批执行者**（SQLite）。

它只管账：存额度、加、减、支持人工干预。**所有休假规则都在 EI，不在 LA。**

---

## 三分钟上手

| 事情 | 位置 |
|---|---|
| 代码 | `D:/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin`（本目录） |
| 生产 | `/opt/leaveadmin/current`（软链到 `releases/increment-<sha>-<时间戳>`） |
| **数据库** | `/opt/yida/leaveAdmin/admin.db`（**不在 release 目录里**） |
| 服务 | `leaveadmin`（web）、`leaveadmin-scheduler`（定时任务） |
| 环境变量 | `/etc/leaveadmin/leaveadmin.env` |
| 日志 | `journalctl -u leaveadmin` / `-u leaveadmin-scheduler` |

**跑测试**：

```bash
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -u postgres \
  --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- \
  env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml \
  /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/ -q --no-header -p no:cacheprovider
```

**已知唯一失败**：`tests/test_new_employee_balance_init.py::test_init_employee_on_or_after_10th_gets_zero` —— 这是**预期内的**，见 `AGENT.md` §6。

---

## 铁律（违反即回退你的改动）

1. **不提交、不部署、不碰生产**
   授权必须点名：**① 哪些文件 ② 哪些服务 ③ 哪些配置项 ④ 哪些动作**。不类推。

2. **不删除**
   `rm` / `DROP` / `TRUNCATE` / `git clean` 一律禁止。SQLite 只许 `sqlite3 -readonly` + `SELECT` / `PRAGMA table_info`。

3. **绝不覆盖 `quota_rules` 的特殊月值**
   生产的值是**用户手工调的**（`hourly=24`、`me=36`、`other=20`、`six_day=28`）。任何迁移/种子必须 `INSERT OR IGNORE`，**不许覆盖**。

4. **任何 `leave_balances` 读写都必须带 `kind`**
   多假种后主键是 `(userid, period, kind)`。漏 `kind` 会在公休和年假之间静默串账。

5. **证据优先**
   贴 `N passed` 原文。**跳过 ≠ 通过**。

---

## 本项目的坑（先看再动手）

| 坑 | 说明 |
|---|---|
| **数据库不在 release 里** | 代码在 `/opt/leaveadmin/current`，数据在 `/opt/yida/leaveAdmin/admin.db`。**回滚软链救不了结构已迁移的库** |
| **`-wal` / `-shm` 不能手删** | 未 checkpoint 的提交会丢。要用 `fuser` 检查 + `PRAGMA wal_checkpoint(TRUNCATE)` |
| **`scripts/` 必须随 release 部署** | `scheduler.py` 和 `main.py` 硬编码 `scripts/run_dingpan_backup_cron.py`，漏了它会每天报错 |
| **`GATEWAY_*` 三件套必须有** | 缺了 `sync_contacts` 会报 `gateway_not_configured` |
| **双重 `GATEWAY_*`** | EI 的在 `service.env`/`leave.env`，LA 的在 `leaveadmin.env`，**检查有没有重复 key** |
| **unit 比对** | Windows 检出 CRLF，比 sha256 前必须 `tr -d '\r'` |

---

## 当前状态（2026-11-20）

- 分支 `main`，HEAD **`0cc51d0`**，工作区干净
- 测试：**1 failed（已知）+ 209 passed + 31 subtests**
- 生产 `leaveadmin` / `leaveadmin-scheduler` 均 active / enabled
- 数据库已迁移到多假种 schema（`leave_balances` 主键含 `kind`）
