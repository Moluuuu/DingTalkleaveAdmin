"""
公休余额管理后台 - 钉钉API + 通讯录同步 + 余额操作
"""
import httpx
import asyncio
import json
import os
import time
import uuid
import aiosqlite
import yaml
from pathlib import Path
from leaveadmin.env import load_dotenv, project_root
from datetime import datetime, timedelta, timezone
from leaveadmin import gateway_client
from leaveadmin.database import (
    get_all_employees, update_employee_balance, set_leave_balance_abs, get_leave_balance,
    get_employee_by_userid, add_quota_log, update_quota_log_status,
    add_cron_run, update_cron_run, get_rule_days,
    create_balance_snapshot, get_snapshot_detail, rollback_snapshot, set_department_disabled,
    check_leave_balance, deduct_leave_balance, refund_leave_balance,
    parse_leave_start_date, sum_future_reservations, create_future_reservation,
    get_future_reservation_by_ref, cancel_future_reservation,
    list_pending_future_reservations, apply_future_reservation, mark_future_reservation_failed,
    _add_month, _current_period,
    prepare_hourly_monthly_resets, apply_hourly_monthly_reset, mark_hourly_monthly_reset_failed,
    _special_month_index, _is_special_leave_window, _insert_transaction, _sync_current_balance,
    _leave_balance_kind_clause, _leave_balance_insert_parts, _quota_rules_kind_clause, _employee_dict,
    DB_PATH,
)

# 加载配置
load_dotenv()
PROJECT_ROOT = project_root()
CONFIG_PATH = Path(os.getenv("LEAVEADMIN_CONFIG", str(PROJECT_ROOT / "config.json"))).resolve()
CONSTANTS_PATH = Path(os.getenv("LEAVEADMIN_CONSTANTS", str(PROJECT_ROOT / "constants.yaml"))).resolve()
# 缺失真实规则时应阻止启动，不能用示例额度规则接管生产。
with open(CONSTANTS_PATH, "r", encoding="utf-8") as f:
    CONSTANTS = yaml.safe_load(f)

DINGTALK = CONSTANTS["dingtalk"]
LEAVE_CODE = CONSTANTS["leave_code"]
SIX_DAY_DEPT_IDS = set(CONSTANTS["six_day_dept_ids"])
MY_USERID = CONSTANTS["my_userid"]
USER_CATEGORY_OVERRIDES = CONSTANTS.get("user_category_overrides", {}) or {}
OP_USERID = CONSTANTS["op_userid"]
HOURLY_KEYWORDS = CONSTANTS["sync"]["hourly_keywords"]
ROOT_DEPT_ID = CONSTANTS["sync"]["root_dept_id"]
SPECIAL_MONTHS = set(CONSTANTS["special_months"])
REQUEST_INTERVAL = CONSTANTS["rate_limit"]["request_interval"]

BIANWAI_DEPT = "编外"
UNLIMITED_BALANCE_DEPTS = {"国网超市部", "骑手部"}
ANNUAL_LUMP_SUM_DEPT_DAYS = {"蔬果品类部": 52}
CRON_ADJUST_EXCLUDED_DEPTS = UNLIMITED_BALANCE_DEPTS | set(ANNUAL_LUMP_SUM_DEPT_DAYS.keys())


def _dept_names(emp: dict) -> set:
    names = (emp or {}).get("dept_names") or [(emp or {}).get("dept_name") or ""]
    return set(names)


def is_unlimited_balance_employee(emp: dict) -> bool:
    return bool(_dept_names(emp) & UNLIMITED_BALANCE_DEPTS)


def is_annual_lump_sum_employee(emp: dict) -> bool:
    return bool(_dept_names(emp) & ANNUAL_LUMP_SUM_DEPT_DAYS.keys())


def is_cron_adjust_excluded(emp: dict) -> bool:
    """不参加月初/特殊月份/dept_adjust 等自动额度调整的部门。"""
    return bool(_dept_names(emp) & CRON_ADJUST_EXCLUDED_DEPTS)


def annual_reset_days_for_employee(emp: dict):
    if is_unlimited_balance_employee(emp):
        return 99
    return next((days for name, days in ANNUAL_LUMP_SUM_DEPT_DAYS.items()
                 if name in _dept_names(emp)), None)

async def carryover_balance_if_missing(userid: str, name: str = "", period: str = None, reason_prefix: str = "月度结转", reason_scope: str = "特殊部门"):
    """缺少当月行时继承最近月份余额；余额、月份标签、镜像和流水原子提交。"""
    period = period or _current_period()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        # 迁移期兼容：旧库没有 kind 列时片段为空，行为与改造前一致。
        kind_sql, kind_params = await _leave_balance_kind_clause(db)
        cursor = await db.execute(
            "SELECT balance FROM leave_balances WHERE userid=? AND period=?" + kind_sql,
            (userid, period) + kind_params,
        )
        existing = await cursor.fetchone()
        if existing is not None:
            await db.execute(
                "UPDATE leave_balances SET month_type=? WHERE userid=? AND period=?" + kind_sql,
                (_target_month_type(period), userid, period) + kind_params,
            )
            await db.commit()
            return False

        cursor = await db.execute(
            # 区间扫描必须限定公休：年假 period='YYYY' 会落在 'YYYY-MM' 的字符串区间内，
            # 不隔离时会把年假余额当成"上一月余额"结转到公休。
            "SELECT balance, period FROM leave_balances "
            "WHERE userid=? AND period>=? AND period<? AND COALESCE(name, '')<>''"
            + kind_sql +
            " ORDER BY period DESC LIMIT 1",
            (userid, _add_month(period, -12), period) + kind_params,
        )
        previous = await cursor.fetchone()
        carry = previous[0] if previous else 0.0
        carry_from = previous[1] if previous else "无历史"
        nm = name or userid
        now = datetime.now().isoformat()
        kind_column, kind_value, _ = await _leave_balance_insert_parts(db)
        await db.execute(
            f"INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at{kind_column}) "
            f"VALUES (?,?,?,?,?,?,?{kind_value})",
            (userid, nm, carry, period, _target_month_type(period), now, now),
        )
        await _insert_transaction(
            db, userid, nm, "carryover", carry, 0.0, carry,
            f"{reason_scope}{reason_prefix}({carry_from})",
        )
        await _sync_current_balance(db, userid, period, carry)
        await db.commit()
    return True


# ========== Token ==========

class TokenManager:
    def __init__(self):
        self._token = None
        self._expires_at = 0
        self._lock = asyncio.Lock()

    def is_valid(self):
        return self._token is not None and time.time() < (self._expires_at - 300)

    async def get_token(self, app_key, app_secret):
        if self.is_valid():
            return self._token
        async with self._lock:
            if self.is_valid():
                return self._token
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(DINGTALK["token_url"], params={"appkey": app_key, "appsecret": app_secret})
                result = r.json()
            if result.get("errcode") == 0:
                self._token = result["access_token"]
                self._expires_at = time.time() + result.get("expires_in", 7200)
                return self._token
            raise Exception(f"获取token失败: {result.get('errmsg')}")


token_manager = TokenManager()


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


# ========== 通讯录同步 ==========

def _normalize_hired_date(value):
    """入职日期保持原日期；毫秒戳按上海时区解释，不使用创建日期替代。"""
    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            return datetime.fromtimestamp(float(value) / 1000, timezone(timedelta(hours=8))).date().isoformat()
        return datetime.fromisoformat(str(value).strip()[:10]).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def _department_scope(departments, root_id):
    allowed = {root_id}
    while True:
        children = {dept["dept_id"] for dept in departments if dept["parent_id"] in allowed}
        expanded = allowed | children
        if expanded == allowed:
            return allowed
        allowed = expanded


async def _get_all_depts(token=None, parent_id=1, depth=0):
    """读取网关部门投影；token/depth 仅保留旧调用兼容，不访问钉钉。"""
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        departments = await gateway_client.departments(client)
    active = [dept for dept in departments if dept["deleted_at"] is None]
    if parent_id is None:
        return active
    root_id = int(parent_id)
    if root_id not in {dept["dept_id"] for dept in active}:
        raise ValueError("gateway_root_department_missing")
    scope = _department_scope(active, root_id)
    return [dept for dept in active if dept["dept_id"] in scope]


async def fetch_user_detail(token: str, userid: str):
    """从网关读取入职日期，缺失或非活跃人员返回 None，不回退到 create_time。"""
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        result = await gateway_client.user(client, userid)
    if result["status"] != "active" or result["deleted_at"] is not None:
        return None
    return _normalize_hired_date(result.get("hired_date")) or None


async def _contact_employee(db, userid):
    cursor = await db.execute("SELECT * FROM employees WHERE userid=?", (userid,))
    row = await cursor.fetchone()
    if row is None:
        return None
    return _employee_dict(dict(zip((column[0] for column in cursor.description), row)))


async def _upsert_contact_projection(db, employee):
    """通讯录两入口共用调用方事务；保留人工禁用与缺席恢复语义。"""
    cursor = await db.execute("SELECT 1 FROM employees WHERE userid=?", (employee["userid"],))
    is_new = await cursor.fetchone() is None
    now = datetime.now().isoformat()
    values = {
        **employee, "synced_at": now, "updated_at": now,
        "dept_ids_json": employee.get("dept_ids_json", json.dumps(employee.get("dept_ids", []))),
        "dept_names_json": employee.get("dept_names_json", json.dumps(employee.get("dept_names", []), ensure_ascii=False)),
    }
    columns = (
        "userid", "name", "dept_id", "dept_name", "job_title", "is_hourly", "is_six_day", "is_me",
        "category", "default_quota", "is_disabled", "disabled_reason", "hired_date",
        "synced_at", "updated_at", "dept_ids_json", "dept_names_json",
    )
    updated = [column for column in columns if column not in {"userid", "is_disabled", "disabled_reason", "hired_date"}]
    assignments = [f"{column}=excluded.{column}" for column in updated]
    assignments.extend([
        "is_disabled=CASE WHEN excluded.is_disabled=1 THEN 1 WHEN employees.disabled_reason='sync_absent' THEN 0 ELSE employees.is_disabled END",
        "disabled_reason=CASE WHEN excluded.is_disabled=1 THEN excluded.disabled_reason WHEN employees.disabled_reason='sync_absent' THEN '' ELSE COALESCE(employees.disabled_reason,'') END",
        "hired_date=CASE WHEN excluded.hired_date!='' THEN excluded.hired_date ELSE COALESCE(employees.hired_date,'') END",
    ])
    await db.execute(
        f"INSERT INTO employees ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
        f"ON CONFLICT(userid) DO UPDATE SET {','.join(assignments)}",
        tuple(values[column] for column in columns),
    )
    return is_new


async def _public_balance_exists(db, userid, period):
    kind_sql, kind_params = await _leave_balance_kind_clause(db)
    cursor = await db.execute(
        "SELECT 1 FROM leave_balances WHERE userid=? AND period=?" + kind_sql,
        (userid, period) + kind_params,
    )
    return await cursor.fetchone() is not None


async def _contact_rule_days(db, month_type, category):
    kind_sql, kind_params = await _quota_rules_kind_clause(db)
    cursor = await db.execute(
        "SELECT days FROM quota_rules WHERE month_type=? AND category=?" + kind_sql,
        (month_type, category) + kind_params,
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


async def init_employee_balance(userid: str, category: str, default_quota: float, hired_date: str = None, name: str = "", *, db=None, period=None, entry_date=None):
    """初始化当月额度；传入连接时仅补缺行，余额和镜像随调用方原子提交。"""
    period = period or _current_period_sync()
    if db is not None:
        emp = await _contact_employee(db, userid)
        if not emp or emp["is_disabled"] or BIANWAI_DEPT in _dept_names(emp):
            return None
        if await _public_balance_exists(db, userid, period):
            return None
        hired_date = _normalize_hired_date(entry_date if entry_date is not None else emp.get("hired_date"))
        if not hired_date:
            return None
        category, name = emp["category"], emp["name"]
        default_quota = await _contact_rule_days(db, _target_month_type(period), category)
        if category == "hourly" and not is_cron_adjust_excluded(emp):
            default_quota = 5
    else:
        emp = await get_employee_by_userid(userid)
    hired_date = _normalize_hired_date(hired_date)
    hire_dt = None
    if hired_date:
        try:
            hire_dt = datetime.fromisoformat(hired_date)
        except (ValueError, TypeError):
            hire_dt = datetime.now()
        day_of_month = hire_dt.day
    else:
        day_of_month = 99  # 未知日期，不给额度

    special_index = _special_month_index(hire_dt.month, SPECIAL_MONTHS) if hire_dt else None
    if special_index is not None:
        # 迟同步场景按"入职月与当前月较晚者"折算，避免 11 月入职、12 月才同步却拿满 3 个月剩余额度。
        current_index = _special_month_index(int(period.split("-")[1]), SPECIAL_MONTHS)
        if current_index is not None:
            special_index = max(special_index, current_index)
    # Only the trusted entry notification supplies entry_date on this transaction path.
    if db is not None and entry_date is not None and "骑手部" in _dept_names(emp):
        days = 99
    elif special_index is not None and not is_cron_adjust_excluded(emp or {}):
        if db is None:
            normal_days = await get_rule_days("normal", category)
        else:
            normal_days = await _contact_rule_days(db, "normal", category)
        days = normal_days * (len(SPECIAL_MONTHS) - special_index - 1) + 4
    elif category == "hourly":
        days = default_quota  # 普通月或特殊政策部门沿用原规则
    elif day_of_month < 10:
        days = default_quota / 2.0
    else:
        days = 0.0

    balance_x100 = round(days * 100, 2)
    nm = name or userid
    now = datetime.now().isoformat()
    if db is not None:
        kind_column, kind_value, conflict_target = await _leave_balance_insert_parts(db)
        cursor = await db.execute(
            f"INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at{kind_column}) "
            f"VALUES (?,?,?,?,?,?,?{kind_value}) ON CONFLICT({conflict_target}) DO NOTHING",
            (userid, nm, balance_x100, period, _target_month_type(period), now, now),
        )
        if cursor.rowcount != 1:
            return None
        await db.execute(
            "UPDATE employees SET current_balance=?, updated_at=? WHERE userid=?",
            (round(balance_x100 / 100, 2), now, userid),
        )
        return round(balance_x100 / 100, 2)
    async with aiosqlite.connect(DB_PATH) as db:
        kind_column, kind_value, conflict_target = await _leave_balance_insert_parts(db)
        await db.execute(
            f"INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at{kind_column}) VALUES (?,?,?,?,?,?,?{kind_value})"
            f" ON CONFLICT({conflict_target}) DO UPDATE SET "
            "balance=excluded.balance, name=excluded.name, month_type=excluded.month_type, updated_at=excluded.updated_at "
            "WHERE leave_balances.balance=0 AND NOT EXISTS ("
            "SELECT 1 FROM balance_transactions "
            "WHERE balance_transactions.userid=excluded.userid "
            "AND balance_transactions.created_at >= COALESCE(leave_balances.created_at, '') "
            "AND balance_transactions.action NOT IN ('carryover')"
            ")",
            (userid, nm, balance_x100, period, _target_month_type(period), now, now)
        )
        await db.commit()

    # 初始化写入后必须回读真实行。旧逻辑使用 DO NOTHING 后仍无条件把员工镜像
    # 改成5天，造成 employees=5 但 leave_balances=0 的分裂。
    actual = await get_leave_balance(userid, period)
    actual_balance_x100 = actual["balance"]
    actual_days = round(actual_balance_x100 / 100, 2)
    await update_employee_balance(userid, actual_days)
    print(
        f"[NewEmployee] {userid} {nm} category={category} hire_date={hired_date} "
        f"day={day_of_month} → init {days}天 ({balance_x100}×100), "
        f"actual {actual_days}天 ({actual_balance_x100}×100)"
    )
    return actual_days


def _current_period_sync():
    return datetime.now().strftime("%Y-%m")


async def _pull_active_contacts(upsert: bool = True):
    """完整拉取网关投影后才更新员工；不按缺席自动判定离职。"""
    departments = await _get_all_depts(None, parent_id=None)
    dept_by_id = {dept["dept_id"]: dept for dept in departments}
    root_id = int(ROOT_DEPT_ID)
    if root_id not in dept_by_id:
        raise ValueError("gateway_root_department_missing")
    scope = _department_scope(departments, root_id)

    # 分页失败或游标循环必须在员工写入前失败，不能将残缺快照标记为完整。
    contacts = []
    cursor = None
    cursors = set()
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        while True:
            page = await gateway_client.users(client, cursor)
            contacts.extend(page["items"])
            next_cursor = page["next_cursor"]
            if next_cursor is None:
                break
            if next_cursor in cursors:
                raise ValueError("gateway_repeated_cursor")
            cursors.add(next_cursor)
            cursor = next_cursor

    seen_userids = set()
    dept_user_counts = {str(dept_id): 0 for dept_id in scope}
    new_employee_count = 0
    init_target_count = 0
    init_count = 0
    init_zero_count = 0
    init_failures = []
    write_failed = 0
    six_day_ids = {str(value) for value in SIX_DAY_DEPT_IDS}

    for user in contacts:
        if user["status"] != "active" or user["deleted_at"] is not None:
            continue
        dept_ids = list(user["dept_ids"])
        scoped_ids = [dept_id for dept_id in dept_ids if dept_id in scope]
        userid = user["userid"]
        if not scoped_ids or userid in seen_userids:
            continue
        seen_userids.add(userid)
        for dept_id in set(scoped_ids):
            dept_user_counts[str(dept_id)] += 1
        if not upsert:
            continue

        name = user["name"]
        job_title = user.get("title") or ""
        dept_names = [dept_by_id[dept_id]["name"] for dept_id in dept_ids if dept_id in dept_by_id]
        # 单部门字段只作旧UI展示，规则匹配始终使用完整归属，不推断主部门。
        display_dept_id = scoped_ids[0]
        is_hourly = int(any(kw in job_title or kw in name for kw in HOURLY_KEYWORDS))
        is_six_day = int(any(str(dept_id) in six_day_ids for dept_id in dept_ids))
        is_me = int(userid == MY_USERID)
        category = "hourly" if is_hourly else ("six_day" if is_six_day else "other")
        if is_me:
            category = "me"
        category = USER_CATEGORY_OVERRIDES.get(userid, category)
        month_type = _target_month_type(_current_period_sync())
        default_quota = await get_rule_days(month_type, category)
        force_disabled = int(BIANWAI_DEPT in dept_names)
        hired_date = _normalize_hired_date(user.get("hired_date"))
        emp = {
            "userid": userid, "name": name,
            "dept_id": str(display_dept_id), "dept_name": dept_by_id[display_dept_id]["name"],
            "dept_ids": dept_ids, "dept_names": dept_names,
            "job_title": job_title, "hired_date": hired_date,
            "is_hourly": is_hourly, "is_six_day": is_six_day, "is_me": is_me,
            "category": category, "default_quota": default_quota,
            "is_disabled": force_disabled, "disabled_reason": "dept:编外" if force_disabled else "",
        }
        # Any detail fallback must finish before taking the SQLite write lock.
        hired_date_unavailable = False
        if not hired_date and not force_disabled:
            stored = await get_employee_by_userid(userid)
            hired_date = _normalize_hired_date((stored or {}).get("hired_date"))
            if not hired_date and not (stored or {}).get("is_disabled"):
                try:
                    hired_date = _normalize_hired_date(await fetch_user_detail(None, userid))
                except ValueError:
                    hired_date_unavailable = True
            emp["hired_date"] = hired_date
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("PRAGMA busy_timeout=5000")
                await db.execute("BEGIN IMMEDIATE")
                is_new = await _upsert_contact_projection(db, emp)
                effective = await _contact_employee(db, userid)
                period = _current_period_sync()
                eligible = not effective["is_disabled"] and BIANWAI_DEPT not in _dept_names(effective)
                missing = eligible and not await _public_balance_exists(db, userid, period)
                initialized_days = None
                if missing and _normalize_hired_date(effective.get("hired_date")):
                    initialized_days = await init_employee_balance(userid, category, default_quota, db=db, period=period)
                await db.commit()
            if is_new and eligible:
                new_employee_count += 1
            if not missing:
                continue
            init_target_count += 1
            if initialized_days is None:
                reason = "入职日期查询失败" if hired_date_unavailable else "入职日期缺失或无效"
                init_failures.append(f"{name}({userid}): {reason}，未初始化")
            elif initialized_days > 0:
                init_count += 1
            else:
                init_zero_count += 1
                init_failures.append(f"{name}({userid}): 实际余额为{initialized_days}天")
        except Exception as exc:
            write_failed += 1
            init_failures.append(f"{name}({userid}): {type(exc).__name__}")

    return {
        "total": len(seen_userids), "seen_userids": seen_userids,
        "dept_count": len(scope), "dept_user_counts": dept_user_counts, "complete": True,
        "new_employees": new_employee_count, "init_targets": init_target_count,
        "init_count": init_count, "init_zero": init_zero_count,
        "init_failed": len(init_failures), "init_failure_details": init_failures[:20],
        "write_failed": write_failed,
    }


async def sync_contacts():
    """同步钉钉通讯录到 SQLite：只增/只更新/恢复出现人员，不再自动屏蔽缺席人员。"""
    result = await _pull_active_contacts(upsert=True)
    if result["write_failed"]:
        raise RuntimeError(f"contact_sync_write_failed: {result['write_failed']} employee transaction(s) rolled back")
    bianwai_count = await set_department_disabled([BIANWAI_DEPT], True, "dept:编外")
    print(f"[Sync] 同步完成，共 {result['total']} 人；离职缺席不在本任务处理；编外屏蔽规则覆盖 {bianwai_count} 人")
    return result["total"]


# ========== 余额查询 ==========

async def query_balance(token, userid):
    """查单人余额，返回可用天数。从 leave_balances 读(权威源)，不再调钉钉"""
    bal = await get_leave_balance(userid)
    return bal["balance"] / 100


async def query_balance_realtime(userid):
    """单人查余额(读leave_balances同步employees),返回 {balance, err}。不再调钉钉"""
    try:
        balance = await query_balance(None, userid)
        await update_employee_balance(userid, balance)
        return {"balance": balance, "err": None}
    except Exception as e:
        return {"balance": None, "err": str(e)}


def _target_month_type(target_period: str) -> str:
    try:
        month = int(target_period.split("-")[1])
    except Exception:
        month = datetime.now().month
    return "special" if month in SPECIAL_MONTHS else "normal"


def _is_special_policy_employee(emp: dict) -> bool:
    return is_cron_adjust_excluded(emp or {})


def _uses_current_leave_balance(parsed: dict) -> bool:
    return parsed["mode"] in ("missing", "current", "special_window") or (
        parsed["mode"] == "next"
        and _is_special_leave_window(parsed["current_period"], parsed["target_period"], SPECIAL_MONTHS)
    )


async def check_leave_balance_with_future(userid: str, days: float, period: str = None, leave_start_date=None):
    """公休余额校验：当前月走现有余额，下月走预占额度校验。"""
    parsed = parse_leave_start_date(leave_start_date)
    if _uses_current_leave_balance(parsed):
        result = await check_leave_balance(userid, days, period)
        result["mode"] = "current"
        return result
    if parsed["mode"] != "next":
        return {"ok": False, "mode": "unsupported", "message": "仅支持提交当前月或下个月开始的公休", "target_period": parsed.get("target_period")}

    emp = await get_employee_by_userid(userid)
    if not emp:
        return {"ok": False, "mode": "future", "message": "员工不存在", "target_period": parsed["target_period"]}
    if _is_special_policy_employee(emp):
        # 特殊部门额度管够/年度发放，不进入未来预占；保持现有余额校验逻辑。
        result = await check_leave_balance(userid, days, period)
        result["mode"] = "current"
        result["special_policy"] = True
        return result

    month_type = _target_month_type(parsed["target_period"])
    limit_days = await get_rule_days(month_type, emp.get("category") or "other")
    limit = round(float(limit_days or 0) * 100, 2)
    reserved = round(float(await sum_future_reservations(userid, parsed["target_period"])), 2)
    need = round(float(days or 0), 2)
    available = round(limit - reserved, 2)
    ok = reserved + need <= limit
    return {
        "ok": ok,
        "mode": "future",
        "target_period": parsed["target_period"],
        "leave_start_date": parsed["date"],
        "limit": limit,
        "reserved": reserved,
        "available": max(available, 0),
        "need": need,
        "message": "下月公休额度充足" if ok else "下月公休额度不足",
    }


async def deduct_leave_balance_with_future(userid: str, days: float, reason: str, ref_id: str = "", leave_start_date=None):
    """公休扣减：当前月直接扣，下月写预占 reservation。"""
    parsed = parse_leave_start_date(leave_start_date)
    if _uses_current_leave_balance(parsed):
        return await deduct_leave_balance(userid, days, reason, ref_id)
    if parsed["mode"] != "next":
        return {"ok": False, "mode": "unsupported", "message": "仅支持提交当前月或下个月开始的公休", "target_period": parsed.get("target_period")}

    emp = await get_employee_by_userid(userid)
    if not emp:
        return {"ok": False, "mode": "future", "message": "员工不存在", "target_period": parsed["target_period"]}
    if _is_special_policy_employee(emp):
        return await deduct_leave_balance(userid, days, reason, ref_id)

    if not ref_id or not str(ref_id).strip():
        return {"ok": False, "mode": "future", "message": "下月公休预占必须提供 ref_id 用于幂等"}

    result = await create_future_reservation(
        userid=userid,
        name=emp.get("name") or userid,
        days=round(float(days or 0), 2),
        leave_start_date=parsed["date"],
        target_period=parsed["target_period"],
        ref_id=ref_id,
        reason=reason or "下月公休预占",
        month_type=_target_month_type(parsed["target_period"]),
    )
    result.update({"mode": "future", "target_period": parsed["target_period"], "leave_start_date": parsed["date"]})
    return result


async def refund_leave_balance_with_future(userid: str, days: float, reason: str, ref_id: str = "", leave_start_date=None):
    """公休回退：优先处理未来预占，再退回当前月普通扣减。"""
    reservation = await get_future_reservation_by_ref(ref_id)
    if reservation:
        result = await cancel_future_reservation(
            ref_id, reason or "撤销/拒绝下月公休预占", userid=userid,
        )
        if result is None:
            return {"ok": False, "message": "预占不存在，请核对原单"}
        result.setdefault("idempotent", False)
        if result.get("ok"):
            result["target_period"] = reservation["target_period"]
        return result
    return await refund_leave_balance(userid, days, reason, ref_id)


async def apply_future_reservations(period: str = None):
    """月初额度初始化后，应用当月 pending 的下月预占扣减。"""
    period = period or datetime.now().strftime("%Y-%m")
    reservations = await list_pending_future_reservations(period)
    total = len(reservations)
    cron_id = await add_cron_run('apply_future_reservations', 'running', f'预占转扣 {period}', total)
    success = 0
    failed = 0
    details = []
    for r in reservations:
        ref_id = r.get("ref_id") or ""
        try:
            result = await apply_future_reservation(ref_id, period)
            if result.get("ok"):
                success += 1
                details.append({
                    "userid": r["userid"], "name": r.get("name"), "ok": True,
                    "days": 0 if result.get("skipped") else r["days"],
                    "skipped": result.get("skipped", False),
                    "status": result.get("status"),
                })
            else:
                failed += 1
                msg = result.get("message") or "扣减失败"
                await mark_future_reservation_failed(ref_id, msg)
                details.append({'ref_id': ref_id, 'userid': r['userid'], 'name': r.get('name'), 'ok': False, 'error': msg})
        except Exception as e:
            failed += 1
            msg = str(e)
            await mark_future_reservation_failed(ref_id, msg)
            details.append({'ref_id': ref_id, 'userid': r.get('userid'), 'name': r.get('name'), 'ok': False, 'error': msg})
    await update_cron_run(cron_id, 'failed' if failed else 'success',
                          json.dumps({'period': period, 'details': details}, ensure_ascii=False),
                          total, success, failed, sum(bool(d.get('skipped')) for d in details))
    if failed > 0:
        await send_notify(
            "下月公休预占扣减异常",
            f"### 下月公休预占扣减结果\n- 月份: {period}\n- 总数: {total}\n- 成功: {success}\n- 失败: {failed}\n- 失败详情(前5): {'; '.join((d.get('name') or d.get('userid') or '?') + ':' + d.get('error','') for d in details if not d.get('ok'))[:200]}"
        )
    return {"total": total, "success": success, "failed": failed, "period": period, "details": details}


async def refresh_balances_by_userids(userids):
    """刷新指定人员余额(从leave_balances同步到employees)。不再调钉钉"""
    success = 0
    failed = 0
    for uid in userids:
        try:
            balance = await query_balance(None, uid)
            await update_employee_balance(uid, balance)
            success += 1
        except Exception as e:
            print(f"[RefreshFilter] {uid} 失败: {e}")
            failed += 1
    return {"total": len(userids), "success": success, "failed": failed}


async def fetch_balances(userids):
    """查多人余额并返回{userid:balance},同步employees。从leave_balances读,不再调钉钉"""
    balances = {}
    failed = []
    for uid in userids:
        try:
            balance = await query_balance(None, uid)
            await update_employee_balance(uid, balance)
            balances[uid] = balance
        except Exception as e:
            print(f"[FetchBalance] {uid} 失败: {e}")
            failed.append(uid)
    return {"balances": balances, "failed": failed}


async def adjust_balance_batch(userids, delta_days, reason, operator="admin"):
    """批量调整余额(累加delta),以leave_balances为权威,不推钉钉(凌晨cron统一推)"""
    batch_id = f"batch_adjust_{uuid.uuid4().hex}"
    await create_balance_snapshot(batch_id, "pre_batch_adjust", userids)

    success = 0
    failed = 0
    details = []
    for uid in userids:
        emp = await get_employee_by_userid(uid)
        if not emp:
            failed += 1
            details.append({"userid": uid, "name": "?", "success": False, "message": "员工不存在"})
            continue
        current = await query_balance(None, uid)
        new_balance = current + delta_days
        if new_balance < 0:
            new_balance = 0
        log_id = await add_quota_log({
            "batch_id": batch_id, "userid": uid, "name": emp["name"],
            "old_value": current, "new_value": new_balance, "delta": delta_days,
            "reason": reason, "operator": operator, "status": "pending"
        })
        await set_leave_balance_abs(uid, round(new_balance * 100, 2), emp["name"], reason, "adjust")
        await update_employee_balance(uid, new_balance)
        await update_quota_log_status(log_id, "success")
        success += 1
        details.append({"userid": uid, "name": emp["name"], "success": True, "old": current, "new": new_balance})
    if failed > 0:
        fail_names = [d["name"] for d in details if not d.get("success")]
        await send_notify(
            "批量调整异常",
            f"### 批量余额调整结果\n- 总数: {len(userids)}\n- 成功: {success}\n- 失败: {failed}\n- 失败人员(前5): {', '.join(fail_names[:5])}\n- 操作人: admin"
        )
    return {"total": len(userids), "success": success, "failed": failed, "details": details}


async def dept_adjust_batch(config: dict):
    """按部门/分类/指定人员批量调整额度(cron用)
    config字段:
      depts: [部门名列表]  如 ["No.01店","后勤部"]
      categories: [分类列表] 如 ["hourly","other"]
      userids: [userId列表] 精确指定
      delta: 调整天数(正增负减)
      reason: 原因
    筛选逻辑: depts/categories/userids 取并集(任一命中即纳入)
    """
    depts = config.get("depts", [])
    categories = config.get("categories", [])
    userids_cfg = config.get("userids", [])
    delta = config.get("delta", 0)
    reason = config.get("reason", "定时批量调整")

    employees = await get_all_employees()
    targets = []
    for emp in employees:
        if emp.get("is_disabled") or is_cron_adjust_excluded(emp):
            continue
        hit = False
        if depts and _dept_names(emp).intersection(depts):
            hit = True
        if categories and emp.get("category") in categories:
            hit = True
        if userids_cfg and emp.get("userid") in userids_cfg:
            hit = True
        # 如果三个条件都为空,不调整任何人(安全)
        if hit and (depts or categories or userids_cfg):
            targets.append(emp["userid"])

    if not targets:
        await send_notify("按部门调整-无目标", f"### 批量调整跳过\n筛选条件: depts={depts} categories={categories} userids={userids_cfg}\n未匹配到任何人员,本次不执行调整")
        return {"total": 0, "success": 0, "failed": 0, "skipped": True, "message": "无匹配人员"}

    # 复用已有的批量调整逻辑
    return await adjust_balance_batch(targets, delta, reason, "cron")


async def rollback_adjustment(batch_id: str):
    """回滚某次调整: 委托数据库层统一恢复逻辑，保证同一事务内恢复权威余额、镜像及必要流水。
    保持现有调用方所需的 details/total/success/failed/message/ok 结构。
    """
    return await rollback_snapshot(batch_id, operator="rollback")


# 全局任务进度(进程内)
_task_progress = {}

def get_task_progress(task_id):
    return _task_progress.get(task_id, {"status": "unknown"})


async def refresh_all_balances_async(task_id="default"):
    """异步刷新所有人余额:从leave_balances同步到employees。不再调钉钉"""
    _task_progress[task_id] = {"status": "running", "total": 0, "done": 0, "success": 0, "failed": 0, "current": ""}
    employees = await get_all_employees()
    _task_progress[task_id]["total"] = len(employees)

    success = 0
    failed = 0
    for i, emp in enumerate(employees):
        _task_progress[task_id]["current"] = f"{emp.get('name','')} ({i+1}/{len(employees)})"
        try:
            balance = await query_balance(None, emp["userid"])
            await update_employee_balance(emp["userid"], balance)
            success += 1
        except Exception as e:
            print(f"[Refresh] {emp.get('name')} 失败: {e}")
            failed += 1
        _task_progress[task_id]["done"] = i + 1
        _task_progress[task_id]["success"] = success
        _task_progress[task_id]["failed"] = failed

    _task_progress[task_id]["status"] = "done"
    print(f"[Refresh] 完成 {len(employees)}人 成功{success} 失败{failed}")
    return {"total": len(employees), "success": success, "failed": failed}


async def refresh_all_balances():
    """刷新所有人余额(同步,保留兼容)"""
    return await refresh_all_balances_async("sync")


# ========== 余额调整 ==========



async def adjust_balance(userid, delta_days, reason, operator="admin"):
    """调整余额(累加delta)，以leave_balances为权威，不推钉钉(凌晨cron统一推)"""
    emp = await get_employee_by_userid(userid)
    if not emp:
        return {"success": False, "message": "员工不存在"}

    batch_id = f"adjust_{uuid.uuid4().hex}"
    await create_balance_snapshot(batch_id, "pre_adjust", [userid])

    current = await query_balance(None, userid)
    new_balance = current + delta_days
    if new_balance < 0:
        new_balance = 0

    log_id = await add_quota_log({
        "batch_id": batch_id, "userid": userid, "name": emp["name"],
        "old_value": current, "new_value": new_balance, "delta": delta_days,
        "reason": reason, "operator": operator, "status": "pending"
    })

    # 写 leave_balances(权威) + employees(镜像), 不推钉钉
    await set_leave_balance_abs(userid, round(new_balance * 100, 2), emp["name"], reason, "adjust")
    await update_employee_balance(userid, new_balance)
    await update_quota_log_status(log_id, "success")
    return {"success": True, "message": f"调整成功: {current} → {new_balance}天", "old": current, "new": new_balance}


# 通知接收人(管理员)
NOTIFY_USERID = __import__("os").getenv("DINGTALK_NOTIFY_USERID", "")
ROBOT_CODE = __import__("os").getenv("DINGTALK_ROBOT_CODE", "")


async def send_notify(title: str, content: str):
    """发送钉钉机器人单聊通知给管理员,失败只记日志不抛异常"""
    try:
        cfg = load_config()
        token = await token_manager.get_token(cfg["appKey"], cfg["appSecret"])
        body = {
            "robotCode": ROBOT_CODE,
            "userIds": [NOTIFY_USERID],
            "msgKey": "sampleMarkdown",
            "msgParam": json.dumps({"title": title, "text": content}, ensure_ascii=False)
        }
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post("https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
                json=body, headers={"x-acs-dingtalk-access-token": token})
        d = r.json()
        print(f"[Notify] {title} => {d.get('processQueryKey','')[:20] or d}")
        return True
    except Exception as e:
        print(f"[Notify] 发送失败 {title}: {e}")
        return False


async def _apply_monthly_quota(emp: dict, quota: float, period: str, month_type: str, batch_id: str, absolute: bool = False):
    """月度余额、镜像和幂等流水同事务提交，避免重跑或并发时重复发放。"""
    userid = emp["userid"]
    name = emp.get("name") or userid
    ref_id = f"monthly_assign:{month_type}:{period}:{userid}"
    reason = f"月初发放({month_type})重置为{quota}天" if absolute else f"月初发放({month_type})+{quota}天"
    log_id = await add_quota_log({
        "batch_id": batch_id, "userid": userid, "name": name,
        "reason": reason, "operator": "cron", "status": "pending",
    })
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT 1 FROM balance_transactions WHERE userid=? AND ref_id=? AND action='monthly' LIMIT 1",
                (userid, ref_id),
            )
            if await cursor.fetchone() is not None:
                await db.rollback()
                await update_quota_log_status(log_id, "skipped")
                return False
            kind_sql, kind_params = await _leave_balance_kind_clause(db)
            cursor = await db.execute(
                "SELECT balance FROM leave_balances WHERE userid=? AND period=?" + kind_sql,
                (userid, period) + kind_params,
            )
            row = await cursor.fetchone()
            old_x100 = float(row[0] or 0) if row else 0.0
            new_x100 = round(quota * 100 if absolute else old_x100 + quota * 100, 2)
            delta_x100 = round(new_x100 - old_x100, 2)
            now = datetime.now().isoformat()
            kind_column, kind_value, conflict_target = await _leave_balance_insert_parts(db)
            await db.execute(
                f"INSERT INTO leave_balances (userid, name, balance, period, month_type, updated_at, created_at{kind_column}) "
                f"VALUES (?,?,?,?,?,?,?{kind_value}) ON CONFLICT({conflict_target}) DO UPDATE SET "
                "balance=excluded.balance, name=excluded.name, month_type=excluded.month_type, updated_at=excluded.updated_at",
                (userid, name, new_x100, period, month_type, now, now),
            )
            await _insert_transaction(
                db, userid, name, "monthly", delta_x100, old_x100, new_x100, reason, ref_id,
            )
            await _sync_current_balance(db, userid, period, new_x100)
            await db.execute(
                "UPDATE quota_logs SET old_value=?, new_value=?, delta=?, status='success' WHERE id=?",
                (round(old_x100 / 100, 2), round(new_x100 / 100, 2), round(delta_x100 / 100, 2), log_id),
            )
            await db.commit()
        return True
    except Exception as e:
        await update_quota_log_status(log_id, "failed", str(e))
        raise


async def batch_monthly_assign(month_type="normal"):
    """特殊期首月覆盖、延续月结转；普通月小时工重置5天，其他人员累加。"""
    employees = await get_all_employees()
    period = _current_period()
    special_index = _special_month_index(int(period.split("-")[1]), SPECIAL_MONTHS)
    month_type = _target_month_type(period)

    batch_id = f"monthly_{uuid.uuid4().hex}"
    snap_count = await create_balance_snapshot(batch_id, "pre_monthly")
    print(f"[Batch] 已生成操作前快照: {snap_count}人")
    cron_id = await add_cron_run("monthly_assign", "running", f"批量发放 {month_type}")

    hourly_resets = []
    if special_index is None:
        hourly_employees = [
            emp for emp in employees
            if emp.get("category") == "hourly" and not is_cron_adjust_excluded(emp)
        ]
        try:
            hourly_plan = await prepare_hourly_monthly_resets(period, batch_id, hourly_employees)
        except Exception as e:
            await update_cron_run(cron_id, "failed", f"小时工重置名单准备失败: {e}", len(employees), 0, 1, 0)
            raise
        hourly_resets = hourly_plan["rows"]
    hourly_reset_userids = {row["userid"] for row in hourly_resets}

    total = len({emp["userid"] for emp in employees} | hourly_reset_userids)
    success = 0
    failed = 0
    skipped = 0
    fail_detail = []

    for reset in hourly_resets:
        if reset["status"] == "success":
            skipped += 1
            continue
        try:
            result = await apply_hourly_monthly_reset(period, reset["userid"], 5, month_type)
            if result["idempotent"]:
                skipped += 1
            else:
                success += 1
        except Exception as e:
            failed += 1
            fail_detail.append(f"{reset['name']}: 小时工重置失败 {e}")
            await mark_hourly_monthly_reset_failed(period, reset["userid"], str(e))

    for emp in employees:
        excluded = is_cron_adjust_excluded(emp)
        if excluded or (special_index is not None and special_index > 0):
            try:
                created = await carryover_balance_if_missing(
                    emp["userid"], emp.get("name") or "", period=period,
                    reason_prefix="月度结转" if excluded else "特殊期结转",
                    reason_scope="特殊部门" if excluded else "",
                )
                if created and not excluded:
                    success += 1
                else:
                    skipped += 1
            except Exception as e:
                failed += 1
                fail_detail.append(f"{emp['name']}: 结转失败 {e}")
            continue
        category = emp["category"]
        if category == "hourly" and special_index is None:
            # 首次运行后入职的小时工不加入普通月重跑名单。
            if emp["userid"] not in hourly_reset_userids:
                skipped += 1
            continue
        quota = await get_rule_days(month_type, category)
        if quota == 0 and special_index is None:
            skipped += 1
            continue

        try:
            applied = await _apply_monthly_quota(emp, quota, period, month_type, batch_id, absolute=special_index == 0)
            if applied:
                success += 1
            else:
                skipped += 1
        except Exception as e:
            failed += 1
            fail_detail.append(f"{emp['name']}: {str(e)}")

    status = "success" if failed == 0 else ("partial" if success > 0 else "failed")
    await update_cron_run(cron_id, status, "; ".join(fail_detail[:5]), total, success, failed, skipped)
    if failed > 0:
        await send_notify(
            f"月初发放异常({status})",
            f"### 月初额度发放结果\n- 状态: **{status}**\n- 总数: {total}\n- 成功: {success}\n- 失败: {failed}\n- 跳过: {skipped}\n- 失败详情(前5): {'; '.join(fail_detail[:5]) or '无'}\n- 批次: {batch_id}"
        )
    return {"total": total, "success": success, "failed": failed, "skipped": skipped, "batch_id": batch_id}


async def annual_dept_reset(config: dict = None):
    """每年三月重置特殊部门额度：国网/骑手=99天，蔬果品类=52天。

    这是绝对重置，不是累加；写 leave_balances(×100) + employees.current_balance(天)。
    """
    employees = await get_all_employees()
    targets = []
    for emp in employees:
        if emp.get("is_disabled"):
            continue
        days = annual_reset_days_for_employee(emp)
        if days is not None:
            targets.append((emp, days))

    batch_id = f"annual_reset_{uuid.uuid4().hex}"
    if targets:
        await create_balance_snapshot(batch_id, "pre_annual_reset", [emp["userid"] for emp, _ in targets])
    cron_id = await add_cron_run("annual_dept_reset", "running", "特殊部门年度额度重置")

    success = 0
    failed = 0
    fail_detail = []
    for emp, days in targets:
        try:
            await set_leave_balance_abs(emp["userid"], days * 100, emp["name"], f"年度额度重置({days}天)", "annual_reset")
            await update_employee_balance(emp["userid"], days)
            success += 1
        except Exception as e:
            failed += 1
            fail_detail.append(f"{emp.get('name')}: {e}")

    skipped = len(employees) - len(targets)
    status = "success" if failed == 0 else ("partial" if success > 0 else "failed")
    await update_cron_run(cron_id, status, "; ".join(fail_detail[:5]), len(employees), success, failed, skipped)
    if failed > 0:
        await send_notify("特殊部门年度额度重置异常", f"### 年度额度重置结果\n- 状态: {status}\n- 总数: {len(employees)}\n- 成功: {success}\n- 失败: {failed}\n- 跳过: {skipped}\n- 失败详情(前5): {'; '.join(fail_detail[:5]) or '无'}")
    return {"total": len(employees), "success": success, "failed": failed, "skipped": skipped, "batch_id": batch_id}
