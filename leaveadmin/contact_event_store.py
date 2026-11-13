"""Apply personnel notifications and their receipts in one SQLite transaction."""
import hashlib
import json
import logging
from datetime import datetime

import aiosqlite
import httpx

from leaveadmin import database, gateway_client

LOG = logging.getLogger('leaveadmin.contact_event_store')


class ContactEventConflict(ValueError):
    pass


async def employee_projection(userid):
    # Keep notification projections aligned with the existing contact sync rules.
    from leaveadmin import dingtalk_ops as sync

    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as http:
        user = await gateway_client.user(http, userid)
        departments = await gateway_client.departments(http)
    if user["status"] != "active" or user["deleted_at"] is not None:
        raise ValueError("contact_not_active")
    by_id = {dept["dept_id"]: dept for dept in departments}
    root_id = int(sync.ROOT_DEPT_ID)
    if root_id not in by_id:
        raise ValueError("gateway_root_department_missing")
    scope = sync._department_scope(departments, root_id)
    # Scope always uses the complete gateway user detail, never a change-event fragment.
    dept_ids = user["dept_ids"]
    scoped_ids = [dept_id for dept_id in dept_ids if dept_id in scope]
    if not scoped_ids:
        return None
    name = user["name"]
    title = user.get("title") or ""
    names = [by_id[dept_id]["name"] for dept_id in dept_ids if dept_id in by_id]
    hourly = int(any(keyword in title or keyword in name for keyword in sync.HOURLY_KEYWORDS))
    six_day = int(any(str(dept_id) in {str(value) for value in sync.SIX_DAY_DEPT_IDS} for dept_id in dept_ids))
    is_me = int(userid == sync.MY_USERID)
    category = "me" if is_me else "hourly" if hourly else "six_day" if six_day else "other"
    category = sync.USER_CATEGORY_OVERRIDES.get(userid, category)
    month_type = "special" if datetime.now().month in sync.SPECIAL_MONTHS else "normal"
    disabled = int(sync.BIANWAI_DEPT in names)
    return {
        "userid": userid, "name": name,
        "dept_id": str(scoped_ids[0]), "dept_name": by_id[scoped_ids[0]]["name"],
        "dept_ids_json": json.dumps(dept_ids, ensure_ascii=False),
        "dept_names_json": json.dumps(names, ensure_ascii=False),
        "job_title": title, "hired_date": sync._normalize_hired_date(user.get("hired_date")),
        "is_hourly": hourly, "is_six_day": six_day, "is_me": is_me,
        "category": category, "default_quota": await database.get_rule_days(month_type, category),
        "is_disabled": disabled, "disabled_reason": "dept:编外" if disabled else "",
    }


async def _upsert_projection(db, employee):
    # upsert_employee owns its connection/commit; use this connection so receipt and
    # employee changes cannot commit separately. Balances and quotas are not issued here.
    now = datetime.now().isoformat()
    values = {**employee, "synced_at": now, "updated_at": now}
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


async def apply_contact_event(event):
    content = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(content.encode()).hexdigest()
    key = (event["corp_id"], event["event_id"], event["userid"])
    async with aiosqlite.connect(database.DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS contact_event_receipts (
                corp_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                userid TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                event_type TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                PRIMARY KEY (corp_id, event_id, userid)
            )
        """)
        await db.commit()

        async def duplicate():
            async with db.execute(
                "SELECT payload_sha256 FROM contact_event_receipts WHERE corp_id=? AND event_id=? AND userid=?", key
            ) as cursor:
                receipt = await cursor.fetchone()
            if receipt is None:
                return False
            if receipt[0] != digest:
                raise ContactEventConflict("contact_event_conflict")
            return True

        if await duplicate():
            return {"accepted": True, "duplicate": True}
        # Do not hold a SQLite write lock during a contact service request.
        employee = None
        if event["event_type"] != "user_leave_org":
            employee = await employee_projection(event["userid"])
        await db.execute("BEGIN IMMEDIATE")
        try:
            if await duplicate():
                await db.rollback()
                return {"accepted": True, "duplicate": True}
            if event["event_type"] == "user_leave_org":
                # Future reservations and requests deliberately survive departure.
                removed = {}
                for table in ("leave_balances", "balance_transactions", "quota_logs", "balance_snapshots", "employees"):
                    cursor = await db.execute(f"DELETE FROM {table} WHERE userid=?", (event["userid"],))
                    removed[table] = cursor.rowcount
                LOG.warning(
                    'contact_user_leave_org_deleted userid=%s event_id=%s removed=%s',
                    event["userid"], event["event_id"],
                    ','.join('%s:%s' % item for item in removed.items()))
            elif employee is None:
                # Out-of-scope is normal: never delete or disable on scope exclusion.
                # Preserve an existing manual disable reason for a later return to scope.
                await db.execute(
                    "UPDATE employees SET disabled_reason=CASE "
                    "WHEN is_disabled=0 OR disabled_reason='sync_absent' THEN 'sync_absent' "
                    "ELSE disabled_reason END, updated_at=? WHERE userid=?",
                    (datetime.now().isoformat(), event["userid"]),
                )
            else:
                await _upsert_projection(db, employee)
            await db.execute(
                "INSERT INTO contact_event_receipts (corp_id,event_id,userid,payload_sha256,event_type,applied_at) VALUES (?,?,?,?,?,?)",
                (*key, digest, event["event_type"], datetime.now().isoformat()),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return {"accepted": True, "duplicate": False}
