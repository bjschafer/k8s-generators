"""Offline boundary checks: python -B -m unittest discover -s apps/hermes/bridge."""

import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import approvals
import everyday
import library_api
import privileged
import server
import watches
from common import ApiError


class Bridge(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(approvals, 'DB_PATH', str(self.root / 'approvals.db')))
        self.enterContext(patch.object(watches, 'DB', str(self.root / 'watches.db')))
        self.enterContext(patch.dict(os.environ, {
            'APPROVAL_BOT_TOKEN': '2:second', 'TELEGRAM_BOT_TOKEN': '1:first',
            'TELEGRAM_USER': '7', 'TELEGRAM_THREAD': '9',
        }, clear=True))

    def test_privileged_request_needs_independent_bot(self):
        for token in ('unset', '1:another'):
            os.environ['APPROVAL_BOT_TOKEN'] = token
            with self.assertRaises(ApiError) as raised:
                server.dispatch('/do/restart_app', b'{"app":"sonarr"}')
            self.assertEqual(raised.exception.status, 503)

    def test_approval_is_exact_one_use_and_expires(self):
        sent = []
        def telegram(token, method, data):
            if method == 'sendMessage':
                sent.append(data)
                return {'message_id': len(sent), 'text': data['text']}
        self.enterContext(patch.object(approvals, '_call', telegram))
        call = self.enterContext(patch.object(privileged, 'request', return_value=None))
        for i, outcome in enumerate(('deny', 'expire', 'approve')):
            code, reply = server.dispatch('/do/restart_app', b'{"app":"sonarr"}')
            self.assertEqual((code, reply['status']), (202, 'pending'))
            preview = sent[-1]
            self.assertIn('"app": "sonarr"', preview['text'])
            buttons = preview['reply_markup']['inline_keyboard'][0]
            query = {'from': {'id': 7}, 'id': str(i), 'data': buttons[0]['callback_data'],
                     'message': {'chat': {'id': 7, 'type': 'private'}, 'message_id': len(sent)}}
            for change in ({'from': {'id': 8}}, {'message': {**query['message'], 'message_id': 0}},
                           {'message': {**query['message'], 'chat': {'id': 8, 'type': 'private'}}}):
                approvals._press('2:second', 7, {**query, **change})
            call.assert_not_called()
            if outcome == 'deny':
                approvals._press('2:second', 7, {**query, 'data': buttons[1]['callback_data']})
            if outcome == 'expire':
                with approvals._db() as db:
                    db.execute('UPDATE proposals SET expires=0')
            with patch.dict(os.environ, SONARR_API_KEY='only-for-test'):
                approvals._press('2:second', 7, query)
                approvals._press('2:second', 7, query)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[0], 'http://sonarr.media.svc.cluster.local:8989/api/v3/system/restart')

    def test_refuse_broad_silence_and_stale_print(self):
        with patch.object(privileged, 'request', return_value=[{'labels': {'alertname':'A', 'pod':'p'}}]) as req:
            with self.assertRaises(ApiError):
                privileged.silence_alert({'labels': {'alertname':'A'}, 'reason':'work', 'minutes':10})
            self.assertEqual(req.call_count, 1)
        with patch.object(everyday, 'request', side_effect=[
            {'result': {'jobs': [{'job_id':'new'}]}},
            {'result': {'status': {'print_stats': {'state':'printing'}}}},
        ]):
            with self.assertRaises(ApiError) as raised:
                everyday.klipper_cancel({'printer':'trident','job_id':'old','filename':'part.gcode'})
            self.assertEqual(raised.exception.status, 409)

    def test_home_controls_reach_only_the_named_devices(self):
        with patch.dict(os.environ, HASS_TOKEN='test'), \
             patch.object(everyday, 'request', return_value={'state': 'on'}) as req:
            for action, args in (
                ('light_set', {'entity_id': 'switch.server_room_a_side_power_outlet_powershare_outlet_1', 'on': False}),
                ('light_set', {'entity_id': 'fan.air_purifier', 'on': False}),
                ('light_set', {'entity_id': ['switch.garage_lights'], 'on': False}),
                ('fan_set', {'entity_id': 'fan.printlab_bambuzled_cooling_fan', 'on': False}),
                ('fan_set', {'entity_id': 'fan.air_purifier', 'on': 'off'}),
                ('vacuum_set', {'command': 'send_command'}),
                ('vacuum_set', {'command': 'start', 'entity_id': 'vacuum.robit_4_litter_box'}),
            ):
                with self.subTest(args), self.assertRaises(ApiError) as raised:
                    server.dispatch('/do/' + action, json.dumps(args).encode())
                self.assertEqual(raised.exception.status, 400)
            req.assert_not_called()
            for action, args, service, entity_id in (
                ('light_set', {'entity_id': 'light.living_room_floor_lamp', 'on': True},
                 'light/turn_on', 'light.living_room_floor_lamp'),
                ('light_set', {'entity_id': 'switch.garage_lights', 'on': False},
                 'switch/turn_off', 'switch.garage_lights'),
                ('fan_set', {'entity_id': 'fan.air_purifier', 'on': True}, 'fan/turn_on', 'fan.air_purifier'),
                ('vacuum_set', {'command': 'dock'}, 'vacuum/return_to_base', everyday.VACUUM),
            ):
                server.dispatch('/do/' + action, json.dumps(args).encode())
                self.assertEqual(req.call_args.args[0], f'{everyday.HASS}/services/{service}')
                self.assertEqual(req.call_args.kwargs['data'], {'entity_id': entity_id})
            req.reset_mock()
            req.return_value = {'state': 'unavailable'}
            for action, args in (('light_set', {'entity_id': 'switch.garage_lights', 'on': True}),
                                 ('vacuum_set', {'command': 'start'})):
                with self.assertRaises(ApiError) as raised:
                    server.dispatch('/do/' + action, json.dumps(args).encode())
                self.assertEqual(raised.exception.status, 409)
            self.assertEqual(req.call_count, 2)

    def test_garage_door_is_pressed_once_and_only_when_open(self):
        clock, door, calls, presses = [1000.0], ['open'], [], []

        def hass(url, **kwargs):
            calls.append(url.removeprefix(everyday.HASS))
            if url.endswith('/cover/close_cover'):
                self.assertEqual(calls[-3], '/services/homeassistant/update_entity')
                presses.append(kwargs['data']['entity_id'])
            return {'state': door[0]}

        def ask(**args):
            return server.dispatch('/do/garage_close', json.dumps(args).encode())[1]

        def at(seconds, state):
            clock[0], door[0] = 1000.0 + seconds, state
            watches._tick()

        def reset():
            clock[0], door[0] = 1000.0, 'open'
            presses.clear()
            send.reset_mock()

        with patch.dict(os.environ, HASS_TOKEN='test'), patch.object(everyday, 'request', side_effect=hass), \
             patch.object(watches.time, 'time', side_effect=lambda: clock[0]), \
             patch.object(watches, '_send') as send:
            for bad in ({'door': 'front', 'in_minutes': 1}, {'door': ['workshop'], 'in_minutes': 1},
                        {'door': 'workshop'}, {'door': 'workshop', 'in_minutes': -1},
                        {'door': 'workshop', 'in_minutes': 721}, {'door': 'workshop', 'in_minutes': 1, 'open': True}):
                with self.subTest(bad), self.assertRaises(ApiError) as raised:
                    ask(**bad)
                self.assertEqual(raised.exception.status, 400)
            for state in ('closed', 'closing', 'unavailable'):
                door[0] = state
                with self.assertRaises(ApiError) as raised:
                    ask(door='workshop', in_minutes=1)
                self.assertEqual(raised.exception.status, 409)
            self.assertEqual(watches.watch_list({})['watches'], [])

            # Moved from 1 minute to 5, then closed at 5 and not before.
            reset()
            first = ask(door='workshop', in_minutes=1)
            self.assertEqual(ask(door='workshop', in_minutes=5)['id'], first['id'])
            at(70, 'open')
            at(299, 'open')
            self.assertEqual(presses, [])
            at(300, 'open')
            self.assertEqual(presses, ['cover.opengarage'])
            with self.assertRaises(ApiError):
                watches.watch_cancel({'id': first['id']})
            watches._recover()
            at(316, 'closing')
            send.assert_not_called()
            at(332, 'closed')
            at(400, 'open')
            self.assertEqual(len(presses), 1)
            send.assert_called_once()
            self.assertIn('Closed the workshop', send.call_args.args[0])

            # Still open afterwards: say so, and don't press again.
            reset()
            ask(door='jackie', in_minutes=0)
            for seconds in (0, 20, 60, 121, 300):
                at(seconds, 'open')
            self.assertEqual(presses, ['cover.jackie_s_side'])
            send.assert_called_once()
            self.assertIn("it's open", send.call_args.args[0])

            # Closed by hand and opened again: the timer is gone.
            reset()
            ask(door='workshop', in_minutes=5)
            at(100, 'closed')
            at(300, 'open')
            self.assertEqual(presses, [])
            send.assert_called_once()

            reset()
            watches.watch_cancel({'id': ask(door='workshop', in_minutes=5)['id']})
            at(300, 'open')
            self.assertEqual(presses, [])
            send.assert_not_called()

            # Unreachable at its time, then back in time or too late.
            for back, pressed in ((400, ['cover.opengarage']), (900, [])):
                reset()
                ask(door='workshop', in_minutes=5)
                at(300, 'unavailable')
                at(back, 'open')
                self.assertEqual(presses, pressed)
                at(back + 20, 'closed')
                send.assert_called_once()

            # Cancelled while the opener was being asked for its state.
            reset()
            timer = ask(door='workshop', in_minutes=0)
            with patch.object(everyday, 'garage_door_state',
                              side_effect=lambda *a, **k: watches.watch_cancel({'id': timer['id']}) and 'open'):
                at(0, 'open')
            self.assertEqual(presses, [])
            send.assert_not_called()

            # The reply to the press is lost: report the door, not the error.
            reset()
            ask(door='workshop', in_minutes=0)
            with patch.object(everyday, 'press_garage_close', side_effect=ApiError(502, 'timeout')) as press:
                at(0, 'open')
                at(20, 'open')
                at(40, 'closed')
            press.assert_called_once()
            self.assertIn('Closed the workshop', send.call_args.args[0])

    def test_watch_cutoff_survives_reconfiguration(self):
        spec = {'repo':'example/project', 'pr':3}
        watches._add('pr', spec, spec, {}, 60)
        watch = watches._add('pr', spec, spec, {'quiet_expiry':True, 'within_minutes':1}, 60)
        self.assertTrue(watch['existing'])
        with patch.object(watches.time, 'time', return_value=watches._timestamp(watch['deadline']) + 65), \
             patch.object(watches, '_send') as send, patch.dict(watches.CHECKS, pr=lambda *args: 'green'):
            watches._tick()
            send.assert_not_called()
            self.assertEqual(watches.watch_list({})['watches'][0]['status'], 'done')

    def test_exclusions_hold_even_if_paperless_ignores_filters(self):
        owner = library_api.PAPERLESS_OWNER
        tags = {'results': [{'id': 7, 'name': 'Private', 'owner': owner}]}
        docs = {'results': [
            dict(id=1, owner=owner, tags=[], title='Receipt', content='Visible'),
            dict(id=2, owner=owner, tags=[4, 7], title='Secret'),
            dict(id=3, owner=owner + 1, tags=[], title='Other'),
            dict(id=4, owner=None, tags=[], title='Unowned'),
        ]}
        with patch.object(library_api, '_paperless', side_effect=[tags, docs, docs] + [tags, docs] * 4):
            hits = library_api.paperless_search({'query': 'receipt'})['documents']
            self.assertEqual([hit['id'] for hit in hits], [1])
            self.assertEqual(library_api.paperless_excerpt({'id': 1})['excerpt'], 'Visible')
            for pk in (2, 3, 4):
                with self.assertRaises(ApiError) as raised:
                    library_api.paperless_excerpt({'id': pk})
                self.assertEqual(raised.exception.status, 404)
        with patch.object(library_api, '_paperless', return_value={'results': []}):
            with self.assertRaises(ApiError) as raised:
                library_api.paperless_search({'query': 'receipt'})
            self.assertEqual(raised.exception.status, 503)

    def test_bookmark_edit_keeps_the_rest_and_never_points_linkwarden_inside(self):
        link = {'id': 5, 'name': 'Old', 'url': 'https://example.com/', 'description': 'Kept', 'icon': 'star',
                'iconWeight': None, 'color': None, 'collection': {'id': 3, 'ownerId': 1, 'name': 'Inbox'},
                'tags': [{'id': 1, 'name': 'dev'}, {'id': 2, 'name': 'Android'}], 'pinnedBy': []}
        with patch.object(library_api, '_linkwarden', return_value={'response': link}) as call:
            library_api.linkwarden_update({'ids': [5], 'add_tags': ['rust', 'dev'], 'remove_tags': ['android']})
            self.assertEqual(call.call_args.kwargs['data'], {
                'id': 5, 'name': 'Old', 'url': 'https://example.com/', 'description': 'Kept', 'icon': 'star',
                'iconWeight': None, 'color': None, 'collection': {'id': 3, 'ownerId': 1},
                'tags': [{'name': 'dev'}, {'name': 'rust'}]})
            call.reset_mock()
            for args in ({'ids': [5], 'url': 'http://10.0.10.1/'}, {'ids': [5], 'url': 'https://nas.cmdcentral.xyz/'},
                         {'ids': [5, 6], 'name': 'Same'}, {'ids': [5]}, {'ids': [], 'pinned': True}):
                with self.assertRaises(ApiError):
                    library_api.linkwarden_update(args)
            call.assert_not_called()

    def test_tag_merge_takes_in_the_tag_that_has_the_name(self):
        tags = {1: 'js', 2: 'JavaScript', 9: 'JavaScript'}
        def call(path, method='GET', data=None):
            if path == 'tags/merge':
                merged.append(data)
                return {'response': {'id': 9}}
            if path.startswith('tags?'):
                return {'data': {'tags': [{'id': 2, 'name': 'JavaScript', '_count': {'links': 4}}], 'nextCursor': None}}
            tag_id = int(path.removeprefix('tags/'))
            return {'response': {'id': tag_id, 'name': tags[tag_id], '_count': {'links': 1}}}
        merged = []
        with patch.object(library_api, '_linkwarden', call):
            library_api.linkwarden_tags_merge({'ids': [1], 'name': 'JavaScript'})
            library_api.linkwarden_tags_merge({'ids': [1, 2], 'name': 'JavaScript'})
            with self.assertRaises(ApiError) as raised:
                library_api.linkwarden_tag_rename({'id': 1, 'name': 'JavaScript'})
        self.assertEqual(merged, [{'tagIds': [1, 2], 'newTagName': 'JavaScript'}] * 2)
        self.assertEqual(raised.exception.status, 409)

    def test_collection_edit_keeps_members_and_delete_needs_it_empty(self):
        member = {'userId': 2, 'canCreate': True, 'canUpdate': False, 'canDelete': False}
        rows = [{'id': 3, 'name': 'Full', 'parentId': None, 'members': [{**member, 'user': {}}], '_count': {'links': 2}},
                {'id': 4, 'name': 'Parent', 'parentId': None, 'members': [], '_count': {'links': 0}},
                {'id': 5, 'name': 'Child', 'parentId': 4, 'members': [], '_count': {'links': 0}}]
        def call(path, method='GET', data=None):
            if method == 'GET':
                return {'response': rows}
            writes.append((method, path, data))
            return {'response': rows[0]}
        writes = []
        with patch.object(library_api, '_linkwarden', call):
            for pk, status in ((3, 409), (4, 409), (6, 404)):
                with self.assertRaises(ApiError) as raised:
                    library_api.linkwarden_collection_delete({'id': pk})
                self.assertEqual(raised.exception.status, status)
            library_api.linkwarden_collection_delete({'id': 5})
            library_api.linkwarden_collection_update({'id': 3, 'parent_id': None})
        self.assertEqual(writes, [('DELETE', 'collections/5', None), ('PUT', 'collections/3', {
            'id': 3, 'name': 'Full', 'members': [member], 'parentId': 'root'})])

    def test_tagging_settings_change_nothing_else_on_the_account(self):
        user = {'id': 1, 'username': 'someone', 'email': 'a@example.com', 'aiTaggingMethod': 'EXISTING',
                'aiPredefinedTags': []}
        def call(path, method='GET', data=None):
            if method == 'GET':
                return {'response': user}
            writes.append((method, path, data))
            return {'response': {**user, **data}}
        writes = []
        with patch.object(library_api, '_linkwarden', call):
            self.assertEqual(library_api.linkwarden_tagging({}), {'method': 'existing', 'predefined_tags': []})
            for args in ({}, {'method': 'predefined'}, {'method': 'EXISTING'}, {'method': []},
                         {'method': 'existing', 'newPassword': 'hunter2hunter2'}, {'username': 'other'},
                         {'predefined_tags': ['x' * 21]}, {'predefined_tags': ['x'] * 21}, {'predefined_tags': 'dev'}):
                with self.assertRaises(ApiError) as raised:
                    library_api.linkwarden_tagging_update(args)
                self.assertEqual(raised.exception.status, 400)
            self.assertEqual(writes, [])
            reply = library_api.linkwarden_tagging_update({'method': 'predefined', 'predefined_tags': ['dev', 'dev ', 'k8s']})
        self.assertEqual(writes, [('PUT', 'users/1', {
            'username': 'someone', 'aiTaggingMethod': 'PREDEFINED', 'aiPredefinedTags': ['dev', 'k8s']})])
        self.assertEqual(reply, {'before': {'method': 'existing', 'predefined_tags': []},
                                 'after': {'method': 'predefined', 'predefined_tags': ['dev', 'k8s']}})

    def test_vault_scope_and_append_only_capture(self):
        spec = importlib.util.spec_from_file_location('vault', Path(__file__).parents[1] / 'obsidian/server.py')
        vault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vault)
        vault.VAULT = self.root
        vault.FOLDERS_FILE = self.root / 'folders'
        vault.FOLDERS_FILE.write_text('Shared')
        vault.READY_FILE = self.root / 'ready'
        vault.READY_FILE.touch()
        for folder in ('Shared', 'Private', vault.INBOX):
            (self.root / folder).mkdir()
            (self.root / folder / 'note.md').write_text('test ' + folder)
        (self.root / 'Shared/link').symlink_to(self.root / 'Private')
        for path in ('Private/note.md', 'Shared/../Private/note.md', 'Shared/link/note.md', 'Hermes Inbox/note.md'):
            with self.assertRaises(vault.Refused):
                vault.read({'path':path})
        self.assertEqual(vault.search({'query':'test'})['total'], 1)
        self.assertEqual(vault.read({'path':'Shared/note.md'})['content'], 'test Shared')
        paths = [vault.capture({'text': text, 'title':'../note'})['path'] for text in ('one','two')]
        self.assertEqual([(self.root / path).read_text() for path in paths], ['one\n','two\n'])
        self.assertTrue(all(Path(path).parent == Path(vault.INBOX) for path in paths))

        vault.SHARED_VAULT = self.root / 'second'
        vault.SHARED_READY_FILE = self.root / 'shared-ready'
        (vault.SHARED_VAULT / 'House').mkdir(parents=True)
        (vault.SHARED_VAULT / 'House/note.md').write_text('test second')
        (vault.SHARED_VAULT / 'link').symlink_to(self.root / 'Private')
        with self.assertRaises(vault.Refused) as raised:
            vault.read({'path':'Shared vault/House/note.md'})
        self.assertEqual(raised.exception.status, 503)
        self.assertIn('unavailable', vault.search({'query':'test'}))
        vault.SHARED_READY_FILE.touch()
        self.assertEqual(vault.read({'path':'Shared vault/House/note.md'})['content'], 'test second')
        found = vault.search({'query':'second'})
        self.assertEqual([hit['path'] for hit in found['results']], ['Shared vault/House/note.md'])
        self.assertNotIn('unavailable', found)
        for path in ('Shared vault/link/note.md', 'Shared vault/../Private/note.md'):
            with self.assertRaises(vault.Refused):
                vault.read({'path':path})

    def test_recipe_import_cannot_make_mealie_fetch_a_url(self):
        args = {'name':'Soup', 'ingredients':['2 cups water'], 'steps':['Boil.']}
        with patch.dict(os.environ, MEALIE_TOKEN='test'), patch.object(everyday, 'request', return_value='soup') as req:
            with self.assertRaises(ApiError):
                everyday.import_recipe({**args, 'url':'https://example.com/'})
            req.assert_not_called()
            self.assertEqual(everyday.import_recipe(args), {'slug':'soup'})
            recipe = json.loads(req.call_args.kwargs['data']['data'])
            self.assertEqual(recipe['recipeIngredient'], ['2 cups water'])

    def test_moving_meal_preserves_scale_notes_and_duration(self):
        old = dict(id=1, userId='owner', groupId='household', title='Soup', text='Use leftovers',
                   recipeId='soup', recipeScale=2, date='2026-12-01', endDate='2026-12-02')
        with patch.dict(os.environ, MEALIE_TOKEN='test'), patch.object(everyday, 'request',
                  side_effect=[old, {**old, 'entryType':'lunch'}]) as req:
            everyday.plan_meal({'id':1, 'date':'2026-12-31', 'meal':'lunch'})
            self.assertEqual(req.call_args.kwargs['data'],
                             {**old, 'date':'2026-12-31', 'endDate':'2027-01-01', 'entryType':'lunch'})

    def test_shared_calendar_needs_approval_only_to_invite_and_has_distinct_uid(self):
        import mail
        args = dict(title='Dinner', start='2030-01-02', end='2030-01-02')
        private = mail.CALDAV_PREFIX + 'personal/'
        shared = mail.CALDAV_PREFIX + 'family/'
        self.assertNotIn('create_shared_invite_event', mail.ACTIONS)
        with patch.dict(os.environ, FASTMAIL_ADDRESS='test@example.org', FASTMAIL_CALDAV_PASSWORD='events',
                        FASTMAIL_INVITE_CALDAV_PASSWORD='invites', FASTMAIL_CALENDAR_URL=private,
                        FASTMAIL_SHARED_CALENDAR_URL=shared), patch.object(mail, 'request') as put:
            with self.assertRaises(ApiError):
                mail.create_private_event({**args, 'calendar': 'Shared'})
            put.assert_not_called()
            first = mail.create_private_event(args)
            self.assertEqual(put.call_args.args[0], private + first['uid'] + '.ics')
            second = server.dispatch('/do/create_shared_event', json.dumps(args).encode())[1]
            self.assertNotEqual(first['uid'], second['uid'])
            self.assertEqual(put.call_args.args[0], shared + second['uid'] + '.ics')
            self.assertNotIn(b'ATTENDEE', put.call_args.kwargs['data'])
            put.reset_mock()
            invite = {**args, 'attendees': ['person@example.org']}
            with self.assertRaises(ApiError) as raised:
                server.dispatch('/do/create_shared_event', json.dumps(invite).encode())
            self.assertEqual(raised.exception.status, 400)
            with patch.object(approvals, 'propose', return_value={'status': 'pending'}) as propose:
                self.assertEqual(server.dispatch('/do/create_shared_invite_event', json.dumps(invite).encode())[0], 202)
            propose.assert_called_once_with('create_shared_invite_event', invite)
            put.assert_not_called()
            invited = mail.PRIVILEGED['create_shared_invite_event'](invite)
            self.assertEqual(put.call_args.args[0], shared + invited['uid'] + '.ics')
            unfolded = put.call_args.kwargs['data'].replace(b'\r\n ', b'')
            self.assertIn(b'mailto:person@example.org', unfolded)

    def test_event_changes_keep_the_rest_and_refuse_what_they_should_not_touch(self):
        import mail
        own = 'hermes-' + 'a' * 40
        def ics(uid, *extra, start='DTSTART;TZID=America/Chicago:20300131T190000'):
            return '\r\n'.join(['BEGIN:VCALENDAR', 'BEGIN:VTIMEZONE', 'BEGIN:STANDARD', 'DTSTART:19700101T000000',
                                'END:STANDARD', 'END:VTIMEZONE', 'BEGIN:VEVENT', 'UID:' + uid, 'SUMMARY:Grab phone\\, ',
                                ' now', start, 'DURATION:PT15M', 'DESCRIPTION:Old', 'SEQUENCE:2', *extra,
                                'BEGIN:VALARM', 'TRIGGER:-PT15M', 'DESCRIPTION:Alarm', 'END:VALARM',
                                'END:VEVENT', 'END:VCALENDAR', ''])
        def reply(*events):
            return ('<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">' + ''.join(
                f'<d:response><d:href>/dav/x/{name}.ics</d:href><d:propstat><d:prop><d:getetag>"e1"</d:getetag>'
                f'<c:calendar-data>{text}</c:calendar-data></d:prop></d:propstat></d:response>'
                for name, text in events) + '</d:multistatus>').encode()
        target = dict(calendar='Calendar', title='Grab phone, now', start='2030-01-31T19:00-06:00')
        personal = mail.CALDAV_PREFIX + 'personal/'
        with patch.dict(os.environ, FASTMAIL_ADDRESS='test@example.org', FASTMAIL_CALDAV_PASSWORD='events',
                        FASTMAIL_CALENDAR_URL=personal, FASTMAIL_SHARED_CALENDAR_URL=mail.CALDAV_PREFIX + 'family/'):
            def run(action, args, *replies):
                with patch.object(mail, 'request', side_effect=[*replies, None]) as req:
                    try:
                        return action(args), req
                    except ApiError as error:
                        self.assertLessEqual(req.call_count, 1, 'refused after writing')
                        return error.status, req

            change = {**target, 'changes': {'title': 'Phone', 'description': None,
                                            'start': '2030-01-31T20:00-06:00', 'end': '2030-01-31T20:15-06:00'}}
            result, req = run(mail.update_own_event, change, reply((own, ics(own))))
            self.assertTrue(result['updated'])
            self.assertEqual((req.call_args.args[0], req.call_args.kwargs['method']), (personal + own + '.ics', 'PUT'))
            self.assertEqual(req.call_args.kwargs['headers']['If-Match'], '"e1"')
            lines = req.call_args.kwargs['data'].decode().split('\r\n')
            for line in ('SUMMARY:Phone', 'DTSTART:20300201T020000Z', 'DTEND:20300201T021500Z', 'SEQUENCE:3',
                         'UID:' + own, 'TRIGGER:-PT15M', 'DESCRIPTION:Alarm', 'DTSTART:19700101T000000'):
                self.assertEqual(lines.count(line), 1, line)
            for gone in ('DURATION:PT15M', 'DESCRIPTION:Old', 'SEQUENCE:2'):
                self.assertNotIn(gone, lines)

            result, req = run(mail.delete_own_event, target, reply((own, ics(own))))
            self.assertEqual((req.call_args.args[0], req.call_args.kwargs['method']), (personal + own + '.ics', 'DELETE'))
            self.assertEqual(req.call_args.kwargs['headers']['If-Match'], '"e1"')

            other = reply(('b', ics('b')))
            self.assertEqual(run(mail.delete_own_event, target, other)[0], 409)
            self.assertEqual(run(mail.update_own_event, change, other)[0], 409)
            self.assertTrue(run(mail.delete_event, target, other)[0]['deleted'])
            for status, events in (
                (409, [(own, ics(own, 'ATTENDEE:mailto:person@example.org'))]),
                (409, [(own, ics(own, 'RRULE:FREQ=DAILY'))]),
                (409, [(own, ics(own)), ('b', ics('b'))]),
                (409, [(own, ics(own, start='DTSTART;TZID=GMT-0700:20300131T190000'))]),
                (404, [(own, ics(own, start='DTSTART;VALUE=DATE:20300131'))]),
                (404, []),
            ):
                for action in (mail.delete_own_event, mail.delete_event):
                    self.assertEqual(run(action, target, reply(*events))[0], status)
            with patch.object(mail, 'request', side_effect=[reply((own, ics(own))), ApiError(412, '')]):
                with self.assertRaises(ApiError) as raised:
                    mail.delete_own_event(target)
                self.assertEqual(raised.exception.status, 409)
            for bad in ({**target, 'calendar': 'Work'}, {**target, 'uid': own}):
                self.assertEqual(run(mail.delete_event, bad)[0], 400)
            for changes in ({}, {'start': '2030-01-31'}, {'title': None}, {'attendees': ['a@example.org']}):
                self.assertEqual(run(mail.update_event, {**target, 'changes': changes})[0], 400)

        for action in ('update_event', 'delete_event'):
            self.assertNotIn(action, server.ACTIONS)
            with patch.object(approvals, 'propose', return_value={'status': 'pending'}) as propose:
                self.assertEqual(server.dispatch('/do/' + action, json.dumps(target).encode())[0], 202)
            propose.assert_called_once_with(action, target)
