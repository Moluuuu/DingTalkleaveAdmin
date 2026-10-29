"""公休审批事实核实与受控执行；额度始终由Admin账本负责。"""
import json
import os
from datetime import date
from urllib.parse import urlsplit

from leaveadmin.attendance_effects import prepare_public_leave, send_public_leave_once, send_attendance_payload

# 与当前公休模板的固定组件对应，使用ID而非可改名的显示标签。
FIELDS = {
    'person': ('InnerContactField_W4DIK477K8W0', 'InnerContactField'),
    'start': ('DDDateField_145R7CIBLKOW0', 'DDDateField'),
    'start_half': ('DDSelectField_203F9NMJG7XC0', 'DDSelectField'),
    'end': ('DDDateField_1E4048PI5JUO0', 'DDDateField'),
    'end_half': ('DDSelectField_Q6PSWKGW3SW0', 'DDSelectField'),
    'ref': ('SeqNumberField_SIPXEIKJ9VK0', 'SeqNumberField'),
    'days': ('TextField-days', 'TextField'),
    'start_helper': ('TextField-leave_start_date', 'TextField'),
    'userid': ('TextField_1DVSFHTYEYAO0', 'TextField'),
}


async def fetch_approval(instance_id):
    import httpx
    from leaveadmin.dingtalk_ops import load_config, token_manager
    config = load_config()
    token = await token_manager.get_token(config['appKey'], config['appSecret'])
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        response = await client.get(
            'https://api.dingtalk.com/v1.0/workflow/processInstances',
            params={'processInstanceId': instance_id},
            headers={'x-acs-dingtalk-access-token': token},
        )
        response.raise_for_status()
        return response.json()

def public_leave_fields(response):
    if not isinstance(response, dict) or response.get('success') is not True:
        raise ValueError('审批查询未成功')
    detail = response.get('result')
    if not isinstance(detail, dict) or not isinstance(detail.get('formComponentValues'), list):
        raise ValueError('审批表单缺失')
    fields = {}
    for name, (identifier, kind) in FIELDS.items():
        matches = [c for c in detail['formComponentValues']
                   if isinstance(c, dict) and c.get('id') == identifier]
        if len(matches) != 1 or matches[0].get('componentType') != kind:
            raise ValueError('公休组件缺失或变更')
        fields[name] = matches[0]
    return detail, fields


def require_attendance_scope(*, instance_id, process_code='', event_id='', corp_id=''):
    """连续接单信任独立凭据持有者提交的Stream范围，不把表单ID冒充模板证明。"""
    legacy = os.getenv('LEAVEADMIN_ATTENDANCE_INSTANCE_ID', '')
    if legacy and instance_id == legacy:
        return False
    expected = os.getenv('LEAVEADMIN_ATTENDANCE_PROCESS_CODE', '')
    if (not expected or process_code != expected or not event_id.strip()
            or corp_id != os.getenv('LEAVEADMIN_ATTENDANCE_CORP_ID', '')
            or not os.getenv('LEAVEADMIN_ATTENDANCE_USERIDS', '').strip()):
        raise PermissionError('审批不在当前授权处理范围')
    return True


def require_scoped_person(response):
    _, fields = public_leave_fields(response)
    people = json.loads(fields['person']['extValue'])
    if not isinstance(people, list) or len(people) != 1 or not isinstance(people[0], dict):
        raise ValueError('休假人必须唯一')
    userid = people[0].get('emplId')
    allowed = {v.strip() for v in os.getenv('LEAVEADMIN_ATTENDANCE_USERIDS', '').split(',') if v.strip()}
    if not isinstance(userid, str) or userid not in allowed or fields['userid'].get('value') != userid:
        raise PermissionError('休假人不在授权处理范围')



def registration_args(response, *, corp_id, instance_id, business_id, ref_id, jump_url,
                      observation='approved'):
    """核实企业应用事实；模板归属由受信Worker的事件范围给出，不伪造processCode。"""
    if not isinstance(response, dict) or response.get('success') is not True:
        raise ValueError('审批查询未成功')
    detail = response.get('result')
    expected = {'approved': ('COMPLETED', 'agree'), 'rejected': ('COMPLETED', 'refuse'),
                'withdrawn': ('TERMINATED', None)}
    status, result = expected[observation]
    if (not isinstance(detail, dict) or detail.get('businessId') != business_id
            or detail.get('status') != status
            or (detail.get('result') not in (None, '') if result is None else detail.get('result') != result)
            or detail.get('bizAction') not in (None, '', 'NONE')
            or detail.get('attachedProcessInstanceIds') != []
            or detail.get('mainProcessInstanceId')):
        raise ValueError('审批状态、编号或修改撤销关联不符合处理条件')
    _, fields = public_leave_fields(response)
    people = json.loads(fields['person']['extValue'])
    if not isinstance(people, list) or len(people) != 1 or not isinstance(people[0], dict):
        raise ValueError('休假人必须唯一')
    userid = people[0].get('emplId')
    if not isinstance(userid, str) or not userid or fields['userid'].get('value') != userid:
        raise ValueError('休假人与辅助人员字段不一致')
    if fields['ref'].get('value') != ref_id:
        raise ValueError('原扣编号不匹配')
    start_text, end_text = fields['start']['value'], fields['end']['value']
    start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
    halves = {'上午': (0, 'AM'), '下午': (1, 'PM')}
    first, last = halves[fields['start_half']['value']], halves[fields['end_half']['value']]
    units = ((end - start).days * 2 + last[0] - first[0] + 1) * 50
    if (units <= 0 or (start.year, start.month) != (end.year, end.month)
            or start.isoformat() != start_text or end.isoformat() != end_text
            or fields['days'].get('value') != str(units)
            or fields['start_helper'].get('value') != start_text):
        raise ValueError('公休日期或天数不一致')
    # 使用详情中真实返回的任务链接，不接受任意跳转地址。
    urls = {t.get(k) for t in detail.get('tasks', []) if isinstance(t, dict)
            for k in ('mobileUrl', 'pcUrl') if isinstance(t.get(k), str)}
    if observation == 'approved':
        if jump_url not in urls:
            raise ValueError('跳转地址不是该审批返回的任务链接')
        # 企业返回的任务URL缺少scheme；归属校验后仅补https。
        if not urlsplit(jump_url).scheme:
            jump_url = 'https://' + jump_url
    return dict(corp_id=corp_id, application_id=instance_id, revision=1,
                predebit_ref=ref_id, userid=userid, approve_id=instance_id,
                from_time=f'{start_text} {first[1]}', to_time=f'{end_text} {last[1]}',
                jump_url=jump_url)


async def register_manual_leave(*, corp_id, instance_id, business_id, ref_id, jump_url,
                                process_code='', event_id=''):
    scoped = require_attendance_scope(instance_id=instance_id, process_code=process_code,
                                      event_id=event_id, corp_id=corp_id)
    response = await fetch_approval(instance_id)
    if scoped:
        require_scoped_person(response)
    if not jump_url:
        urls = [t[k] for t in response.get('result', {}).get('tasks', []) if isinstance(t, dict)
                for k in ('mobileUrl', 'pcUrl') if isinstance(t.get(k), str) and t[k]]
        if not urls:
            raise ValueError('审批任务链接缺失')
        jump_url = next((u for u in urls if u.startswith('https://')), urls[0])
    args = registration_args(response, corp_id=corp_id, instance_id=instance_id,
                             business_id=business_id, ref_id=ref_id, jump_url=jump_url)
    await prepare_public_leave(**args)
    return await send_public_leave_once(corp_id=corp_id, application_id=instance_id,
        revision=1, send=send_attendance_payload, require_original_debit=True)


async def release_terminal_leave(*, corp_id, instance_id, business_id, ref_id,
                                 process_code, event_id, observation):
    scoped = require_attendance_scope(instance_id=instance_id, process_code=process_code,
                                      event_id=event_id, corp_id=corp_id)
    if observation not in ('rejected', 'withdrawn') or not ref_id or ref_id != ref_id.strip():
        raise ValueError('必须提供明确非通过终态和原单编号')
    response = await fetch_approval(instance_id)
    if scoped:
        require_scoped_person(response)
    args = registration_args(response, corp_id=corp_id, instance_id=instance_id,
        business_id=business_id, ref_id=ref_id, jump_url='', observation=observation)
    from leaveadmin import database
    from leaveadmin.attendance_effects import _half_day
    units = (_half_day(args['to_time']) - _half_day(args['from_time']) + 1) * 50
    leave_period = args['from_time'][:7]
    result = await database.refund_leave_balance(args['userid'], units,
        'OA非通过终态自动返还', ref_id, period=leave_period,
        terminal_application_id=instance_id, terminal_leave_period=leave_period)
    if not result.get('ok'):
        raise ValueError(result.get('message', '原扣返还未完成'))
    return {'state': 'released', 'idempotent': bool(result.get('idempotent'))}
