# 本地小时备份：保留最新 24 份

`leaveadmin/local_backup_retention.py` 与独立入口 `scripts/retain_local_backups.py` 仅处理调用方指定目录的直接子项。两者只依赖 Python 标准库，不读取应用配置、凭据或环境文件，不导入钉钉客户端，不执行备份、上传、恢复、通知。

定时入口 `scripts/run_dingpan_backup_cron.py` 已接入：`dingpan_backup.run_backup(...)` 正常返回且非 `--dry-run` 时，对同一个 `args.out_dir` 调用 `run_local_retention(args.out_dir, apply=True)`。因此本地小时全量包默认只保留最新 24 份，约覆盖 24 小时；不再另做日/月历史留存。其他目录的专项备份、日备份和云端文件不由本地留存模块处理。

## 时间和保留规则

所有文件名时间均解释为 `Asia/Shanghai`；与 aware `now` 转换到上海后的时间比较，不使用 mtime 排序。`plan_local_retention(directory, *, now=None)`、`apply_local_retention(plan, *, now=None)` 和 `run_local_retention(directory, *, apply=False, now=None)` 均可注入带时区的 `datetime`，拒绝 naive 时间。

先严格匹配 `leaveAdmin-backup-YYYYMMDD-HHMMSS.tar.gz`，排除非法日期和未来时间，再按文件名时间从新到旧确定最近 24 个位置。该保留窗口在归档校验之前确定；窗口内任一包不完整、不合格或为链接/目录，必须阻止删除所有更旧包，不能用第 25 个及更旧的好包替代。窗口之外只有自身也完整校验通过的标准历史包进入删除候选。未知名称、临时文件、非法日期、未来时间、目录、链接和坏包均保留并报告。超过 24 个文件可能包含这些被保留的异常项。

全局删除门槛：至少有三个有效、非未来文件名时间的包，最近三个必须**全部**完整校验通过，最新包时间不得早于当前时间 2 小时以上（恰好两小时允许）。最近 24 个位置均须通过校验；不足 24 份时保留全部已有合格包。少于三份、最近 24 个位置任一不合格或最新包超出两小时时，preview 输出阻塞理由；apply 非零退出，删除数和实际回收 bytes 均为零。份数规则不保证严格的 24 小时时间跨度，也没有按天过期的补充规则。

## 校验与硬上限

文件名严格匹配 `leaveAdmin-backup-YYYYMMDD-HHMMSS.tar.gz`。合格包恰好包含一个普通、非稀疏 `admin.db` 和一个普通 `manifest.json`；拒绝路径穿越、链接成员、重复成员和额外成员，不解包到磁盘。清单上限 64 KiB，必须为对象，且 `service=leaveAdmin`、整数 `version=1`、`db_file=admin.db`、非空数据库、实际长度和 SHA-256 全部一致。读取 gzip 至末尾校验 CRC 和截断；tar 结束标记后只接受全零填充，尾部同样计入预算。此校验不代表 SQLite 恢复演练或业务数据验收。

单次命令在一个共享预算内完成扫描、校验、留存计划和删除：

- 最多 200 个有效、非未来命名的包（异常类型也计入扫描上限），最多 200 次归档校验。
- 累计解压读取最多 512 MiB，含 tar 头、填充和尾部；成员声明或压缩输入自身超过 512 MiB 也中止。
- 最多 10 秒，同时使用 monotonic 检查和 Linux `ITIMER_REAL` 信号计时器，覆盖校验及删除阶段。删除系统调用与实际删除记账期间屏蔽该信号，避免已完成 unlink 却漏报；若环境不支持信号屏蔽、非主线程、已有实时定时器或调用线程已屏蔽 `SIGALRM`，则拒绝运行。

预算耗尽会中止整次操作，不当成可跳过的坏包继续删除。发生在首个 unlink 之前则零删除；删除阶段发生权限错误、预算超时或并发改变时立即停止，并报告已完成部分。512 MiB 和 bytes 回收量的口径不同：预算统计解压读取，回收量统计归档文件的逻辑长度。正常小时任务通常仅扫描 24/25 份，仍遵守 200 包上限。

## 目录、锁和执行

运行环境为 Linux（可用 WSL）。preview/apply 均对备份目录描述符获取非阻塞 `flock(LOCK_EX|LOCK_NB)`，锁冲突立即失败，不创建锁文件或其他文件。缺少 flock/实时计时器则失败关闭。拒绝链接目录、链接父目录及未规范化 `..`；文件以 `O_NOFOLLOW` 打开并核对设备、inode、长度、mtime、ctime 和模式。

`run_local_retention` 在同一把锁内完成计划和可选删除，每个包只校验一次。对已有计划调用 `apply_local_retention` 时，会持锁重新完整校验、按当前或注入的 aware 时间重新决策并比较计划，旧目录、包集合或留存决定改变即中止。每次 unlink 前再次核对目录身份及所有剩余项的快照，包含最近 24 份；删除采用目录描述符相对的单文件 unlink，无递归清理。

flock 是建议锁，其他清理进程也须遵守同一目录锁。现有备份写入程序没有在本次改动中接锁，运行时仍须由调用方避免其并发写入；定时入口只保证本次备份返回之后才开始本地清理，不能阻止其他进程同时写入。最终 stat 与 unlink 之间对不遵守锁的外部写入者不存在文件系统事务保证。命令不删除保留窗口、异常项或子目录。

## CLI 和 JSON

```text
python -B scripts/retain_local_backups.py --directory <本地备份目录>
python -B scripts/retain_local_backups.py --directory <本地备份目录> --preview
python -B scripts/retain_local_backups.py --directory <本地备份目录> --apply
```

`--directory` 必填。省略模式等价于 `--preview`，只有 `--apply` 触发删除；两模式互斥。旧 `--backup-dir`、`--keep` 不再接受。没有默认备份目录。

标准输出为 JSON，包括 `mode`、`directory`、`timezone`、`now`、`keep_latest=24`（替代旧 `policy_days`）、`deletion_allowed`、`blocked_reasons`、逐项带 `reasons`/`size_bytes`/`validated` 的 `retained` 和 `to_delete`、带 `reason` 的 `skipped`、`deleted`、`estimated_reclaimed_bytes`、`actual_reclaimed_bytes` 和预算统计。`retained` 仅列保留窗口内通过校验的包；坏保留包列在 `skipped` 并阻止清理，窗口不会因此向更旧包延伸。预计 bytes 为已校验候选的归档逻辑长度，包含被全局门槛阻塞的候选；实际 bytes 只累计成功 unlink 的归档长度，不代表文件系统实际释放的物理块。preview 的 `deleted` 始终为空，实际 bytes 为零。

运行错误返回 1，JSON 含 `error`、已删除名单和实际 bytes；计划尚未完成时预计 bytes 为零。preview 遇到安全门槛阻塞仍可成功输出计划，但 `deletion_allowed=false`；apply 同样条件下返回 1。参数错误向 stderr 输出 JSON 并返回 2。`--help` 为 argparse 帮助文本。

## 定时备份接入

定时入口的 `--keep` 及现有配置中的 `keep` 继续仅控制云端数量，本地固定为 24，二者互不影响。备份函数抛错时不运行本地清理；`--dry-run` 仍使用现有模拟备份行为，但绝不调用本地留存。

成功备份的 JSON 增加 `local_retention`，包含本地清理报告。清理返回 `error` 或抛异常时，runner 明确报“备份已完成，但本地留存失败”，返回 1，并通过现有通知路径发送“本地备份留存失败”。此时 stdout 仍输出已完成的备份结果与 `local_retention.error`；本地留存报告中的部分删除名单和实际 bytes 原样保留，不将已创建/上传的备份报告为未完成。通知发送失败仍不遮蔽原错误。

## 隔离验证

在 Linux 仓库根目录执行：

```text
python3 -B -m unittest discover -s tests -p test_local_backup_retention.py -v
python3 -B -m pytest tests/test_dingpan_cron_runner.py tests/test_dingpan_backup.py -q
```

留存测试只读写 `TemporaryDirectory` 内的合成归档，CLI 子进程的工作目录也为临时目录，不访问真实备份或业务数据库。覆盖 24/25 份边界、文件名排序与 mtime 无关、上海日期和 aware 时钟、最新包恰好两小时与超时门槛、默认 preview、CLI 参数、最近三份门槛、第 4/24 个坏保留包阻止清理且不以更旧好包补位、窗口内链接/目录阻止清理、未来时间和异常项保留、归档校验、tar 尾部追加、损坏 DEFLATE、深层 JSON、flock 冲突、旧计划改变、200 包上限、累计解压预算、真实定时器打断、unlink 后信号及部分删除 bytes。大数据预算测试缩小常量以验证边界，未生成真实 512 MiB 数据。

定时入口测试沿用 pytest 和现有隔离数据库夹具；新增非 dry-run 路径使用 mock，覆盖备份正常返回后清理、云端 keep 独立、返回错误与抛异常均可见、部分删除报告保留、备份失败与 dry-run 不清理。客户端、通知与云 API 不会被新增测试实际调用。本轮实现仅做静态检查，以上测试由主线程运行。
