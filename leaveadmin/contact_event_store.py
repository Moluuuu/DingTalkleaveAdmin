"""Apply personnel notifications and their receipts in one SQLite transaction."""
import hashlib
import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiosqlite
import httpx

from leaveadmin import database, gateway_client

LOG = logging.getLogger('leaveadmin.contact_event_store')
# A slow lookup or lock wait must not authorize deletion from an old sample.
_DEPARTURE_SAMPLE_MAX_AGE = 5.0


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
    departments = [dept for dept in departments if dept["deleted_at"] is None]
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
    month_type = sync._target_month_type(sync._current_period_sync())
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


def _departure_retry(event_key, reason):
    LOG.warning('contact_departure_retry event_key=%s reason=%s', event_key, reason)
    return ValueError("contact_departure_unavailable")


async def _departure_status(event, event_key):
    try:
        # Gateway HMAC credentials scope the tenant; the receiver already checks corp_id.
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as http:
            user = await gateway_client.user(http, event["userid"])
        gateway_client._validate_user(user)
        if user["userid"] != event["userid"] or user.get("corp_id", event["corp_id"]) != event["corp_id"]:
            raise _departure_retry(event_key, "identity_mismatch")
        deleted = user["deleted_at"]
        if deleted is not None:
            if not isinstance(deleted, str) or not deleted:
                raise _departure_retry(event_key, "invalid_state")
            datetime.fromisoformat(deleted.replace("Z", "+00:00"))
        if user["status"] == "active" and deleted is None:
            return "active"
        if user["status"] == "resigned":
            return "resigned"
        raise _departure_retry(event_key, "conflicting_state")
    except (ValueError, httpx.HTTPError, TypeError, KeyError) as exc:
        # Never log exception text: upstream errors may contain response bodies/headers.
        if exc.args == ("contact_departure_unavailable",):
            raise
        reason = {
            "gateway_http_404": "not_found",
            "gateway_contact_mismatch": "identity_mismatch",
            "gateway_bad_contact": "invalid_response",
            "gateway_transport_error": "transport_error",
        }.get(exc.args[0] if exc.args and isinstance(exc.args[0], str) else "", "gateway_unavailable")
        raise _departure_retry(event_key, reason) from None


async def _employee_snapshot(db, userid):
    async with db.execute("SELECT rowid,* FROM employees WHERE userid=?", (userid,)) as cursor:
        return await cursor.fetchone()


async def apply_contact_event(event):
    content = json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(content.encode()).hexdigest()
    key = (event["corp_id"], event["event_id"], event["userid"])
    event_key = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
    departure = event["event_type"] == "user_leave_org"
    removed = None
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
                removed_counts TEXT,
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
        # All gateway calls finish before BEGIN IMMEDIATE, including departures.
        employee = None
        if departure:
            before = await _employee_snapshot(db, event["userid"])
            sampled_at = time.monotonic()
            status = await _departure_status(event, event_key)
        else:
            employee = await employee_projection(event["userid"])
        await db.execute("BEGIN IMMEDIATE")
        try:
            if await duplicate():
                await db.rollback()
                return {"accepted": True, "duplicate": True}
            if departure:
                if status == "resigned":
                    fresh = await _employee_snapshot(db, event["userid"])
                    if fresh != before:
                        raise _departure_retry(event_key, "local_employee_changed")
                    if time.monotonic() - sampled_at > _DEPARTURE_SAMPLE_MAX_AGE:
                        raise _departure_retry(event_key, "stale_sample")
                    # An old receipt table must not allow an unaudited deletion.
                    async with db.execute("PRAGMA table_info(contact_event_receipts)") as cursor:
                        columns = await cursor.fetchall()
                    if not any(column[1] == "removed_counts" for column in columns):
                        raise _departure_retry(event_key, "receipt_audit_unavailable")
                    # Future reservations and requests deliberately survive departure.
                    removed = {}
                    for table in ("leave_balances", "balance_transactions", "quota_logs", "balance_snapshots", "employees"):
                        cursor = await db.execute(f"DELETE FROM {table} WHERE userid=?", (event["userid"],))
                        removed[table] = cursor.rowcount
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
                from leaveadmin import dingtalk_ops as sync
                is_new = await sync._upsert_contact_projection(db, employee)
                is_entry = event["event_type"] == "user_add_org"
                received_at = event.get("foundation_received_at") if is_entry else None
                if received_at:
                    # A missing date in the entry event must not fall back to a retained mirror date.
                    entry_date = event["entry_hired_date"] or datetime.fromisoformat(
                        received_at.replace("Z", "+00:00")
                    ).astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
                else:
                    entry_date = None
                    if (is_entry or is_new) and not employee["hired_date"]:
                        LOG.warning("contact_balance_init_skipped event_key=%s reason=missing_entry_date", event_key)
                if is_new or received_at:
                    await sync.init_employee_balance(
                        event["userid"], employee["category"], employee["default_quota"],
                        db=db, entry_date=entry_date,
                    )
            receipt = (*key, digest, event["event_type"], datetime.now().isoformat())
            if removed is None:
                await db.execute(
                    "INSERT INTO contact_event_receipts "
                    "(corp_id,event_id,userid,payload_sha256,event_type,applied_at) VALUES (?,?,?,?,?,?)",
                    receipt,
                )
            else:
                await db.execute(
                    "INSERT INTO contact_event_receipts "
                    "(corp_id,event_id,userid,payload_sha256,event_type,applied_at,removed_counts) VALUES (?,?,?,?,?,?,?)",
                    (*receipt, json.dumps(removed, separators=(",", ":"))),
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        # Only a successful commit may produce a terminal outcome log.
        if departure:
            if removed is not None:
                LOG.warning(
                    'contact_user_leave_org_deleted event_key=%s committed=true removed=%s',
                    event_key, ','.join('%s:%s' % item for item in removed.items()),
                )
            else:
                LOG.warning('contact_user_leave_org_stale_not_deleted event_key=%s committed=true', event_key)
    return {"accepted": True, "duplicate": False}
