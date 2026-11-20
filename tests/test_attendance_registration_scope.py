"""Attendance scope regressions; mocked approval and effects, no database/network."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with patch.dict(os.environ, {'LEAVEADMIN_ENV_FILE': str(Path(tempfile.gettempdir()) / 'no-attendance-scope-test.env')}):
    from leaveadmin import attendance_registration as service


class AttendanceRegistrationScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = {'LEAVEADMIN_ATTENDANCE_PROCESS_CODE': 'synthetic-process',
                    'LEAVEADMIN_ATTENDANCE_CORP_ID': 'synthetic-corp'}
        self.args = dict(corp_id='synthetic-corp', instance_id='synthetic-instance',
                         business_id='synthetic-business', ref_id='synthetic-ref',
                         jump_url='https://approval.invalid/task', process_code='synthetic-process',
                         event_id='synthetic-event')
        values = {'start': '2026-11-05', 'end': '2026-11-05', 'start_half': '上午',
                  'end_half': '上午', 'ref': 'synthetic-ref', 'days': '50',
                  'start_helper': '2026-11-05', 'userid': 'outside-user'}
        fields = [{'id': identifier, 'componentType': kind, 'value': values.get(name, ''),
                   **({'extValue': json.dumps([{'emplId': 'outside-user'}])} if name == 'person' else {})}
                  for name, (identifier, kind) in service.FIELDS.items()]
        self.response = {'success': True, 'result': {'businessId': 'synthetic-business',
            'status': 'COMPLETED', 'result': 'agree', 'attachedProcessInstanceIds': [],
            'formComponentValues': fields, 'tasks': [{'mobileUrl': self.args['jump_url']}]}}
        for name, value in (
                ('fetch_approval', self.response), ('prepare_public_leave', None),
                ('send_public_leave_once', {'state': 'confirmed'})):
            mocked = AsyncMock(return_value=value)
            patcher = patch.object(service, name, mocked)
            patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, name, mocked)

    def assert_no_effects(self):
        self.prepare_public_leave.assert_not_awaited()
        self.send_public_leave_once.assert_not_awaited()

    async def test_empty_scopes_allow_valid_person(self):
        for scope in (None, '', ' \t ', ' ,\t, , '):
            with self.subTest(scope=scope):
                env = dict(self.env)
                if scope is not None:
                    env['LEAVEADMIN_ATTENDANCE_USERIDS'] = scope
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(await service.register_manual_leave(**self.args), {'state': 'confirmed'})
        self.assertEqual(self.prepare_public_leave.await_count, 4)
        self.assertEqual(self.send_public_leave_once.await_count, 4)
        self.assertEqual(self.prepare_public_leave.await_args.kwargs['userid'], 'outside-user')

    async def test_nonempty_outside_person_is_rejected_without_effects(self):
        for scope in ('listed-user', 'outside-user-extra'):
            with self.subTest(scope=scope), patch.dict(os.environ,
                    {**self.env, 'LEAVEADMIN_ATTENDANCE_USERIDS': scope}, clear=True):
                with self.assertRaises(PermissionError):
                    await service.register_manual_leave(**self.args)
                self.assert_no_effects()

    async def test_nonempty_matching_person_with_spaces_is_allowed(self):
        with patch.dict(os.environ, {**self.env,
                'LEAVEADMIN_ATTENDANCE_USERIDS': ' listed-user, outside-user , , '}, clear=True):
            self.assertEqual(await service.register_manual_leave(**self.args), {'state': 'confirmed'})
        self.prepare_public_leave.assert_awaited_once()
        self.send_public_leave_once.assert_awaited_once()

    async def test_process_corp_and_event_guards_still_reject(self):
        for scope in ('', 'outside-user'):
            for changed in ({'process_code': 'wrong-process'}, {'corp_id': 'wrong-corp'}, {'event_id': ' \t '}):
                with self.subTest(scope=scope, changed=changed), patch.dict(os.environ,
                        {**self.env, 'LEAVEADMIN_ATTENDANCE_USERIDS': scope}, clear=True):
                    with self.assertRaises(PermissionError):
                        await service.register_manual_leave(**{**self.args, **changed})
                    self.fetch_approval.assert_not_awaited()
                    self.assert_no_effects()

    async def test_person_type_and_form_userid_guards_still_reject(self):
        fields = self.response['result']['formComponentValues']
        person = next(field for field in fields if field['id'] == service.FIELDS['person'][0])
        helper = next(field for field in fields if field['id'] == service.FIELDS['userid'][0])
        for userid, helper_userid in ((123, 123), ('outside-user', 'different-user')):
            person['extValue'] = json.dumps([{'emplId': userid}])
            helper['value'] = helper_userid
            with self.subTest(userid=userid), patch.dict(os.environ, self.env, clear=True):
                with self.assertRaises(PermissionError):
                    await service.register_manual_leave(**self.args)
                self.assert_no_effects()


if __name__ == '__main__':
    unittest.main()
