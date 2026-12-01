"""Annual period rules and transactional ledger receipts (no public tables or mirror)."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from fastapi import HTTPException

KIND = "annual"
ACTOR = "shared_admin"
BATCH_PREFIX = "annual-admin-v1:"
LEGACY_SCHEMA = "annual-admin/v1"
RECEIPT_SCHEMA = "annual-admin/v2"
MAX_EXACT_UNITS = 2**53 - 1
IMAGE_COLUMNS = ("userid", "name", "balance", "period", "month_type", "updated_at", "created_at", "kind")
_BATCH = re.compile(re.escape(BATCH_PREFIX) + r"([0-9]{4}):(?:[0-9a-f]{32}|(adjust|rollback):[0-9a-f]{64})")


def _fail(status: int, code: str, message: str, **details):
    raise HTTPException(status_code=status, detail={"code": code, "message": message, **details})


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


async def _rows(db, sql: str, params=()) -> list[dict]:
    async with db.execute(sql, params) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


def period_dates(year: int) -> dict:
    end_day = monthrange(year + 1, 2)[1]
    return {"start": f"{year:04d}-03-01", "end": f"{year + 1:04d}-02-{end_day:02d}"}


def current_period(now=None) -> dict:
    shanghai = ZoneInfo("Asia/Shanghai")
    if now is None:
        local = datetime.now(shanghai)
    else:
        local = now.astimezone(shanghai) if now.tzinfo else now.replace(tzinfo=shanghai)
    year = local.year - (local.month < 3)
    return {"year": year, **period_dates(year)}


def require_current(year: str, *, preview: bool = False):
    period = current_period()
    if year != f"{period['year']:04d}":
        _fail(409, "annual_preview_stale" if preview else "annual_period_changed",
              "当前账期已切换，请刷新后重新预览" if preview else "当前账期已切换，请刷新后重新调整",
              current_period=period)


def _amount_units(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("余额必须为非负数字，最多两位小数")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError("余额必须为有限的非负数字")
        # This is the REAL column's exact-integer limit, not a leave policy cap.
        if amount > Decimal(MAX_EXACT_UNITS) / 100:
            raise ValueError("余额超出现有数据库的精确存储能力")
        cents = amount.quantize(Decimal("0.01"))
        if cents != amount:
            raise ValueError("余额最多两位小数，不自动舍入")
        return int(cents * 100)
    except InvalidOperation as exc:
        raise ValueError("余额必须为非负数字，最多两位小数") from exc


def _is_balance(value):
    return type(value) in (int, float) and math.isfinite(value)


def _valid_stored_balance(value):
    if not _is_balance(value):
        _fail(409, "annual_state_invalid", "既有年假余额无效，需先核对账本")
    return value


async def balance_rows(db, year: str) -> list[dict]:
    columns = ", ".join(IMAGE_COLUMNS)
    return await _rows(db, f"SELECT {columns} FROM leave_balances WHERE period=? AND kind=? ORDER BY userid", (year, KIND))


def new_image(year: str, userid: str, name: str, units: int, now: str, before: dict | None) -> dict:
    return dict(userid=userid, name=name, balance=units, period=year, kind=KIND, updated_at=now,
                month_type=before["month_type"] if before else None, created_at=before["created_at"] if before else now)


async def apply_images(db, year: str, before: dict, after: dict) -> dict:
    inserts, updates, deletes = [], [], []
    for uid, image in after.items():
        if image is None:
            deletes.append((uid, year, KIND))
        elif before[uid] is None:
            inserts.append(tuple(image[key] for key in IMAGE_COLUMNS))
        else:
            updates.append((image["name"], image["balance"], image["month_type"], image["updated_at"],
                            image["created_at"], uid, year, KIND))
    if inserts:
        await db.executemany("""INSERT INTO leave_balances
            (userid,name,balance,period,month_type,updated_at,created_at,kind) VALUES (?,?,?,?,?,?,?,?)""", inserts)
    if updates:
        await db.executemany("""UPDATE leave_balances SET name=?,balance=?,month_type=?,updated_at=?,created_at=?
            WHERE userid=? AND period=? AND kind=?""", updates)
    if deletes:
        await db.executemany("DELETE FROM leave_balances WHERE userid=? AND period=? AND kind=?", deletes)
    if not after:
        return {}
    live = {row["userid"]: row for row in await balance_rows(db, year)}
    written = {uid: live.get(uid) for uid in after}
    if written != after:
        _fail(409, "annual_state_invalid", "年假余额写入结果与计划不一致，整批未保存")
    return written


def adjustment_id(year: str, request_id: str) -> str:
    return f"{BATCH_PREFIX}{year}:adjust:{_digest(request_id)}"


def _rollback_id(year: str, source_batch_id: str) -> str:
    return f"{BATCH_PREFIX}{year}:rollback:{_digest(source_batch_id)}"


async def save_receipt(db, *, batch_id: str, year: str, now: str, action: str,
                       before: dict, after: dict, summary: dict, **metadata):
    if before.keys() != after.keys() or not _images_valid(before, year) or not _images_valid(after, year):
        _fail(409, "annual_state_invalid", "不能核验年假账本的完整行，整批未保存")
    receipt = dict(schema=RECEIPT_SCHEMA, kind=KIND, batch_id=batch_id, year=year, action=action,
                   operator=ACTOR, created_at=now, before=before, after=after, summary=summary, **metadata)
    receipt["receipt_digest"] = _digest(receipt)
    await db.execute("""INSERT INTO quota_logs
        (batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at,kind)
        VALUES (?, '', '', NULL, NULL, NULL, ?, ?, 'success', '', ?, ?)""",
        (batch_id, _canonical(receipt).decode("utf-8"), ACTOR, now, KIND))


def _batch_scope(batch_id) -> tuple[str | None, str | None]:
    match = _BATCH.fullmatch(batch_id) if isinstance(batch_id, str) else None
    if match is None or match[1] == "0000":
        return None, None
    return match[1], match[2] or "import"


def _images_valid(images: dict, year: str) -> bool:
    return all(isinstance(uid, str) and uid and (image is None or (
        isinstance(image, dict) and image.keys() == set(IMAGE_COLUMNS)
        and image["userid"] == uid and image["period"] == year and image["kind"] == KIND
        and _is_balance(image["balance"])
        and all(image[key] is None or isinstance(image[key], str)
                for key in ("name", "month_type", "updated_at", "created_at"))
    )) for uid, image in images.items())


def read_receipt(record: dict) -> dict | None:
    year, action = _batch_scope(record["batch_id"])
    if year is None or record["kind"] != KIND or record["status"] != "success":
        return None
    try:
        receipt = json.loads(record["reason"])
        if (receipt["year"] != year or receipt["batch_id"] != record["batch_id"]
                or receipt["kind"] != KIND or not isinstance(receipt["summary"], dict)):
            return None
        if action == "import" and (not isinstance(receipt["actions"], dict)
                                   or not isinstance(receipt["unmatched"], list)
                                   or not re.fullmatch(r"[0-9a-f]{64}", receipt["preview_digest"])):
            return None
        if receipt["schema"] == LEGACY_SCHEMA:
            if action != "import" or not isinstance(receipt["before"], list) or not isinstance(receipt["absent_userids"], list):
                return None
            return {**receipt, "action": "import"}
        if (receipt["schema"] != RECEIPT_SCHEMA or receipt["action"] != action
                or receipt["operator"] != record["operator"] or receipt["created_at"] != record["created_at"]):
            return None
        checksum = receipt.pop("receipt_digest")
        if not hmac.compare_digest(checksum, _digest(receipt)):
            return None
        before, after = receipt["before"], receipt["after"]
        if (not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys()
                or not _images_valid(before, year) or not _images_valid(after, year)):
            return None
        if action == "rollback" and record["batch_id"] != _rollback_id(year, receipt["source_batch_id"]):
            return None
        return receipt
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None


def audit_invalid():
    _fail(409, "annual_audit_invalid", "年假批次凭据异常，需核对后再操作")


async def _audit(db):
    records = await _rows(db, "SELECT * FROM quota_logs WHERE kind=? ORDER BY id DESC", (KIND,))
    counts = Counter(record["batch_id"] for record in records)
    return [(record, _batch_scope(record["batch_id"])[0],
             read_receipt(record) if counts[record["batch_id"]] == 1 else None) for record in records]


_LEGACY = ("annual_rollback_legacy", "首版导入没有可核验的完整写后行，不能安全回滚")
_UNVERIFIED = ("annual_audit_invalid", "存在不能核验的年假批次，不能安全回滚")
_CONFLICT = ("annual_rollback_conflict", "原批次人员之后有年假变更或当前账本与写后记录不符，整批不能回滚")


def _rollback_issue(receipt: dict, live: dict, later_userids: set, unverified: bool):
    if receipt["schema"] == LEGACY_SCHEMA:
        return _LEGACY
    if receipt["action"] == "rollback":
        return ("annual_rollback_unsupported", "回滚记录不支持再次回滚")
    after = receipt["after"]
    if not after:
        return ("annual_rollback_empty", "原批次未涉及任何余额行")
    if unverified:
        return _UNVERIFIED
    if later_userids.intersection(after) or any(live.get(uid) != image for uid, image in after.items()):
        return _CONFLICT
    return None


async def history(db, year: str | None, *, snapshots: bool) -> dict:
    rows, live, later, uncertain = [], {}, defaultdict(set), set()
    for record, origin, receipt in await _audit(db):
        if origin is None or (year is not None and origin != year):
            if origin is None:
                uncertain.add(None)
            continue
        is_complete = receipt is not None and receipt["schema"] == RECEIPT_SCHEMA
        if is_complete and origin not in live:
            live[origin] = {row["userid"]: row for row in await balance_rows(db, origin)}
        issue = (_rollback_issue(receipt, live.get(origin, {}), later[origin],
                                 origin in uncertain or None in uncertain) if receipt is not None else _UNVERIFIED)
        if is_complete:
            later[origin].update(receipt["after"])
        else:
            uncertain.add(origin)
        if receipt is None:
            dates = {"start": None, "end": None}
        elif is_complete:
            dates = period_dates(int(origin))
        else:
            # The first version imported by calendar year, not the March accounting period.
            dates = {"start": f"{origin}-01-01", "end": f"{origin}-12-31"}
        item = dict(year=origin, **dates, kind=KIND, batch_id=record["batch_id"],
                    operator=record["operator"], created_at=record["created_at"], rollbackable=issue is None,
                    rollback_reason=issue[1] if issue else "")
        if receipt is not None:
            item.update(action=receipt["action"], summary=receipt["summary"])
            for key in ("operation", "reason", "source_batch_id", "days_units"):
                if key in receipt:
                    item[key] = receipt[key]
            if snapshots:
                before = receipt["before"]
                if is_complete:
                    item.update(before=[image for image in before.values() if image is not None],
                                absent_userids=[uid for uid, image in before.items() if image is None])
                else:
                    item.update(before=before, absent_userids=receipt["absent_userids"])
            else:
                item.update(actions=receipt.get("actions", {}), unmatched=receipt.get("unmatched", []))
        else:
            item.update(action=_batch_scope(record["batch_id"])[1], summary={})
        rows.append(item)
    return {"rows": rows}


async def enabled_employees_clause(db):
    columns = await _rows(db, "PRAGMA table_info(employees)")
    return "WHERE COALESCE(e.is_disabled, 0) = 0" if any(row["name"] == "is_disabled" for row in columns) else ""


async def adjust(db, year: str, payload: dict) -> dict:
    userids = payload.get("userids")
    if (not isinstance(userids, list) or not userids
            or any(not isinstance(uid, str) or not uid or uid != uid.strip() for uid in userids)
            or len(userids) != len(set(userids))):
        _fail(422, "annual_adjust_invalid", "请指定非空且不重复的员工 userid")
    operation, request_id, reason = payload.get("operation"), payload.get("request_id"), payload.get("reason", "")
    if operation not in ("add", "subtract", "set") or not isinstance(reason, str):
        _fail(422, "annual_adjust_invalid", "调整方式或原因无效")
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
        _fail(422, "annual_adjust_invalid", "缺少有效的调整请求编号")
    try:
        units = _amount_units(payload.get("days"))
    except ValueError as exc:
        _fail(422, "annual_adjust_invalid", str(exc))
    userids = sorted(userids)
    request_digest = _digest(dict(userids=userids, operation=operation, days_units=units, reason=reason))
    batch_id = adjustment_id(year, request_id)
    existing = await _rows(db, "SELECT * FROM quota_logs WHERE kind=? AND batch_id=?", (KIND, batch_id))
    if existing:
        saved = read_receipt(existing[0]) if len(existing) == 1 else None
        if saved is None or not isinstance(saved.get("request_digest"), str):
            audit_invalid()
        if saved["request_digest"] != request_digest:
            _fail(409, "annual_request_mismatch", "请求编号已经用于不同的调整，请先核对原批次")
        return dict(batch_id=batch_id, duplicate=True, kind=KIND, year=year, summary=saved["summary"])

    require_current(year)
    if not reason.strip() or (units == 0 and operation != "set"):
        _fail(422, "annual_adjust_invalid", "调整原因不能为空，只有设为允许零天")
    enabled = await enabled_employees_clause(db)
    employees = {row["userid"]: row["name"] for row in await _rows(
        db, f"SELECT e.userid, e.name FROM employees e {enabled}",
    )}
    ineligible = [uid for uid in userids if uid not in employees]
    if ineligible:
        _fail(422, "annual_people_missing", "存在未启用或无法匹配的员工，整批未调整", userids=ineligible)
    old = {row["userid"]: row for row in await balance_rows(db, year)}
    before = {uid: old.get(uid) for uid in userids}
    after = {}
    now = datetime.now(timezone.utc).isoformat()
    for uid, image in before.items():
        balance = _valid_stored_balance(image["balance"]) if image is not None else 0
        if not 0 <= balance <= MAX_EXACT_UNITS or int(balance) != balance:
            _fail(409, "annual_state_invalid", "既有年假余额不是可精确调整的非负整数单位，需先核对账本")
        if operation == "add":
            new_units = int(balance) + units
        elif operation == "subtract":
            new_units = max(int(balance) - units, 0)
        else:
            new_units = units
        if new_units > MAX_EXACT_UNITS:
            _fail(422, "annual_adjust_invalid", "调整后余额超出现有数据库的精确存储能力，整批未调整")
        after[uid] = new_image(year, uid, employees[uid] or uid, new_units, now, image)
    actual_after = await apply_images(db, year, before, after)
    summary = {"adjusted_count": len(userids)}
    await save_receipt(db, batch_id=batch_id, year=year, now=now, action="adjust", before=before, after=actual_after,
                       summary=summary, operation=operation, reason=reason, days_units=units, request_digest=request_digest)
    require_current(year)
    return dict(batch_id=batch_id, duplicate=False, kind=KIND, year=year, summary=summary)


async def rollback(db, year: str, batch_id: str, now: str) -> dict:
    origin, _ = _batch_scope(batch_id)
    if origin != year:
        _fail(409, "annual_rollback_period_mismatch", "请求账期与原批次不一致")
    records = await _audit(db)
    source = next((entry for entry in records if entry[0]["batch_id"] == batch_id), None)
    if source is None:
        _fail(404, "annual_batch_not_found", "未找到该年假批次")
    record, _, receipt = source
    if receipt is None:
        audit_invalid()
    if receipt["schema"] == LEGACY_SCHEMA or receipt["action"] == "rollback" or not receipt["after"]:
        code, message = _rollback_issue(receipt, {}, set(), False)
        _fail(409, code, message)
    rollback_id = _rollback_id(year, batch_id)
    duplicate = next((entry for entry in records if entry[0]["batch_id"] == rollback_id), None)
    before, after = receipt["after"], receipt["before"]
    if duplicate is not None:
        duplicate_record, _, saved = duplicate
        if (saved is None or duplicate_record["id"] <= record["id"] or saved["source_batch_id"] != batch_id
                or saved["before"] != before or saved["after"] != after):
            audit_invalid()
        return dict(batch_id=rollback_id, source_batch_id=batch_id, duplicate=True,
                    kind=KIND, year=year, summary=saved["summary"])

    later_userids, unverified = set(), False
    for other, other_year, intervening in records:
        if other["id"] <= record["id"]:
            break
        if other_year is None or (other_year == year and (intervening is None or intervening["schema"] == LEGACY_SCHEMA)):
            unverified = True
        elif other_year == year:
            later_userids.update(intervening["after"])
    live = {row["userid"]: row for row in await balance_rows(db, year)}
    issue = _rollback_issue(receipt, live, later_userids, unverified)
    if issue:
        _fail(409, *issue)
    actual_after = await apply_images(db, year, before, after)
    summary = {"restored_count": len(after)}
    await save_receipt(db, batch_id=rollback_id, year=year, now=now, action="rollback",
                       before=before, after=actual_after, summary=summary, source_batch_id=batch_id)
    return dict(batch_id=rollback_id, source_batch_id=batch_id, duplicate=False, kind=KIND, year=year, summary=summary)
