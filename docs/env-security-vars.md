# 假勤取证 / 销假返还 的服务凭据配置

本文覆盖 7 个**安全相关**环境变量。它们此前未出现在 `.env.example` 或任何部署文档中，属于最容易漏配、且漏配后**表现为"取不到数据"而不是"配置错误"**的一组。

> 结论先行：这 7 项全部是 **fail-closed**——空值不会放行，而是**拒绝全部请求**。
> 唯一例外是 `LEAVEADMIN_ATTENDANCE_INSTANCE_ID`（旧试点兼容，可留空，见 §2）。

代码位置：`leaveadmin/main.py`、`leaveadmin/attendance_registration.py`。
本文不包含任何真实值，占位符统一写成 `<...>`。

---

## 1. 变量与空值语义

### 1.1 假勤取证 / 登记（受信 Worker → LA）

| 变量 | 用途 | 空值后果 | 校验点 |
| --- | --- | --- | --- |
| `LEAVEADMIN_ATTENDANCE_AUTH` | 独立服务凭据，请求头 `X-Attendance-Auth`。**必须不同于** `LEAVEADMIN_AUTH_PASSWORD` | 403 `登记服务凭据无效` | `main.py` `require_attendance_credential` |
| `LEAVEADMIN_ATTENDANCE_CORP_ID` | 允许处理的企业 corpId，须与 Stream 事件 `corp_id` 完全一致 | 403 `审批不在当前授权处理范围` | `attendance_registration.py` `require_attendance_scope` |
| `LEAVEADMIN_ATTENDANCE_PROCESS_CODE` | 允许处理的审批模板 code，须与事件 `processCode` 完全一致 | 同上 403 | 同上 |
| `LEAVEADMIN_ATTENDANCE_USERIDS` | 允许处理的休假人 userid 白名单，逗号分隔 | 同上 403；**空 = 全部拒绝** | 同上 + `require_scoped_person` |
| `LEAVEADMIN_ATTENDANCE_INSTANCE_ID` | 旧试点实例 id，命中时**跳过**上面三项范围校验 | 可留空；留空 = 不启用兼容 | 同上 |

### 1.2 销假返还（EI → LA `/api/leave/refund-cancelled`）

| 变量 | 用途 | 空值后果 |
| --- | --- | --- |
| `LEAVEADMIN_CANCELLATION_AUTH` | 专用凭据，请求头 `X-Cancellation-Auth`。**必须不同于** `LEAVEADMIN_AUTH_PASSWORD` | 403 `销假返还服务凭据无效` |
| `LEAVEADMIN_CANCELLATION_USERIDS` | 允许销假返还的 userid 白名单，逗号分隔 | 403 `不在销假返还范围`。空值时白名单为 `['']`，**任何 userid 都不匹配** |

---

## 2. 与 EI 侧 `ATTENDANCE_SOURCE_USERIDS` 的语义差异（最容易配错）

两边都有"USERIDS"，含义**相反**：

| 变量 | 归属 | 空值语义 |
| --- | --- | --- |
| `ATTENDANCE_SOURCE_USERIDS` | EI（identity-worker）`leave_startup.py` | **空 = 全员走网关**（启动时打 WARNING，不是错误） |
| `LEAVEADMIN_ATTENDANCE_USERIDS` | LA（本仓库） | **空 = 全部拒绝**（fail-closed） |

还有一处容易混：`LEAVEADMIN_ATTENDANCE_INSTANCE_ID` 命中时会**跳过**模板/人员校验，是为历史试点保留的旁路；新部署不要配它，否则范围校验形同失效。

---

## 3. 正确配置形态（占位符）

```bash
# 假勤取证/登记
LEAVEADMIN_ATTENDANCE_AUTH=<attendance_service_secret>
LEAVEADMIN_ATTENDANCE_CORP_ID=<corp_id>
LEAVEADMIN_ATTENDANCE_PROCESS_CODE=<public_leave_process_code>
LEAVEADMIN_ATTENDANCE_USERIDS=<userid_a>,<userid_b>
# 旧试点兼容，保持空
LEAVEADMIN_ATTENDANCE_INSTANCE_ID=

# 销假返还
LEAVEADMIN_CANCELLATION_AUTH=<cancellation_service_secret>
LEAVEADMIN_CANCELLATION_USERIDS=<userid_a>,<userid_b>
```

要求：

1. 两个 `*_AUTH` 都必须与 `LEAVEADMIN_AUTH_PASSWORD` **不同**，代码会显式拒绝相同值。
2. 两个白名单必须**同时**包含：真实发起取证的 Worker 所覆盖的人员，以及允许销假返还的人员。名单不一致会导致"提交成功、撤销失败"。
3. 名单改动后要同步核对 EI 侧 `EMPLOYEE_LEAVE_ADMIN_AUTH` / `EMPLOYEE_CANCEL_ADMIN_AUTH` 是否指向同一套凭据。

---

## 4. 常见误配与现象

| 误配 | 现象 | 排查入口 |
| --- | --- | --- |
| 只配了 `LEAVEADMIN_AUTH_PASSWORD`，7 项全空 | 审批能收到、事件能入队，但取证一律 403；日志是"审批不在当前授权处理范围" | `journalctl -u leaveadmin` |
| `*_AUTH` 与管理员口令相同 | 403 `凭据无效`（代码显式判等拒绝） | 同上 |
| 白名单只加了申请人、漏了 Worker 覆盖范围 | 部分人取证成功、部分人 403 | 比对事件 `originatorUserid` |
| 把 EI 的 `ATTENDANCE_SOURCE_USERIDS` 当成本仓库变量 | 配了没效果；LA 仍全拒绝 | 两变量不同仓 |

---

## 5. 只读核对建议

核对时**不要打印变量值**，只看是否非空：

```bash
systemctl show leaveadmin -p EnvironmentFiles
sudo -n grep -c '^LEAVEADMIN_ATTENDANCE_AUTH=.\+' /etc/leaveadmin/env   # 只输出计数
```

等价做法：在服务侧打印
`for v in LEAVEADMIN_ATTENDANCE_AUTH LEAVEADMIN_ATTENDANCE_CORP_ID LEAVEADMIN_ATTENDANCE_PROCESS_CODE LEAVEADMIN_ATTENDANCE_USERIDS LEAVEADMIN_CANCELLATION_AUTH LEAVEADMIN_CANCELLATION_USERIDS; do test -n "${!v}" && echo "$v=set" || echo "$v=EMPTY"; done`

---

## 6. 与代码的一致性

| 变量 | 代码位置 | 校验方式 |
| --- | --- | --- |
| `LEAVEADMIN_ATTENDANCE_AUTH` | `leaveadmin/main.py` | `hmac.compare_digest`，空值与等于管理员口令都拒绝 |
| `LEAVEADMIN_ATTENDANCE_CORP_ID` / `_PROCESS_CODE` / `_USERIDS` / `_INSTANCE_ID` | `leaveadmin/attendance_registration.py` | 缺任一（除 INSTANCE_ID）→ `PermissionError` |
| `LEAVEADMIN_CANCELLATION_AUTH` / `_USERIDS` | `leaveadmin/main.py` | `hmac.compare_digest` + 名单成员判断 |

若代码变更导致语义变化，应同步更新本文与 `.env.example`；本文不替代代码。
