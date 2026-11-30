"""Annual-only administration; mount ``router`` behind main's X-Auth middleware.

A committed quota_logs row is both the durable receipt and the before-image backup.
Keeping annual backups out of balance_snapshots prevents legacy public cleanup and
rollback code from expiring or restoring them. No schema changes or public mirrors.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import math
import re
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree.ElementTree import ParseError

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException
from starlette.concurrency import run_in_threadpool

from leaveadmin import database
from leaveadmin.env import admin_password


KIND = "annual"
ACTOR = "shared_admin"
SCHEMA = "annual-admin/v1"
BATCH_PREFIX = "annual-admin-v1:"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_ROWS = 100_000
MAX_EXACT_UNITS = 2**53 - 1
PREVIEW_LIFETIME = 30 * 60
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
router = APIRouter(prefix="/api/admin/annual")


def _fail(status: int, code: str, message: str, **details):
    raise HTTPException(status_code=status, detail={"code": code, "message": message, **details})


def _year(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}", value) or value == "0000":
        _fail(422, "annual_year_invalid", "年度必须为 YYYY（0001–9999）")
    return value


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _key() -> bytes:
    # Domain-separated from authentication; never send or persist the shared password.
    secret = os.getenv("LEAVEADMIN_ANNUAL_PREVIEW_SECRET", "")
    if len(secret.strip()) < 32 or hmac.compare_digest(secret.encode(), admin_password().encode()):
        _fail(503, "annual_preview_unavailable", "年假导入签名尚未配置")
    return hmac.digest(secret.encode(), b"leaveadmin:annual-preview:v1", "sha256")


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _sign(claims: dict) -> str:
    payload = _b64(_canonical(claims))
    return payload + "." + _b64(hmac.digest(_key(), payload.encode("ascii"), "sha256"))


def _verify(token: str) -> dict:
    if not token or len(token) > 4096:
        _fail(409, "annual_preview_invalid", "请先重新预览")
    try:
        payload, signature = token.split(".")
        expected = hmac.digest(_key(), payload.encode("ascii"), "sha256")
        if not hmac.compare_digest(_unb64(signature), expected):
            raise ValueError("signature")
        claims = json.loads(_unb64(payload))
        if (
            not isinstance(claims, dict)
            or claims.get("v") != 1
            or claims.get("actor") != ACTOR
            or not isinstance(claims.get("nonce"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", claims["nonce"])
            or not isinstance(claims.get("year"), str)
            or not re.fullmatch(r"[0-9]{4}", claims["year"])
            or type(claims.get("issued_at")) is not int
            or type(claims.get("requires_continue")) is not bool
            or any(not isinstance(claims.get(key), str) or not re.fullmatch(r"[0-9a-f]{64}", claims[key])
                   for key in ("file_hash", "fingerprint"))
        ):
            raise ValueError("claims")
        return claims
    except (ValueError, TypeError, UnicodeError):
        _fail(409, "annual_preview_invalid", "预览凭证无效，请重新预览")


async def _require_admin(request: Request):
    # The same shared-admin permission as main; a preview token is not authentication.
    supplied = request.headers.get("X-Auth", "").encode("utf-8")
    if not hmac.compare_digest(supplied, admin_password().encode("utf-8")):
        _fail(401, "unauthorized", "未授权")


# Keep the authentication boundary even when this router is mounted in isolation.
router.dependencies.append(Depends(_require_admin))


@asynccontextmanager
async def _connection(*, write: bool = False):
    path = Path(database.DB_PATH).resolve()
    async with aiosqlite.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=5) as db:
        db.row_factory = aiosqlite.Row
        yield db


async def _rows(db, sql: str, params=()) -> list[dict]:
    async with db.execute(sql, params) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def _require_schema(db):
    # Fail closed on an unmigrated database; no public-default fallback for annual data.
    balances = await _rows(db, "PRAGMA table_info(leave_balances)")
    logs = await _rows(db, "PRAGMA table_info(quota_logs)")
    balance_columns = {row["name"] for row in balances}
    log_columns = {row["name"] for row in logs}
    primary_key = [row["name"] for row in sorted(balances, key=lambda row: row["pk"]) if row["pk"]]
    if (
        not {"userid", "period", "kind", "balance", "name", "created_at", "updated_at", "month_type"} <= balance_columns
        or set(primary_key) != {"userid", "period", "kind"}
        or not {"id", "batch_id", "kind", "reason", "operator", "status", "created_at"} <= log_columns
    ):
        _fail(409, "annual_schema_required", "当前数据库尚不支持隔离的年假账本，请先由主线程核验迁移状态")


async def _upload(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_UPLOAD_BYTES:
            _fail(413, "annual_file_too_large", "Excel 文件不能超过 10 MiB")
    if not body:
        _fail(422, "annual_import_invalid", "请选择非空的 xlsx 文件")
    return bytes(body)


def _amount_units(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ValueError("余额必须为非负数字，最多两位小数")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError("余额必须为有限的非负数字")
        # This is the existing REAL column's exact-integer limit, not a leave policy cap.
        if amount > Decimal(MAX_EXACT_UNITS) / 100:
            raise ValueError("余额超出现有数据库的精确存储能力")
        cents = amount.quantize(Decimal("0.01"))
        if cents != amount:
            raise ValueError("余额最多两位小数，不自动舍入")
        return int(cents * 100)
    except InvalidOperation as exc:
        raise ValueError("余额必须为非负数字，最多两位小数") from exc


def _parse_workbook(raw: bytes) -> list[dict]:
    errors = []
    entries = []
    seen = {}
    workbook = None
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            files = archive.infolist()
            if len(files) > 1000 or sum(item.file_size for item in files) > MAX_EXPANDED_BYTES:
                _fail(413, "annual_file_too_large", "Excel 解压后的内容过大")
        workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        if len(workbook.sheetnames) != 1 or len(workbook.worksheets) != 1:
            _fail(422, "annual_import_invalid", "工作簿必须只有一张数据表")
        sheet = workbook.worksheets[0]
        # Do not trust Excel's cached used-range metadata to omit actual XML rows.
        sheet.reset_dimensions()
        iterator = sheet.iter_rows()
        header = next(iterator, ())
        if (
            len(header) < 2
            or [cell.value for cell in header[:2]] != ["userid", "余额(天)"]
            or any(cell.value is not None for cell in header[2:])
        ):
            _fail(422, "annual_import_invalid", "表头必须依次为 userid、余额(天)", errors=[{"row": 1, "code": "invalid_header"}])
        for number, cells in enumerate(iterator, start=2):
            if number > MAX_ROWS + 1:
                _fail(413, "annual_file_too_large", "Excel 最多支持 100000 个数据行")
            values = [cell.value for cell in cells]
            if all(value is None for value in values):
                continue
            if len(cells) < 2 or any(value is not None for value in values[2:]):
                errors.append({"row": number, "code": "invalid_columns", "message": "每行只允许 userid 和余额两列"})
                continue
            uid_cell, balance_cell = cells[:2]
            uid = uid_cell.value
            if (
                uid_cell.data_type == "f" or not isinstance(uid, str)
                or not uid or uid != uid.strip()
            ):
                errors.append({"row": number, "field": "userid", "code": "invalid_userid", "message": "userid 必须为无首尾空白的文本；数字不能猜测补零"})
                continue
            if uid in seen:
                errors.append({"row": number, "field": "userid", "code": "duplicate_userid", "first_row": seen[uid]})
                continue
            seen[uid] = number
            try:
                if balance_cell.data_type in ("f", "e"):
                    raise ValueError("余额不能使用公式或错误单元格")
                units = _amount_units(balance_cell.value)
            except ValueError as exc:
                errors.append({"row": number, "field": "余额(天)", "code": "invalid_amount", "message": str(exc)})
                continue
            entries.append({"row": number, "userid": uid, "balance_units": units})
        if errors:
            _fail(422, "annual_import_invalid", "Excel 结构或数据有误，整批未导入", errors=errors[:100], error_count=len(errors))
        if not entries:
            _fail(422, "annual_import_invalid", "不能使用空名单执行全量覆盖")
        return entries
    except (zipfile.BadZipFile, InvalidFileException, ParseError, KeyError, OSError, ValueError, TypeError):
        _fail(422, "annual_import_invalid", "无法读取 xlsx 文件，请使用提供的模板")
    finally:
        if workbook is not None:
            workbook.close()


def _valid_stored_balance(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        _fail(409, "annual_state_invalid", "既有年假余额无效，需先核对账本")
    return value


async def _plan(db, year: str, entries: list[dict]) -> tuple[dict, list[dict], str]:
    before = await _rows(db, "SELECT * FROM leave_balances WHERE period=? AND kind=? ORDER BY userid", (year, KIND))
    old = {row["userid"]: row for row in before}
    for row in before:
        _valid_stored_balance(row["balance"])
    affected = set(old) | {entry["userid"] for entry in entries}
    # Read once, then retain only affected identities (including negative matches).
    employees = {row["userid"]: row for row in await _rows(db, "SELECT userid, name FROM employees") if row["userid"] in affected}
    inserts, updates, unmatched = [], [], []
    matched = set()
    for entry in entries:
        uid = entry["userid"]
        employee = employees.get(uid)
        if employee is None:
            unmatched.append({"row": entry["row"], "userid": uid})
            continue
        matched.add(uid)
        item = {
            "userid": uid, "name": employee["name"] or uid, "row": entry["row"],
            "before_units": old[uid]["balance"] if uid in old else None,
            "after_units": entry["balance_units"],
        }
        (updates if uid in old else inserts).append(item)
    clears = [
        {"userid": row["userid"], "name": (employees.get(row["userid"], {}).get("name") or row["name"] or row["userid"]),
         "row": None, "before_units": row["balance"], "after_units": 0}
        for row in before if row["userid"] not in matched
    ]
    plan = {
        "kind": KIND, "year": year, "inserts": inserts, "updates": updates,
        "clears": clears, "unmatched": unmatched, "requires_continue": bool(unmatched),
        "summary": {
            "input_count": len(entries), "matched_count": len(matched), "unmatched_count": len(unmatched),
            "insert_count": len(inserts), "update_count": len(updates), "clear_count": len(clears),
        },
    }
    # Include the latest annual audit sequence: even an intervening no-effect import
    # (or balances changing away and back) invalidates an uncommitted old preview.
    latest = await _rows(
        db, "SELECT id, batch_id FROM quota_logs WHERE kind=? AND batch_id GLOB ? ORDER BY id DESC LIMIT 1",
        (KIND, f"{BATCH_PREFIX}{year}:*"),
    )
    fingerprint = _digest({"plan": plan, "latest_annual_batch": latest})
    return plan, before, fingerprint


def _batch_id(claims: dict) -> str:
    return f"{BATCH_PREFIX}{claims['year']}:{claims['nonce']}"


def _read_receipt(row: dict, year: str) -> dict:
    try:
        receipt = json.loads(row["reason"])
        if receipt["schema"] != SCHEMA or receipt["year"] != year or receipt["batch_id"] != row["batch_id"]:
            raise ValueError("receipt identity")
        if not all(key in receipt for key in ("summary", "before", "absent_userids", "actions", "unmatched", "preview_digest")):
            raise ValueError("receipt fields")
        return receipt
    except (ValueError, KeyError, TypeError):
        _fail(409, "annual_audit_invalid", "年假批次凭据异常，需由主线程核对")


@router.get("/people")
async def annual_people(year: str):
    year = _year(year)
    async with _connection() as db:
        await _require_schema(db)
        rows = await _rows(db, """
            SELECT e.userid, e.name, b.balance AS balance_units
            FROM employees e LEFT JOIN leave_balances b
            ON b.userid=e.userid AND b.period=? AND b.kind=?
            ORDER BY e.name, e.userid
        """, (year, KIND))
    for row in rows:
        if row["balance_units"] is not None:
            _valid_stored_balance(row["balance_units"])
        row.update(year=year, kind=KIND)
    return {"rows": rows}


async def _annual_history(year: str, *, snapshots: bool) -> dict:
    year = _year(year)
    async with _connection() as db:
        await _require_schema(db)
        records = await _rows(db, "SELECT * FROM quota_logs WHERE kind=? AND batch_id GLOB ? ORDER BY id DESC", (KIND, f"{BATCH_PREFIX}{year}:*"))
    rows = []
    for record in records:
        receipt = _read_receipt(record, year)
        item = {"batch_id": record["batch_id"], "created_at": record["created_at"], "year": year,
                "kind": KIND, "operator": record["operator"], "summary": receipt["summary"]}
        if snapshots:
            item.update(before=receipt["before"], absent_userids=receipt["absent_userids"])
        else:
            item.update(actions=receipt["actions"], unmatched=receipt["unmatched"])
        rows.append(item)
    return {"rows": rows}


@router.get("/logs")
async def annual_logs(year: str):
    return await _annual_history(year, snapshots=False)


@router.get("/snapshots")
async def annual_snapshots(year: str):
    return await _annual_history(year, snapshots=True)


def _template() -> bytes:
    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.title = "年假额度"
        sheet.append(["userid", "余额(天)"])
        sheet.column_dimensions["A"].width = 32
        sheet.column_dimensions["A"].number_format = "@"
        sheet.column_dimensions["B"].width = 20
        sheet.column_dimensions["B"].number_format = "0.00"
        sheet.row_dimensions[1].height = 26
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1E3A5F")
            cell.alignment = Alignment(vertical="center", horizontal="left", indent=1)
        sheet.freeze_panes = "A2"
        sheet["A1"].comment = Comment(
            "填写系统中的员工 userid，每人一行。请保留文本格式和前导零，不要填姓名或修改表头。",
            "填写说明",
        )
        sheet["B1"].comment = Comment(
            "填写非负天数，最多两位小数（例如 1.25 天）；0 表示零天。\n"
            "在后台选择导入年度并核对预览：匹配名单内覆盖余额，漏列的同年度已有年假余额清零。",
            "填写说明",
        )
        stream = io.BytesIO()
        workbook.save(stream)
        return stream.getvalue()
    finally:
        workbook.close()


@router.get("/template")
async def annual_template():
    return Response(await run_in_threadpool(_template), media_type=XLSX_MIME,
                    headers={"Content-Disposition": 'attachment; filename="annual-template.xlsx"'})


@router.post("/preview")
async def annual_preview(request: Request, year: str):
    year = _year(year)
    raw = await _upload(request)
    entries = await run_in_threadpool(_parse_workbook, raw)
    async with _connection() as db:
        await db.execute("BEGIN")
        try:
            await _require_schema(db)
            plan, _, fingerprint = await _plan(db, year, entries)
        finally:
            await db.rollback()
    claims = {
        "v": 1, "nonce": uuid.uuid4().hex, "actor": ACTOR, "year": year,
        "file_hash": hashlib.sha256(raw).hexdigest(), "fingerprint": fingerprint,
        "issued_at": int(time.time()), "requires_continue": plan["requires_continue"],
    }
    return {**plan, "preview_token": _sign(claims)}


@router.get("/commit-status")
async def annual_commit_status(request: Request, year: str):
    year = _year(year)
    token = request.headers.get("X-Annual-Preview", "")
    claims = _verify(token)
    if claims["year"] != year:
        _fail(409, "annual_preview_mismatch", "年度与预览不一致")
    batch_id = _batch_id(claims)
    async with _connection() as db:
        await _require_schema(db)
        records = await _rows(db, "SELECT * FROM quota_logs WHERE batch_id=? AND kind=?", (batch_id, KIND))
    if not records:
        return {"state": "not_confirmed"}
    if len(records) != 1:
        _fail(409, "annual_audit_invalid", "年假批次凭据重复，需核对")
    receipt = _read_receipt(records[0], year)
    if not hmac.compare_digest(receipt["preview_digest"], hashlib.sha256(token.encode()).hexdigest()):
        _fail(409, "annual_preview_mismatch", "预览与已提交批次不一致")
    return {"state": "committed", "batch_id": batch_id, "kind": KIND, "year": year, "summary": receipt["summary"]}


@router.post("/commit")

async def annual_commit(request: Request, year: str):
    year = _year(year)
    token = request.headers.get("X-Annual-Preview", "")
    claims = _verify(token)
    raw = await _upload(request)
    if claims["year"] != year or claims["file_hash"] != hashlib.sha256(raw).hexdigest():
        _fail(409, "annual_preview_mismatch", "文件或年度与预览不一致，请重新预览")
    if claims["requires_continue"] and request.headers.get("X-Annual-Continue") != "true":
        _fail(409, "annual_continue_required", "存在无法匹配人员，必须明确选择仍然导入")
    entries = await run_in_threadpool(_parse_workbook, raw)
    batch_id = _batch_id(claims)
    async with _connection(write=True) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            await _require_schema(db)
            existing = await _rows(db, "SELECT * FROM quota_logs WHERE batch_id=? AND kind=?", (batch_id, KIND))
            if existing:
                if len(existing) != 1:
                    _fail(409, "annual_audit_invalid", "年假批次凭据重复，需核对")
                receipt = _read_receipt(existing[0], year)
                if receipt["preview_digest"] != hashlib.sha256(token.encode("utf-8")).hexdigest():
                    _fail(409, "annual_preview_mismatch", "预览与已提交批次不一致")
                # Durable duplicate handling precedes expiry and stale-state checks.
                await db.rollback()
                return {"batch_id": batch_id, "duplicate": True, "kind": KIND, "year": year, "summary": receipt["summary"]}
            age = time.time() - claims["issued_at"]
            if age < -60 or age > PREVIEW_LIFETIME:
                _fail(409, "annual_preview_expired", "预览已过期，请重新预览")
            plan, before, fingerprint = await _plan(db, year, entries)
            if not hmac.compare_digest(claims["fingerprint"], fingerprint):
                _fail(409, "annual_preview_stale", "名单、年假余额或批次已经变化，请重新预览")
            if plan["requires_continue"] and request.headers.get("X-Annual-Continue") != "true":
                _fail(409, "annual_continue_required", "存在无法匹配人员，必须明确选择仍然导入")
            now = datetime.now(timezone.utc).isoformat()
            for item in plan["inserts"]:
                await db.execute("""
                    INSERT INTO leave_balances (userid,name,balance,period,month_type,updated_at,created_at,kind)
                    VALUES (?,?,?,?,NULL,?,?,?)
                """, (item["userid"], item["name"], item["after_units"], year, now, now, KIND))
            for item in plan["updates"] + plan["clears"]:
                await db.execute("""
                    UPDATE leave_balances SET balance=?, name=?, updated_at=?
                    WHERE userid=? AND period=? AND kind=?
                """, (item["after_units"], item["name"], now, item["userid"], year, KIND))
            receipt = {
                "schema": SCHEMA, "batch_id": batch_id, "year": year, "kind": KIND,
                "preview_digest": hashlib.sha256(token.encode("utf-8")).hexdigest(),
                "file_hash": claims["file_hash"], "fingerprint": fingerprint,
                "summary": plan["summary"], "before": before,
                "absent_userids": [item["userid"] for item in plan["inserts"]],
                "actions": {key: plan[key] for key in ("inserts", "updates", "clears")},
                "unmatched": plan["unmatched"], "continued": plan["requires_continue"],
            }
            # Always write the receipt, including batches with zero balance effects.
            # It also contains the immutable before-image and detailed batch audit.
            await db.execute("""
                INSERT INTO quota_logs
                (batch_id,userid,name,old_value,new_value,delta,reason,operator,status,error_msg,created_at,kind)
                VALUES (?,?,?,NULL,NULL,NULL,?,?,?,'',?,?)
            """, (batch_id, "", "", _canonical(receipt).decode("utf-8"), ACTOR, "success", now, KIND))
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
    return {"batch_id": batch_id, "duplicate": False, "kind": KIND, "year": year, "summary": plan["summary"]}
