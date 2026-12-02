"""
LeaveAdmin 定时任务调度器(独立进程)
读取数据库 scheduled_tasks 配置,按cron表达式触发,调本机API执行
systemd 管理: leaveadmin-scheduler.service
"""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from datetime import datetime, timezone
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from leaveadmin import holiday_schedule
from leaveadmin.env import load_dotenv, project_root, admin_password

# 确保print立即输出到日志
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

load_dotenv()
PROJECT_ROOT = project_root()
DB_PATH = Path(os.getenv("LEAVEADMIN_DB_PATH", str(PROJECT_ROOT / "admin.db"))).resolve()
RUNNER_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "run_dingpan_backup_cron.py"
API_BASE = "http://localhost:18001"
AUTH = admin_password()
RETIRED_TASK_TYPES = frozenset({"push_dingtalk", "departed_scan"})


def get_tasks():
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT * FROM scheduled_tasks WHERE enabled=1").fetchall()
    db.close()
    return [dict(r) for r in rows if r["task_type"] not in RETIRED_TASK_TYPES]


def call_api(path, method="POST", body=None):
    """同步调API，并把 HTTP/API 失败显式抛出，禁止假成功。
    使用 curl --fail 确保 HTTP>=400 退出码非零，保留 JSON 业务错误检查。
    覆盖顶层及 data 层业务失败，空响应/非JSON/HTTP异常/部分失败均硬失败。
    顶层与 data 层状态共用最小循环校验，不以 success 计数 0 误判。
    不得泄露 AUTH。
    """
    cmd = ["curl", "-sS", "--fail", "-X", method, f"{API_BASE}{path}", "-H", f"X-Auth:{AUTH}"]
    if body is not None:
        cmd += ["-H", "Content-Type:application/json", "-d", json.dumps(body, ensure_ascii=False)]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    if result.returncode != 0:
        raise RuntimeError(f"API调用失败 path={path} exit={result.returncode} stderr={stderr}")

    # 非空契约：空响应视为失败
    if not stdout:
        raise RuntimeError(f"API返回空响应 path={path} stderr={stderr}")

    try:
        data = json.loads(stdout)
    except Exception as exc:
        raise RuntimeError(f"API返回非JSON path={path} stdout={stdout[:500]}") from exc

    if not isinstance(data, dict):
        raise RuntimeError(f"API返回非字典JSON path={path} stdout={stdout[:500]}")

    # 顶层业务状态码校验: 所有成功接口契约为 code == 200
    if data.get("code") != 200:
        raise RuntimeError(f"API业务失败 path={path} response={json.dumps(data, ensure_ascii=False)[:800]}")

    # 顶层及 data 层共用循环校验：检查 ok=False, success=False, failed > 0；区分布尔与计数，不以 success=0 计数误判
    for layer in (data, data.get("data")):
        if isinstance(layer, dict):
            if layer.get("ok") is False:
                raise RuntimeError(f"API业务失败(ok=False) path={path} response={json.dumps(data, ensure_ascii=False)[:800]}")
            if layer.get("success") is False:
                raise RuntimeError(f"API业务失败(success=False) path={path} response={json.dumps(data, ensure_ascii=False)[:800]}")
            failed = layer.get("failed")
            if isinstance(failed, (int, float)) and not isinstance(failed, bool) and failed > 0:
                raise RuntimeError(f"API业务部分失败(failed={failed}) path={path} response={json.dumps(data, ensure_ascii=False)[:800]}")

    print(f"[Scheduler] API {path} => {json.dumps(data, ensure_ascii=False)[:500]}")
    return data


def run_task(task_id, task_type, task_name, config):
    """任务执行函数"""
    # 已缓存的旧回调也不得外发或改写任务执行状态。
    if task_type in RETIRED_TASK_TYPES:
        return
    print(f"[Scheduler] {datetime.now().strftime('%H:%M:%S')} 执行: {task_name}({task_type})")
    db = sqlite3.connect(str(DB_PATH))
    db.execute("UPDATE scheduled_tasks SET last_run=?, last_status='running' WHERE id=?",
        (datetime.now().isoformat(), task_id))
    db.commit()
    db.close()

    try:
        if task_type == "refresh_all":
            call_api("/api/refresh-balances", "POST")
        elif task_type == "cleanup_snapshots":
            call_api("/api/cleanup-snapshots", "POST")
        elif task_type == "monthly_assign":
            cfg = json.loads(config or "{}")
            month_type = cfg.get("month_type", "auto")
            if month_type == "auto":
                month = datetime.now().month
                from leaveadmin.dingtalk_ops import SPECIAL_MONTHS  # 与额度规则同源，避免二次硬编码
                month_type = "special" if month in SPECIAL_MONTHS else "normal"
            call_api(f"/api/batch-monthly?month_type={month_type}", "POST")
        elif task_type == "apply_future_reservations":
            call_api("/api/apply-future-reservations", "POST")
        elif task_type == "dept_adjust":
            # 按部门/分类/人员批量调整,config直接透传给后端
            call_api("/api/dept-adjust", "POST", json.loads(config or "{}"))
        elif task_type == "annual_dept_reset":
            call_api("/api/annual-dept-reset", "POST", json.loads(config or "{}"))
        elif task_type == "dingpan_backup":
            result = subprocess.run(
                [sys.executable, str(RUNNER_SCRIPT)],
                cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=900,
            )
            if result.stdout:
                print(result.stdout.strip())
            if result.stderr:
                print(result.stderr.strip())
            if result.returncode != 0:
                raise RuntimeError(f"钉盘备份失败 exit={result.returncode}")
        elif task_type == "sync_contacts":
            call_api("/api/sync", "POST")
        else:
            raise RuntimeError(f"未知任务类型: {task_type}")

        db = sqlite3.connect(str(DB_PATH))
        db.execute("UPDATE scheduled_tasks SET last_status='success' WHERE id=?", (task_id,))
        db.commit()
        db.close()
        print(f"[Scheduler] {task_name} 完成")
    except Exception as e:
        print(f"[Scheduler] {task_name} 失败: {e}")
        db = sqlite3.connect(str(DB_PATH))
        db.execute("UPDATE scheduled_tasks SET last_status='failed' WHERE id=?", (task_id,))
        db.commit()
        db.close()


def parse_cron(expr):
    """标准5段cron表达式转CronTrigger参数"""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"cron表达式必须是5段: {expr}")
    return CronTrigger(minute=parts[0], hour=parts[1], day=parts[2], month=parts[3], day_of_week=parts[4])


# 已注册任务的指纹缓存(用于检测变化)
_job_fingerprints = {}


async def reload_jobs(scheduler):
    """重新加载任务:对比内存中已注册任务与数据库,新增/修改的重新注册,删除的移除"""
    try:
        tasks = await asyncio.to_thread(get_tasks)
        db_ids = {str(t["id"]) for t in tasks}
        existing_jobs = {j.id for j in scheduler.get_jobs()}
        # 移除已删除/禁用的任务
        for jid in existing_jobs - db_ids:
            if jid.startswith(holiday_schedule.JOB_PREFIX):
                continue  # holiday one-shot jobs are owned by reload_holiday_jobs
            scheduler.remove_job(jid)
            _job_fingerprints.pop(jid, None)
            print(f"[Scheduler] 已移除任务 id={jid}")
        for t in tasks:
            jid = str(t["id"])
            fingerprint = f"{t['cron_expr']}|{t['config']}|{t['name']}"
            existing = scheduler.get_job(jid)
            need_add = False
            if existing is None:
                need_add = True
            elif _job_fingerprints.get(jid) != fingerprint:
                need_add = True
            if need_add:
                try:
                    trigger = parse_cron(t["cron_expr"])
                    scheduler.add_job(run_task, trigger,
                        args=[t["id"], t["task_type"], t["name"], t["config"]],
                        id=jid, name=t["name"], replace_existing=True)
                    _job_fingerprints[jid] = fingerprint
                    if existing is None:
                        print(f"[Scheduler] 新增任务: {t['name']} cron={t['cron_expr']}")
                    else:
                        print(f"[Scheduler] 更新任务: {t['name']} cron={t['cron_expr']}")
                except Exception as e:
                    print(f"[Scheduler] 注册失败 {t['name']}: {e}")
        return len(tasks)
    except Exception as e:
        print(f"[Scheduler] reload异常: {e}")
        return -1

_missed_logged: set[str] = set()


async def _run_holiday_job(job_id):
    """Fire one arranged freeze. The ledger decides; a stale job does nothing."""
    now = datetime.now(timezone.utc)
    try:
        steps = await asyncio.to_thread(holiday_schedule.plan_from_db, DB_PATH, now=now)
    except Exception as exc:
        print(f"[Scheduler] 调休计划读取失败: {exc}")
        return
    due = [step for step in steps
           if step.kind == "freeze" and holiday_schedule.job_id(step.cutoff) == job_id]
    if not due:
        return
    try:
        await asyncio.to_thread(holiday_schedule.execute_from_db, DB_PATH, due, seen=_missed_logged)
    except Exception as exc:
        print(f"[Scheduler] 调休冻结执行失败: {exc}")


async def reload_holiday_jobs(scheduler, *, now=None):
    """Arrange one-shot freeze jobs from registered rules; never act on a poll."""
    if not holiday_schedule.enabled():
        dropped = holiday_schedule.drop_jobs(scheduler)
        if dropped:
            print(f"[Scheduler] 调休调度关闭,移除{dropped}个待触发任务")
        return 0
    now = now or datetime.now(timezone.utc)
    try:
        steps = await asyncio.to_thread(holiday_schedule.plan_from_db, DB_PATH, now=now)
    except Exception as exc:
        print(f"[Scheduler] 调休计划读取失败: {exc}")
        return -1
    wanted, immediate = holiday_schedule.wanted_jobs(steps, now=now)
    holiday_schedule.drop_jobs(scheduler, keep=frozenset(wanted))
    for jid, run_at in wanted.items():
        if scheduler.get_job(jid) is not None:
            continue  # keep the one-shot already arranged for this cutoff
        scheduler.add_job(_run_holiday_job, DateTrigger(run_date=run_at), args=[jid], id=jid,
                          name=jid, replace_existing=True, misfire_grace_time=None)
    if immediate:
        try:
            await asyncio.to_thread(holiday_schedule.execute_from_db, DB_PATH, immediate,
                                    seen=_missed_logged)
        except Exception as exc:
            print(f"[Scheduler] 调休即时执行失败: {exc}")
    return len(wanted)

async def main():
    scheduler = AsyncIOScheduler()
    count = await reload_jobs(scheduler)
    await reload_holiday_jobs(scheduler)
    scheduler.start()
    print(f"[Scheduler] 启动完成,共{count}个任务")

    # 每30秒检查任务变化,自动重新加载(新增/修改/删除的任务无需重启即可生效)
    try:
        while True:
            await asyncio.sleep(30)
            await reload_jobs(scheduler)
            await reload_holiday_jobs(scheduler)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
