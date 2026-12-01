# Database Guidelines

> Database patterns and conventions for this project.

---

## Overview

<!--
Document your project's database conventions here.

Questions to answer:
- What ORM/query library do you use?
- How are migrations managed?
- What are the naming conventions for tables/columns?
- How do you handle transactions?
-->

(To be filled by the team)

---

## Query Patterns

<!-- How should queries be written? Batch operations? -->

(To be filled by the team)

---

## Migrations

<!-- How to create and run migrations -->

(To be filled by the team)

---

## Naming Conventions

<!-- Table names, column names, index names -->

(To be filled by the team)

---

## Common Mistakes

<!-- Database-related mistakes your team has made -->

(To be filled by the team)


## 骑手部入职公休初始化

- `contact_event_store` 只为带 `foundation_received_at` 的可信 `user_add_org` 传入 `entry_date`：优先取本次 `entry_hired_date`，否则取同事件接收时间的 `Asia/Shanghai` 日期，不回写档案。普通变更、定时同步和旧格式通知不得进入骑手入职专属分支。
- `init_employee_balance(..., db=db, entry_date=...)` 仅对符合原有资格且部门名称集合精确包含 `骑手部` 的员工，在当期 `public` 缺行时插入 `9900`（99 天）；档案是否已存在不影响补缺。已有 `public` 行（包括 0）不覆盖，其他假种和部门不变。
- 仅成功插入后把 `employees.current_balance` 更新为 99；入职回执、余额和镜像共用事务。不要调用年度重置来实现入职发放。回归测试断言新档、有档缺行、已有零/非零行及重复事件。

## 年假后台年度覆盖导入

1. **范围**：`/annual` 仅管理年假，不走 EI 扣返，不写公休镜像；旧公休还原拒绝整个非公休或混合快照批次。
2. **接口**：`/api/admin/annual` 下 `GET /people|/logs|/snapshots|/template`、`POST /preview|/commit`、`GET /commit-status`；涉及账本的请求用 `year=YYYY`，服务端固定 `kind=annual`。
3. **契约**：沿用 LA 管理鉴权；`LEAVEADMIN_ANNUAL_PREVIEW_SECRET` 必须是独立服务端材料。上传为原始 XLSX，余额单位为天、账本为天×100；提交以 `X-Annual-Preview` 绑定原文件与目标年度，跳过未匹配行须明确带 `X-Annual-Continue: true`。
4. **分流**：仅明确 `annual_preview_expired` / `annual_preview_stale` 才丢弃预览。未知冲突、收据异常或凭证不一致保留原预览和离页保护，使用原凭证只读核对。`not_confirmed` 不代表提交失败。
5. **账务**：预览不写入；确认事务内覆盖匹配人员，漏列的同年度已有年假余额清零，不给未建账人员新增行。余额、前值和日志原子提交；重复确认不生成新批次。
6. **验证**：隔离库覆盖未授权、作废、继续、重复/陈旧确认、同年清零、其他年及公休不变、故障回滚；浏览器核对异常分流和离页保护。
7. **反例**：不要把任意 HTTP 409 当成可重开新批；必须先区分是否可能存在已提交的原批次。

- 年假人员页对缺少账行和实际零余额统一显示 0 天；刷新以服务端北京时间当前账期为准。账期为 3 月 1 日至次年 2 月末，以起始年 `YYYY` 为内部键；首版历史批次保留原口径。
- `GET /period` 返回当前账期，`POST /adjust` 仅接受当期启用人员、非空原因且仅「设为」允许零。调整先查原回执，再核当前期和全部人员，余额、快照、流水原子写入。`POST /rollback` 按原批次、原账期恢复；重复回滚不再次写账，有后续写入或无法核对时整批拒绝。
- 下载模板首表保留 `userid`、`余额(天)` 两列，userid 以文本保留前导零；填写说明放表头批注，不在输入区预置示例数据。
