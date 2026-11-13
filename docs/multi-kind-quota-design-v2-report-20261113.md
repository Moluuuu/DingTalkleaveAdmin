---
任务：完成 LA 多假种额度设计稿 v2（仅写设计）
状态：完成
完成时间：2026-11-13 14:39
工作目录：D:/workSpace/pi-def-workSpace/dingTalk/DingTalkleaveAdmin
改动文件：
  - docs/multi-kind-quota-design-v2.md
  - docs/multi-kind-quota-design-v2-report-20261113.md
测试结果：未执行（文档任务；已核查九节结构及关键需求项）
阻塞/待决：
  - 待确认 Excel 额度单位、整批覆盖范围与重复 userid 策略。
  - 待确认旧年假批次数据及在途申请切换、跨年申请归属。
  - 待确认离职时未来预占/在途申请处理，以及 annual-dept-reset 旧任务语义。
  - 待确认人工 operator 身份来源；另需决定公休结转/预占是否本轮继续留在 LA。
---

结论：v2 九节设计稿已落盘；旧稿保留，未修改代码或执行数据库、生产操作。
关键设计：LA 余额表按 `(userid, period, kind)` 隔离，存量全部归 `public`；annual 按年存 x100 余额、整批校验后覆盖；维护开关由休假服务持久化并在后端拦截新申请；Foundation 通过离职事件下游通知 LA；公休余额需逐用户、逐期间对账。
验证：新稿 235 行；九节结构和关键需求项检查齐全。测试未执行。
