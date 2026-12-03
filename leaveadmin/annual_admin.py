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
import re
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from xml.etree.ElementTree import ParseError

import aiosqlite
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException
from starlette.concurrency import run_in_threadpool

from leaveadmin import annual_round2, database
from leaveadmin.annual_round2 import ACTOR, BATCH_PREFIX, KIND, _amount_units, _canonical, _digest, _fail, _rows, _valid_stored_balance
from leaveadmin.env import admin_password


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_ROWS = 100_000
PREVIEW_LIFETIME = 30 * 60
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
router = APIRouter(prefix="/api/admin/annual")


def _year(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}", value) or value == "0000":
        _fail(422, "annual_year_invalid", "年度必须为 YYYY（0001–9999）")
    return value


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


@asynccontextmanager
async def _write_transaction():
    async with _connection(write=True) as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            await _require_schema(db)
            yield db
            await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def _upload(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_UPLOAD_BYTES:
            _fail(413, "annual_file_too_large", "Excel 文件不能超过 10 MiB")
    if not body:
        _fail(422, "annual_import_invalid", "请选择非空的 xlsx 文件")
    return bytes(body)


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


async def _plan(db, year: str, entries: list[dict]) -> tuple[dict, list[dict], str]:
    before = await annual_round2.balance_rows(db, year)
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
    # A same-period receipt invalidates an old preview even if the amounts came back to the same values.
    latest = await _rows(
        db, "SELECT id, batch_id FROM quota_logs WHERE kind=? AND batch_id GLOB ? ORDER BY id DESC LIMIT 1",
        (KIND, f"{BATCH_PREFIX}{year}:*"),
    )
    fingerprint = _digest({"plan": plan, "latest_annual_batch": latest})
    return plan, before, fingerprint


def _batch_id(claims: dict) -> str:
    return f"{BATCH_PREFIX}{claims['year']}:{claims['nonce']}"


def _read_receipt(row: dict, year: str) -> dict:
    receipt = annual_round2.read_receipt(row)
    if receipt is None or receipt["year"] != year or receipt["action"] != "import":
        annual_round2.audit_invalid()
    return receipt


@router.get("/period")
async def annual_period():
    return annual_round2.current_period()


def _dept_names(raw, primary: str) -> list[str]:
    try:
        names = json.loads(raw or "[]")
    except (ValueError, TypeError):
        names = []
    names = [name for name in names if isinstance(name, str) and name] if isinstance(names, list) else []
    return names or ([primary] if primary else [])


@router.get("/people")
async def annual_people(year: str, userid: list[str] | None = Query(default=None)):
    year = _year(year)
    async with _connection() as db:
        await _require_schema(db)
        columns = {row["name"] for row in await _rows(db, "PRAGMA table_info(employees)")}
        dept = "e.dept_name" if "dept_name" in columns else "NULL"
        depts = "e.dept_names_json" if "dept_names_json" in columns else "NULL"
        job = "e.job_title" if "job_title" in columns else "NULL"
        enabled = await annual_round2.enabled_employees_clause(db)
        rows = await _rows(db, f"""
            SELECT e.userid, e.name, {dept} AS dept_name, {depts} AS dept_names_json, {job} AS job_title,
                   b.balance AS balance_units, b.userid IS NOT NULL AS has_balance
            FROM employees e LEFT JOIN leave_balances b
            ON b.userid=e.userid AND b.period=? AND b.kind=?
            {enabled}
            ORDER BY e.name, e.userid
        """, (year, KIND))
    if userid is not None:
        selected = set(userid)
        rows = [row for row in rows if row["userid"] in selected]
    for row in rows:
        row["balance_units"] = _valid_stored_balance(row["balance_units"]) if row.pop("has_balance") else 0
        row["dept_name"] = row["dept_name"] or ""
        row["dept_names"] = _dept_names(row.pop("dept_names_json"), row["dept_name"])
        row["job_title"] = row["job_title"] or ""
        row.update(year=year, kind=KIND)
    return {"rows": rows}


@router.get("/balance-history")
async def annual_balance_history(year: str, userid: str):
    year = _year(year)
    async with _connection() as db:
        await db.execute("BEGIN")
        try:
            await _require_schema(db)
            return await annual_round2.employee_balance_history(db, year, userid)
        finally:
            await db.rollback()


async def _annual_history(year: str | None, *, snapshots: bool) -> dict:
    if year is not None:
        year = _year(year)
    async with _connection() as db:
        await db.execute("BEGIN")
        try:
            await _require_schema(db)
            return await annual_round2.history(db, year, snapshots=snapshots)
        finally:
            await db.rollback()


@router.get("/logs")
async def annual_logs(year: str | None = None):
    return await _annual_history(year, snapshots=False)


@router.get("/snapshots")
async def annual_snapshots(year: str | None = None):
    return await _annual_history(year, snapshots=True)


@router.post("/adjust")
async def annual_adjust(request: Request, year: str):
    year = _year(year)
    try:
        payload = json.loads(await request.body(), parse_float=Decimal)
    except (ValueError, RecursionError):
        _fail(422, "annual_adjust_invalid", "调整请求必须为有效的 JSON 对象")
    if not isinstance(payload, dict):
        _fail(422, "annual_adjust_invalid", "调整请求必须为有效的 JSON 对象")
    async with _write_transaction() as db:
        return await annual_round2.adjust(db, year, payload)


@router.post("/rollback")
async def annual_rollback(payload: dict):
    year = _year(str(payload.get("year", "")))
    batch_id = payload.get("batch_id")
    if not isinstance(batch_id, str) or not batch_id:
        _fail(422, "annual_batch_invalid", "缺少有效的原批次编号")
    async with _write_transaction() as db:
        now = datetime.now(timezone.utc).isoformat()
        return await annual_round2.rollback(db, year, batch_id, now)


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
            "在后台核对当前账期和导入预览：匹配名单内覆盖余额，漏列的同账期已有年假余额清零。",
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
    annual_round2.require_current(year, preview=True)
    raw = await _upload(request)
    entries = await run_in_threadpool(_parse_workbook, raw)
    async with _connection() as db:
        await db.execute("BEGIN")
        try:
            await _require_schema(db)
            plan, _, fingerprint = await _plan(db, year, entries)
        finally:
            await db.rollback()
    annual_round2.require_current(year, preview=True)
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
    async with _write_transaction() as db:
        existing = await _rows(db, "SELECT * FROM quota_logs WHERE batch_id=? AND kind=?", (batch_id, KIND))
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if existing:
            if len(existing) != 1:
                annual_round2.audit_invalid()
            receipt = _read_receipt(existing[0], year)
            if not hmac.compare_digest(receipt["preview_digest"], token_digest):
                _fail(409, "annual_preview_mismatch", "预览与已提交批次不一致")
            # Only a new write must target the current period; durable retries still resolve by original year.
            return {"batch_id": batch_id, "duplicate": True, "kind": KIND, "year": year, "summary": receipt["summary"]}
        annual_round2.require_current(year, preview=True)
        age = time.time() - claims["issued_at"]
        if age < -60 or age > PREVIEW_LIFETIME:
            _fail(409, "annual_preview_expired", "预览已过期，请重新预览")
        plan, stored, fingerprint = await _plan(db, year, entries)
        if not hmac.compare_digest(claims["fingerprint"], fingerprint):
            _fail(409, "annual_preview_stale", "名单、年假余额或批次已经变化，请重新预览")
        if plan["requires_continue"] and request.headers.get("X-Annual-Continue") != "true":
            _fail(409, "annual_continue_required", "存在无法匹配人员，必须明确选择仍然导入")
        now = datetime.now(timezone.utc).isoformat()
        previous = {row["userid"]: row for row in stored}
        actions = {key: plan[key] for key in ("inserts", "updates", "clears")}
        before, after = {}, {}
        for items in actions.values():
            for item in items:
                uid = item["userid"]
                before[uid] = previous.get(uid)
                after[uid] = annual_round2.new_image(year, uid, item["name"], item["after_units"], now, before[uid])
        written = await annual_round2.apply_images(db, year, before, after)
        # Even an empty matched batch has a durable import status.
        await annual_round2.save_receipt(db, batch_id=batch_id, year=year, now=now, action="import", before=before, after=written,
                                         summary=plan["summary"], preview_digest=token_digest, file_hash=claims["file_hash"],
                                         fingerprint=fingerprint, actions=actions, unmatched=plan["unmatched"],
                                         continued=plan["requires_continue"])
        annual_round2.require_current(year, preview=True)
    return {"batch_id": batch_id, "duplicate": False, "kind": KIND, "year": year, "summary": plan["summary"]}
