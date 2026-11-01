"""当月整单公休取消核心；调用前必须由服务端核实撤销审批及原单关联。

不提供HTTP入口，也不根据流水号推测撤销授权。OA关联字段契约未核实前不得接入。
"""
import json
from datetime import datetime, timezone

import aiosqlite

from leaveadmin import database
from leaveadmin.attendance_effects import _half_day, _required_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS attendance_effect_cancellations (
    corp_id TEXT NOT NULL,
    application_id TEXT NOT NULL,
    cancellation_id TEXT NOT NULL,
    predebit_ref TEXT NOT NULL,
    userid TEXT NOT NULL,
    approve_id TEXT NOT NULL,
    units INTEGER NOT NULL CHECK (units > 0),
    period TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('sending','unknown','cancel_confirmed','refunded')),
    error_type TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (corp_id, application_id),
    UNIQUE (corp_id, cancellation_id),
    UNIQUE (corp_id, predebit_ref)
)
"""

# 已有人工取消成功的外部事实，未导入正式取消账；禁止误当成尚未取消再次发送。
MANUALLY_CANCELLED = frozenset({'8DnUuZ8YTgS790ExQ-7r1w00321793245386'})


def _now():
    return datetime.now(timezone.utc).isoformat()


async def send_cancellation(payload):
    """只调用一次；超时或非整数零均由核心阻断，不自动重试。"""
    import httpx
    from leaveadmin.dingtalk_ops import load_config, token_manager
    config = load_config()
    token = await token_manager.get_token(config['appKey'], config['appSecret'])
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        response = await client.post(
            'https://oapi.dingtalk.com/topapi/attendance/approve/cancel',
            params={'access_token': token}, json=payload)
        response.raise_for_status()
        return response.json()


async def cancel_public_leave_once(*, corp_id, application_id, cancellation_id,
                                   predebit_ref, userid, send):
    """内部入口：调用者须先回查同意的撤销单、授权人员及完整原单关联。

    发送键按原单而非撤销单；未知结果不可重领，已确认取消只允许补退款。
    """
    for name, value in locals().copy().items():
        if name != 'send':
            _required_text(value, name)
    if not callable(send):
        raise ValueError('必须显式提供单次取消发送函数')
    if application_id in MANUALLY_CANCELLED:
        raise ValueError('原假勤已人工取消，须单独核实，不自动取消或退款')
    if cancellation_id == application_id:
        raise ValueError('撤销单不能等于原申请')
    key = (corp_id, application_id)
    should_send = False
    async with aiosqlite.connect(database.DB_PATH, timeout=5) as db:
        db.row_factory = aiosqlite.Row
        await db.execute('BEGIN IMMEDIATE')
        cursor = await db.execute(
            'SELECT * FROM attendance_effect_cancellations WHERE corp_id=? AND '
            '(application_id=? OR cancellation_id=? OR predebit_ref=?)',
            (*key, cancellation_id, predebit_ref))
        rows = await cursor.fetchall()
        if rows:
            record = dict(rows[0])
            if (len(rows) != 1 or record['application_id'] != application_id
                    or record['predebit_ref'] != predebit_ref or record['userid'] != userid):
                raise ValueError('撤销单或原单关联冲突')
            if record['state'] in ('sending', 'unknown', 'refunded'):
                return {'state': record['state'], 'reused': True}
        else:
            cursor = await db.execute(
                'SELECT r.predebit_ref,r.approve_id,r.payload_json,s.state,s.payload_json AS sent_payload '
                'FROM attendance_effect_requests r JOIN attendance_effect_sends s '
                'USING(corp_id,application_id,revision) WHERE r.corp_id=? AND r.application_id=?', key)
            originals = await cursor.fetchall()
            if len(originals) != 1 or originals[0]['state'] != 'confirmed':
                raise ValueError('原假勤未唯一确认登记')
            original = originals[0]
            payload = json.loads(original['payload_json'])
            if (original['predebit_ref'] != predebit_ref or payload['userid'] != userid
                    or payload['approve_id'] != original['approve_id']
                    or original['payload_json'] != original['sent_payload']
                    or payload.get('biz_type') != 3 or payload.get('sub_type') != '公休'
                    or payload.get('duration_unit') != 'halfDay'):
                raise ValueError('原公休身份或冻结登记载荷不匹配')
            units = (_half_day(payload['to_time']) - _half_day(payload['from_time']) + 1) * 50
            period = payload['from_time'][:7]
            if units <= 0 or payload['to_time'][:7] != period or period != database._current_period():
                raise ValueError('仅支持当月整单公休取消')
            cursor = await db.execute('SELECT 1 FROM future_leave_reservations WHERE TRIM(ref_id)=?', (predebit_ref,))
            if await cursor.fetchone():
                raise ValueError('预占单不在本轮取消范围')
            cursor = await db.execute(
                'SELECT userid,action,days,created_at,ref_id FROM balance_transactions '
                'WHERE TRIM(ref_id) IN (?,?,?)',
                (predebit_ref, 'future_apply:'+predebit_ref, 'future_refund:'+predebit_ref))
            transactions = await cursor.fetchall()
            if (len(transactions) != 1 or transactions[0]['userid'] != userid
                    or transactions[0]['action'] != 'deduct' or transactions[0]['days'] != -units
                    or transactions[0]['ref_id'] != predebit_ref
                    or not transactions[0]['created_at'] or transactions[0]['created_at'][:7] != period):
                raise ValueError('原扣金额、当月账期或唯一性无法核实，禁止取消')
            now = _now()
            await db.execute(
                'INSERT INTO attendance_effect_cancellations '
                '(corp_id,application_id,cancellation_id,predebit_ref,userid,approve_id,units,period,state,created_at,updated_at) '
                "VALUES (?,?,?,?,?,?,?,?,'sending',?,?)",
                (*key, cancellation_id, predebit_ref, userid, original['approve_id'], units, period, now, now))
            record = {'userid': userid, 'approve_id': original['approve_id'], 'units': units, 'period': period}
            should_send = True
        await db.commit()
    if should_send:
        state, error_type = 'unknown', ''
        try:
            result = await send({'userid': record['userid'], 'approve_id': record['approve_id']})
            if isinstance(result, dict) and type(result.get('errcode')) is int and result['errcode'] == 0:
                state = 'cancel_confirmed'
            else:
                error_type = 'cancel_not_confirmed'
        except Exception as error:
            error_type = type(error).__name__
        # 进程中断或写回失败会保留sending，同样禁止再发；不把模糊结果当失败重试。
        async with aiosqlite.connect(database.DB_PATH, timeout=5) as db:
            await db.execute('BEGIN IMMEDIATE')
            cursor = await db.execute(
                'UPDATE attendance_effect_cancellations SET state=?,error_type=?,updated_at=? '
                "WHERE corp_id=? AND application_id=? AND state='sending'",
                (state, error_type, _now(), *key))
            if cursor.rowcount != 1:
                raise RuntimeError('取消结果记录状态冲突')
            await db.commit()
        if state != 'cancel_confirmed':
            return {'state': 'unknown', 'reused': False}
    # 复用原退款事务；该事务以取消确认作门禁并原子写入refunded。
    try:
        result = await database.refund_leave_balance(
            userid, record['units'], 'OA公休整单销假返还', predebit_ref,
            period=record['period'], confirmed_cancellation=key)
    except Exception as error:
        return {'state': 'cancel_confirmed', 'refund_error': type(error).__name__, 'reused': not should_send}
    if not result.get('ok'):
        return {'state': 'cancel_confirmed', 'refund_error': 'refund_not_completed', 'reused': not should_send}
    return {'state': 'refunded', 'reused': not should_send}
