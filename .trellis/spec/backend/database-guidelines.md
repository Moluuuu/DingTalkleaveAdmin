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
