"""链接入场、Java身份契约及逐用户逐报告隔离；只使用虚构凭据和内存HTTP。"""

from http.client import HTTPConnection
import json
import os
import socket
from pathlib import Path
import tempfile
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from support.privacy import NoExternalIO, fixtures
from report_assistant.integrations.api import ReportApi, USER_INFO_PATH
from report_assistant.integrations.http import ReportApiError
from report_assistant.reports.tools import LocalReportTools
from report_assistant.runtime.config import ModelSettings
from report_assistant.ui.web_app import WebAssistant, WebRequestError
from report_assistant.ui.web_server import make_server
from report_assistant.ui.web_sessions import WebSessions
from test_customer_web import wait_until


class UserIdentityTests(NoExternalIO):
    """身份完全来自Java已验证响应，不从token解码或浏览器userId推断。"""

    def test_identity_uses_form_token_and_only_returns_verified_user_id(self):
        requests = []
        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={'code': 200, 'data': {
                'userId': 'synthetic-user-a', 'userName': '虚构姓名'}})
        api = ReportApi('https://business.invalid', 'SYNTHETIC+TOKEN/=', httpx.MockTransport(handler))
        self.addCleanup(api.close)
        self.assertEqual(api.current_user_id(), 'synthetic-user-a')
        request = requests[0]
        self.assertEqual(request.url.path, USER_INFO_PATH)
        self.assertEqual(request.url.query, b'')
        self.assertEqual(parse_qs(request.content.decode()), {'token': ['SYNTHETIC+TOKEN/=']})
        self.assertEqual(request.headers['token'], 'SYNTHETIC+TOKEN/=')

    def test_missing_identity_and_expired_token_are_rejected(self):
        for status, body in [(200, {'code': 200, 'data': {}}), (401, {'message': 'PRIVATE_ERROR'})]:
            with self.subTest(status=status):
                api = ReportApi('https://business.invalid', 'SYNTHETIC_TOKEN',
                    httpx.MockTransport(lambda _: httpx.Response(status, json=body)))
                self.addCleanup(api.close)
                with self.assertRaises(ReportApiError) as caught:
                    api.current_user_id()
                self.assertNotIn('PRIVATE_ERROR', str(caught.exception))
                if status == 401:
                    self.assertEqual(caught.exception.status_code, 401)

    def test_entry_checks_identity_list_and_matching_body_before_binding(self):
        order, catalog = fixtures(report_id='report-a')
        stages = []
        def handler(request):
            stages.append(request.url.path)
            if request.url.path == USER_INFO_PATH:
                return httpx.Response(200, json={'code': 200, 'data': {'userId': 'user-a'}})
            if request.url.path.endswith('/page'):
                return httpx.Response(200, json={'code': 200, 'data': {
                    'total': 1, 'records': [{'reportId': 'report-a'}]}})
            self.assertEqual(json.loads(request.content), {'reportId': 'report-a'})
            return httpx.Response(200, json={'code': 200, 'data': {
                **order['report_data'], 'report_id': 'report-a'}})
        factory = lambda base, token: ReportApi(base, token, httpx.MockTransport(handler))
        sessions = WebSessions(None, base_url='https://business.invalid')
        with patch('report_assistant.ui.web_sessions.ReportApi', side_effect=factory), \
                patch('report_assistant.ui.web_app.LocalReportTools', side_effect=lambda value: LocalReportTools(value, catalog)):
            user_id, tools = sessions._authorize('SYNTHETIC_TOKEN', 'report-a')
            self.assertEqual(user_id, 'user-a')
            self.assertEqual(tools.theme, 3)
            self.assertEqual(len(stages), 4)  # 身份、列表定位、列表复核、正文。
            stages.clear()
            with self.assertRaises(WebRequestError) as caught:
                sessions._authorize('SYNTHETIC_TOKEN', 'report-other')
            self.assertEqual(caught.exception.status, 403)
            self.assertEqual(stages, [USER_INFO_PATH, '/report-server/my-report/query-user/page'])


@unittest.skipUnless(os.name == 'nt', '历史加密需要Windows DPAPI')
class ReportConversationTests(NoExternalIO):
    """实际Conversation和DPAPI验证身份/报告范围及token轮换，不接入外部模型。"""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = ModelSettings('zhipu', 'synthetic-model', enabled=False)
        self.checked = []

    def authorize(self, token, report_id):
        self.checked.append((token, report_id))
        identities = {'SYNTHETIC_A1': 'user-a', 'SYNTHETIC_A2': 'user-a', 'SYNTHETIC_B': 'user-b'}
        if token not in identities or report_id == 'forbidden':
            raise WebRequestError('无权限。', 403)
        # 有意使用相同底层报告/订单，证明隔离依赖已验证用户和链接报告，而非旧scope。
        return identities[token], LocalReportTools(*fixtures(value=61.25))

    def create_sessions(self):
        sessions = WebSessions(self.settings, base_url='https://business.invalid', history_root=self.root,
                               validator=self.authorize)
        self.addCleanup(sessions.close)
        return sessions

    def enter(self, sessions, token='SYNTHETIC_A1', report_id='report-a', browser=None):
        browser, _ = sessions.browser(browser or '')
        handle = sessions.bootstrap(browser, report_id, token)
        app = sessions.resolve(browser, handle)
        wait_until(lambda: not app.snapshot()['loading'])
        self.assertTrue(app.snapshot()['ready'])
        return browser, handle, app

    def ask(self, app, question='你好'):
        job_id = app.submit(question)
        wait_until(lambda: app.job(job_id)['status'] != 'pending')
        self.assertEqual(app.job(job_id)['status'], 'complete')
        return job_id

    def test_same_user_report_reuses_one_conversation_across_tokens_and_browsers(self):
        sessions = self.create_sessions()
        browser, handle, original = self.enter(sessions)
        self.ask(original)
        other_browser, other_handle, restored = self.enter(sessions, token='SYNTHETIC_A2')
        self.assertIs(original, restored)
        self.assertNotEqual(browser, other_browser)
        self.assertEqual(len(restored.snapshot()['messages']), 2)
        self.assertGreaterEqual(len(self.checked), 2)
        with self.assertRaises(WebRequestError):
            sessions.resolve(other_browser, handle)
        self.assertNotEqual(handle, other_handle)
        _, refreshed_handle, same_browser_app = self.enter(sessions, token='SYNTHETIC_A2', browser=browser)
        self.assertEqual(refreshed_handle, handle)
        self.assertIs(same_browser_app, original)

    def test_different_reports_and_users_are_isolated_even_in_one_browser(self):
        sessions = self.create_sessions()
        browser, handle, app_a = self.enter(sessions)
        job = self.ask(app_a, '谢谢')
        _, report_handle, report_app = self.enter(sessions, report_id='report-b', browser=browser)
        _, user_handle, user_app = self.enter(sessions, token='SYNTHETIC_B', browser=browser)
        self.assertEqual(report_app.snapshot()['messages'], [])
        self.assertEqual(user_app.snapshot()['messages'], [])
        self.assertIs(sessions.resolve(browser, handle), app_a)
        self.assertIs(sessions.resolve(browser, report_handle), report_app)
        self.assertIs(sessions.resolve(browser, user_handle), user_app)
        with self.assertRaises(WebRequestError):
            report_app.job(job)
        self.ask(report_app, '你好')
        self.assertEqual(app_a.snapshot()['messages'][0]['text'], '谢谢')

    def test_restart_restores_only_the_verified_user_report_history(self):
        first = self.create_sessions()
        _, _, app = self.enter(first)
        self.ask(app)
        first.close()
        restored = self.create_sessions()
        _, _, same = self.enter(restored, token='SYNTHETIC_A2')
        _, _, different = self.enter(restored, token='SYNTHETIC_B')
        self.assertEqual(len(same.snapshot()['messages']), 2)
        self.assertEqual(different.snapshot()['messages'], [])
        content = b''.join(path.read_bytes() for path in self.root.glob('*.sqlite3'))
        for secret in (b'SYNTHETIC_A1', b'SYNTHETIC_A2', b'user-a', '你好'.encode()):
            self.assertNotIn(secret, content)

    def test_failed_entry_never_uses_existing_conversation_or_local_login(self):
        sessions = self.create_sessions()
        browser, handle, app = self.enter(sessions)
        self.ask(app)
        with patch('report_assistant.integrations.auth.ReportAuth.login', side_effect=AssertionError('不允许登录')):
            for token, report_id in [('SYNTHETIC_EXPIRED', 'report-a'), ('SYNTHETIC_A1', 'forbidden')]:
                with self.assertRaises(WebRequestError):
                    sessions.bootstrap(browser, report_id, token)
        self.assertEqual(sessions.snapshot(browser)['messages'], [])
        self.assertIs(sessions.resolve(browser, handle), app)

    def test_expired_handle_and_malformed_credentials_fail_closed(self):
        sessions = self.create_sessions()
        with patch('report_assistant.ui.web_sessions.monotonic', return_value=100):
            browser, handle, _ = self.enter(sessions)
        with patch('report_assistant.ui.web_sessions.monotonic', return_value=3701):
            with self.assertRaises(WebRequestError):
                sessions.resolve(browser, handle)
        for report_id, token in [('', 'TOKEN'), ('../a', 'TOKEN'), ('report-a', ''),
                                 ('report-a', 'TOKEN\nHEADER'), ('report-a', 'a' * 8193)]:
            with self.assertRaises(WebRequestError):
                sessions.validate_entry(report_id, token)


class EntryHTTPTests(unittest.TestCase):
    """用两个HTTP cookie及同浏览器多句柄核对服务端隔离，所有业务均为内存桩。"""

    def setUp(self):
        class FakeApp:
            def __init__(self, settings, **kwargs):
                self.messages, self.jobs = [], {}
            def snapshot(self):
                return {'ready': True, 'loading': False, 'pending': None, 'messages': self.messages,
                        'is_demo': False, 'fatal': False, 'contact': '虚构人工入口'}
            def submit(self, question):
                self.messages.append({'role': 'user', 'text': question})
                self.jobs['job'] = {'id': 'job', 'revision': 1, 'status': 'complete', 'preview': '', 'answer': question}
                return 'job'
            def job(self, job_id):
                if job_id not in self.jobs:
                    raise WebRequestError('消息不存在。', 404)
                return self.jobs[job_id]
            def close(self):
                pass
        self.checked = []
        def authorize(token, report_id):
            self.checked.append((token, report_id))
            if token != 'SYNTHETIC+TOKEN/=':
                raise WebRequestError('登录已过期。', 401)
            return 'synthetic-user', SimpleNamespace()
        self.sessions = WebSessions(None, base_url='https://business.invalid',
            history_root=Path('unused-test-only'), validator=authorize, assistant_factory=FakeApp)
        self.server = make_server(self.sessions, 0)
        self.thread = Thread(target=lambda: self.server.serve_forever(poll_interval=.05), daemon=True)
        self.thread.start()
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.sessions.close()

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers or {})
            response = connection.getresponse()
            raw = response.read()
            data = json.loads(raw) if response.getheader('Content-Type', '').startswith('application/json') else raw
            return response.status, dict(response.getheaders()), data
        finally:
            connection.close()

    def browser(self):
        _, headers, _ = self.request('GET', '/')
        cookie = headers['Set-Cookie'].split(';')[0]
        _, _, state = self.request('GET', '/api/session', headers={'Cookie': cookie})
        return {'Cookie': cookie, 'X-CSRF-Token': state['csrf'], 'Content-Type': 'application/json'}

    def enter(self, headers, report='report-a'):
        status, _, data = self.request('POST', '/api/bootstrap', {'reportId': report, 'token': 'SYNTHETIC+TOKEN/='}, headers)
        self.assertEqual(status, 202)
        return {**headers, 'X-Conversation-ID': data['conversation']}

    def test_cookie_and_handle_are_both_required_for_history_tasks_and_sse(self):
        first, second = self.browser(), self.browser()
        self.assertNotEqual(first['Cookie'], second['Cookie'])
        bound = self.enter(first)
        self.request('POST', '/api/messages', {'question': '只属于报告A'}, bound)
        other_report = self.enter(first, 'report-b')
        _, _, state = self.request('GET', '/api/session', headers=other_report)
        self.assertEqual(state['messages'], [])
        stolen = {**second, 'X-Conversation-ID': bound['X-Conversation-ID']}
        for path in ('/api/session', '/api/turn?id=job', '/api/stream?id=job'):
            self.assertEqual(self.request('GET', path, headers=stolen)[0], 401)
        self.assertEqual(self.request('GET', '/api/turn?id=job', headers=other_report)[0], 404)
        stream = '/api/stream?id=job&conversation=' + bound['X-Conversation-ID']
        status, _, data = self.request('GET', stream, headers=first)
        self.assertEqual(status, 200)
        self.assertIn('只属于报告A', data.decode())
        self.assertGreaterEqual(len(self.checked), 2)

    def test_navigation_accepts_business_redirect_but_cross_site_api_is_rejected(self):
        status, headers, body = self.request('GET', '/?reportId=report-a&token=SYNTHETIC', headers={
            'Sec-Fetch-Site': 'cross-site', 'Sec-Fetch-Mode': 'navigate', 'Sec-Fetch-Dest': 'document'})
        self.assertEqual(status, 200)
        self.assertNotIn(b'SYNTHETIC', body)
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        own = self.browser()
        for change in ({'Sec-Fetch-Site': 'cross-site'}, {'Origin': 'https://foreign.invalid'}, {'X-CSRF-Token': 'wrong'}):
            self.assertEqual(self.request('POST', '/api/bootstrap', {'reportId': 'report-a', 'token': 'SYNTHETIC'}, {**own, **change})[0], 403)
        self.assertEqual(self.checked, [])

    def test_missing_or_invalid_entry_cannot_reveal_an_old_conversation(self):
        headers = self.browser()
        bound = self.enter(headers)
        self.request('POST', '/api/messages', {'question': '旧对话'}, bound)
        _, _, state = self.request('GET', '/api/session', headers=headers)
        self.assertTrue(state['requires_entry'])
        self.assertEqual(state['messages'], [])
        for body in ({'reportId': 'report-a'}, {'reportId': 'report-a', 'token': 'EXPIRED'},
                     {'reportId': 'report-a', 'token': 'SYNTHETIC', 'userId': 'forged'}):
            self.assertGreaterEqual(self.request('POST', '/api/bootstrap', body, headers)[0], 400)
        self.assertEqual(self.request('POST', '/api/messages', {'question': '不能发送'}, headers)[0], 401)

    def test_revoked_token_or_changed_identity_cannot_read_history_or_submit(self):
        for identity in ('revoked', 'other-user'):
            headers = self.enter(self.browser())
            def recheck(*args):
                if identity == 'revoked':
                    raise WebRequestError('无权限。', 403)
                return 'other-user'
            self.sessions.revalidator = recheck
            status, _, body = self.request('POST', '/api/messages', {'question': '不应接受'}, headers)
            self.assertIn(status, (401, 403))
            self.assertNotIn('conversation', body)
            self.assertEqual(self.request('GET', '/api/session', headers=headers)[0], 401)
            self.sessions.revalidator = None

    def test_unconfirmed_upstream_fails_closed_but_can_be_rechecked(self):
        headers = self.enter(self.browser())
        def unavailable(*args):
            raise ReportApiError('PRIVATE_REMOTE_MESSAGE', status_code=503)
        self.sessions.revalidator = unavailable
        status, _, data = self.request('GET', '/api/session', headers=headers)
        self.assertEqual(status, 503)
        self.assertNotIn('PRIVATE_REMOTE_MESSAGE', json.dumps(data))
        self.assertNotIn('messages', data)
        self.sessions.revalidator = None
        self.assertEqual(self.request('GET', '/api/session', headers=headers)[0], 200)

    def test_sse_rechecks_expiry_and_revocation_before_writing_final(self):
        for expires in (True, False):
            clock = [100.0]
            with self.subTest(expires=expires), patch('report_assistant.ui.web_sessions.monotonic', new=lambda: clock[0]):
                headers = self.enter(self.browser())
                conversation = headers['X-Conversation-ID']
                session_id = headers['Cookie'].split('=', 1)[1]
                app = self.sessions.resolve(session_id, conversation)
                app.jobs['job'] = {'id': 'job', 'status': 'pending', 'revision': 0, 'preview': ''}
                def watch(*args):
                    if expires:
                        clock[0] = 3701.0
                    else:
                        def revoked(*args):
                            raise WebRequestError('已撤权。', 403)
                        self.sessions.revalidator = revoked
                    return {'id': 'job', 'status': 'complete', 'revision': 1, 'preview': '', 'answer': 'PRIVATE_LATE_FINAL'}
                app.watch_job = watch
                status, _, body = self.request('GET', '/api/stream?id=job&conversation=' + conversation, headers=headers)
                self.assertEqual(status, 200)
                self.assertIn(b'event: denied', body)
                self.assertNotIn(b'PRIVATE_LATE_FINAL', body)
            self.sessions.revalidator = None

    def test_ticket_is_one_time_scoped_and_legacy_can_be_disabled(self):
        self.sessions.allow_legacy = False
        payload = {'reportId': 'report-a', 'token': 'SYNTHETIC+TOKEN/='}
        headers = self.browser()
        status, _, data = self.request('POST', '/api/entry-ticket', payload, {'Content-Type': 'application/json'})
        self.assertEqual(status, 201)
        ticket = data['ticket']
        self.assertNotIn('SYNTHETIC', json.dumps(data))
        self.assertEqual(self.request('POST', '/api/bootstrap', payload, headers)[0], 400)
        status, _, data = self.request('POST', '/api/bootstrap', {'ticket': ticket}, headers)
        self.assertEqual(status, 202)
        self.assertEqual(self.request('POST', '/api/bootstrap', {'ticket': ticket}, headers)[0], 401)
        for change in ({'Origin': 'https://foreign.invalid'}, {'Sec-Fetch-Site': 'same-origin'}):
            self.assertEqual(self.request('POST', '/api/entry-ticket', payload, {'Content-Type': 'application/json', **change})[0], 403)

    def test_partial_post_body_cannot_hold_connection_indefinitely(self):
        from report_assistant.ui.web_server import _BoundedHTTPServer
        headers = self.browser()
        with patch.object(_BoundedHTTPServer, 'REQUEST_TIMEOUT', .1):
            status, _, _ = self.request('POST', '/api/bootstrap', {}, {**headers, 'Content-Length': '100'})
        self.assertEqual(status, 400)

    def test_dripping_headers_and_body_cannot_extend_read_deadline(self):
        """持续小块输入不能刷新整次读取预算，且被截断正文不能触发Java验权。"""
        from report_assistant.ui.web_server import _BoundedHTTPServer
        headers = self.browser()
        for body_phase in (False, True):
            with self.subTest(body=body_phase), patch.object(_BoundedHTTPServer, 'REQUEST_TIMEOUT', .15):
                client = socket.create_connection(('127.0.0.1', self.server.server_port), timeout=.55)
                stop = Event()
                if body_phase:
                    prefix = ('POST /api/bootstrap HTTP/1.0\r\n'
                              f'Host: 127.0.0.1:{self.server.server_port}\r\n' +
                              ''.join(f'{key}: {value}\r\n' for key, value in headers.items()) +
                              'Content-Length: 1000\r\n\r\n')
                else:
                    prefix = 'GET / HTTP/1.0\r\nX-Slow: '
                client.sendall(prefix.encode('ascii'))
                def drip():
                    while not stop.wait(.03):
                        try:
                            client.sendall(b' ')
                        except OSError:
                            return
                sender = Thread(target=drip, daemon=True)
                started = monotonic()
                sender.start()
                try:
                    try:
                        response = client.recv(4096)
                    except socket.timeout:
                        self.fail('持续输入绕过了请求读取总时限')
                    except ConnectionError:
                        response = b''  # Windows可能用RST而非EOF结束超时滴流连接。
                    self.assertLess(monotonic() - started, .5)
                    self.assertNotIn(b'200 OK', response)
                    self.assertNotIn(b'202 Accepted', response)
                finally:
                    stop.set()
                    sender.join()
                    client.close()
        self.assertEqual(self.checked, [])

    def test_completed_input_deadline_does_not_cut_off_long_sse(self):
        """输入已完整后撤销读取计时器，AI生成超过该预算仍可正常推送完成。"""
        from report_assistant.ui.web_server import _BoundedHTTPServer
        headers = self.enter(self.browser())
        handle = headers['X-Conversation-ID']
        app = self.sessions.resolve(headers['Cookie'].split('=', 1)[1], handle)
        app.jobs['job'] = {'id': 'job', 'status': 'pending', 'revision': 0, 'preview': ''}
        def finish_later(*args):
            Event().wait(.25)
            return {'id': 'job', 'status': 'complete', 'revision': 1, 'answer': '虚构长流完成'}
        app.watch_job = finish_later
        with patch.object(_BoundedHTTPServer, 'REQUEST_TIMEOUT', .1):
            status, _, body = self.request('GET', '/api/stream?id=job&conversation=' + handle, headers=headers)
        self.assertEqual(status, 200)
        self.assertIn('虚构长流完成', body.decode('utf-8'))
        self.assertNotIn(b'event: denied', body)


class WebResourceTests(unittest.TestCase):
    """有界资源在真实拒绝路径上验证，不连接业务或模型。"""

    def manager(self, **kwargs):
        class App:
            def __init__(self, *args, **kwargs):
                pass
            def snapshot(self):
                return {'ready': True, 'loading': False, 'pending': None}
            def close(self):
                pass
        manager = WebSessions(None, history_root=Path('not-created'),
            validator=kwargs.pop('validator', lambda *args: ('synthetic-user', None)), assistant_factory=App, **kwargs)
        self.addCleanup(manager.close)
        return manager

    def test_anonymous_rate_limit_and_eviction_preserve_authorized_browser(self):
        manager = self.manager()
        browser, _ = manager.browser()
        handle = manager.bootstrap(browser, 'report-a', 'SYNTHETIC_TOKEN')
        for index in range(40):
            manager.browser(peer='synthetic-' + str(index))
        self.assertLessEqual(len(manager._browsers), 33)
        self.assertIsNotNone(manager.resolve(browser, handle))
        for _ in range(20):
            manager.browser(peer='rate-test')
        with self.assertRaises(WebRequestError) as caught:
            manager.browser(peer='rate-test')
        self.assertEqual(caught.exception.status, 429)

    def test_only_four_authorizations_can_run_at_once(self):
        release, entered = Event(), Event()
        calls = []
        def held(*args):
            calls.append(True)
            if len(calls) == 4:
                entered.set()
            release.wait(3)
            return 'synthetic-user', None
        manager = self.manager(validator=held)
        browsers = [manager.browser()[0] for _ in range(5)]
        errors = []
        def run(index):
            try:
                manager.bootstrap(browsers[index], 'report-' + str(index), 'SYNTHETIC_TOKEN')
            except WebRequestError as error:
                errors.append(error.status)
        workers = [Thread(target=run, args=(index,)) for index in range(4)]
        try:
            for worker in workers:
                worker.start()
            self.assertTrue(entered.wait(2))
            run(4)
            self.assertEqual(len(calls), 4)
            self.assertIn(429, errors)
        finally:
            release.set()
            for worker in workers:
                worker.join()

    def test_stream_limits_release_slots_and_ticket_expiry_rejects_replay(self):
        manager = self.manager()
        browser, _ = manager.browser()
        handle = manager.bootstrap(browser, 'report-a', 'SYNTHETIC_TOKEN')
        from contextlib import ExitStack
        with ExitStack() as stack:
            stack.enter_context(manager.stream_slot(browser, handle))
            stack.enter_context(manager.stream_slot(browser, handle))
            with self.assertRaises(WebRequestError) as caught:
                stack.enter_context(manager.stream_slot(browser, handle))
            self.assertEqual(caught.exception.status, 429)
        with manager.stream_slot(browser, handle):
            pass
        self.assertEqual(manager._streams, {})
        with patch('report_assistant.ui.web_sessions.monotonic', return_value=100):
            fresh, _ = manager.browser()
            ticket = manager.issue_ticket('report-a', 'SYNTHETIC_TOKEN')
        with patch('report_assistant.ui.web_sessions.monotonic', return_value=161):
            with self.assertRaises(WebRequestError):
                manager.consume_ticket(fresh, ticket)
