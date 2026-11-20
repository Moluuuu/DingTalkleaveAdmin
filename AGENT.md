# DingTalkleaveAdmin — 完整规则书

> `AGENTS.md` 是速查；本文件是动手前必读的全文。**本文件只能由 leader 修改。**

---

## 1. 职责与边界

### 做什么

休假**额度账本**与审批执行：

- 存每个人的额度（按假种、按期间）
- 加（月度发放、结转、手工调整）、减（扣款）、退（撤销返还）
- 记录流水（`balance_transactions`）、快照（`balance_snapshots`）、操作日志（`quota_logs`）
- 定时任务（月度发放、未来预占应用、通讯录同步、钉盘备份等）

### 不做什么

**所有休假规则都在 EI，不在 LA。** LA 不判断：

- 该不该批
- 特殊期是哪几个月
- 跨月能不能撤
- 半天怎么算

LA 只接收「扣多少 / 退多少」的指令并记账。

> 用户原话：「所有假种的额度都归 LA 管，EI 只负责业务」；「公休特殊，别动它」。

---

## 2. 代码结构

| 文件 | 职责 |
|---|---|
| `leaveadmin/main.py` | FastAPI 入口与全部路由 |
| `leaveadmin/database.py` | 账本核心（读写、快照、回滚） |
| `leaveadmin/dingtalk_ops.py` | 余额初始化、结转、月度发放 |
| `leaveadmin/scheduler.py` | 定时任务调度 |
| `leaveadmin/contact_event_store.py` | 联系人事件幂等存储 |
| `leaveadmin/gateway_client.py` | 调 gateway 取通讯录 |
| `leaveadmin/dingpan_backup.py` | 钉盘备份与 manifest |
| `scripts/multi_kind_migration_runner.py` | 多假种迁移执行器（**生产禁止使用**，仅供演练） |
| `scripts/run_dingpan_backup_cron.py` | **scheduler 硬编码依赖，必须随 release 部署** |
| `deploy/leaveadmin.service` / `leaveadmin-scheduler.service` | systemd 单元 |
| `constants.yaml` | 首次种子（**表非空后即失效**） |

---

## 3. 部署与运行（2026-11-20 生产实测）

| 项 | 值 |
|---|---|
| 生产路径 | `/opt/leaveadmin/current` → `releases/increment-<sha>-<时间戳>` |
| **数据库** | `/opt/yida/leaveAdmin/admin.db`（**不在 release 目录内**） |
| 服务 | `leaveadmin`、`leaveadmin-scheduler`（均 active / enabled） |
| 环境变量 | `/etc/leaveadmin/leaveadmin.env` |

### 部署要点

1. **必须包含 `scripts/`** —— 漏了会导致 `dingpan_backup` 每天失败
2. **必须包含 `GATEWAY_BASE_URL` / `GATEWAY_CLIENT_ID` / `GATEWAY_CLIENT_SECRET`** —— 缺了 `sync_contacts` 报 `gateway_not_configured`
3. **检查 `GATEWAY_*` 有没有重复 key** —— EI 的在 `/etc/employee-identity/`，LA 的在 `/etc/leaveadmin/`
4. **回滚限制**：代码回滚只需把 `current` 指回旧 release；但**结构已迁移的库无法用旧代码运行** —— 那种情况必须停两个服务并恢复配套备份

### 数据安全网

- 钉盘每小时备份（`dingpan_backup`，每小时 :07）
- **最坏丢 1 小时数据**，可恢复
- `push_balances_to_dingtalk` 已删除，钉钉侧余额镜像是历史包袱

---

## 4. 数据库与规则

### 表结构要点

- `leave_balances` 主键 **`(userid, period, kind)`**，`kind IN ('public','annual')`，`period` 公休是 `YYYY-MM`、年假是 `YYYY`
- `quota_rules` 主键 `(month_type, category, kind)`
- `balance_transactions` / `quota_logs` / `balance_snapshots` 各有 `kind`

### 生产真实值（**不得覆盖**）

| `month_type` | hourly | me | other | six_day |
|---|---|---|---|---|
| normal | 5 | 8 | 4 | 6 |
| **special** | **24** | **36** | **20** | **28** |

特殊月的值是**用户 2026-11-05 手工调的**，`constants.yaml` 里的是旧种子。迁移/种子一律 `INSERT OR IGNORE`。

### 特殊期业务规则（用户拍板）

- 特殊月 = **11、12、1、2**
- 是**一个共享池**，不分月归属
- 期内不创建未来预占，直接扣当月
- 期内跨月撤销，退款落到**池子的当前月行**

---

## 5. 测试

```bash
MSYS_NO_PATHCONV=1 wsl.exe -d Ubuntu-24.04 -u postgres \
  --cd /mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin -- \
  env LEAVEADMIN_CONSTANTS=/mnt/d/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin/constants.yaml \
  /opt/leave-foundation-verify-venv/bin/python -B -m pytest tests/ -q --no-header -p no:cacheprovider
```

- `LEAVEADMIN_CONSTANTS` **必须有**（`constants.yaml` 被 gitignore）
- `-p no:cacheprovider` 避免污染工作区
- Windows 的 python 缺 pytest，必须走 WSL

---

## 6. 已知的「预期失败」

```
tests/test_new_employee_balance_init.py::test_init_employee_on_or_after_10th_gets_zero
```

**这是已知且被接受的失败**：零额度行应当创建（有行 = 已建档，无行 = 未建档）。测试期望过时，**不要去改代码迁就它**。

其它任何新失败都是真问题。

---

## 7. 已知坑（都是真踩过的）

| 坑 | 事实 |
|---|---|
| **数据库与代码分离** | 迁移后旧代码跑不了新库，回滚软链无效 |
| **`-wal` / `-shm`** | 不能手删；用 `fuser` 检查 + `PRAGMA wal_checkpoint(TRUNCATE)` |
| **`scripts/` 必需** | `scheduler.py:25`、`main.py:48` 硬编码路径 |
| **`kind` 遗漏会静默串账** | 4 处无 `kind` 的 UPDATE 曾同时改公休和年假 |
| **`needs_hourly_initialization`** | 曾因只按 `userid+period` 过滤，被年假行误判 |
| **结转查询** | 曾用字符串范围扫 `period`，把年假行 `'2026'` 卷进公休 |
| **unit 比对** | Windows CRLF，先 `tr -d '\r'` |

---

## 8. 定时任务（生产实况）

| 任务 | 频率 |
|---|---|
| `cleanup_snapshots` | 每小时 :00 |
| `dingpan_backup` | 每小时 :07 |
| `sync_contacts` | 每天 00:51 |
| `monthly_assign` | 每月 1 日 01:45 |
| `apply_future_reservations` | 每月 1 日 02:23 |
| `annual_dept_reset` | 3 月 1 日 02:00 |
| `dept_adjust` | 8 月 1 日 05:00 |
| `departed_scan` | 每天 20:34（代码已退役，行可能仍在） |

**迁移窗口必须避开**每月 1 日的 01:45 和 02:23，以及每天 00:51。

---

## 9. 离职处理（用户决定）

`user_leave_org` 事件到达后，删除该人在 `employees`、`leave_balances`、`balance_transactions`、`quota_logs`、`balance_snapshots` 的行。

- **不做** `is_disabled` 标记
- **不保留**审计痕迹
- 未来的预占留着，让在途单据走完
- 重新入职就重建

---

## 10. 生产连接

公网 SSH 优先，超时/拒绝/握手前断开时**自动改走 Tailscale 一次**。严格主机密钥校验，**不匹配就停**，禁止关闭校验或覆盖 `known_hosts`。

凭据索引：`C:/Users/admin/.credentials/leaveadmin-ssh.env`（只读引用，不得外传、不得写入仓库）。
