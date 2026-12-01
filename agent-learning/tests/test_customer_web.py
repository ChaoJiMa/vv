"""网页适配验收：原会话及加密历史、单轮并发和本机HTTP边界，数据全部虚构。"""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import web
from support.privacy import NoExternalIO, fixtures
from report_assistant.reports.tools import LocalReportTools
from report_assistant.integrations.history import HistoryError, HistoryStore
from report_assistant.runtime.config import ModelSettings
from report_assistant.runtime.streaming import answer_sink
from report_assistant.runtime.credentials import credential_scope, credential_values
from report_assistant.ui.web_app import WebAssistant, WebRequestError
from report_assistant.ui.web_server import make_server


def wait_until(predicate):
    """只等待本地线程状态，不等待外部服务；超时给固定测试失败。"""
    deadline = monotonic() + 5
    while monotonic() < deadline:
        value = predicate()
        if value:
            return value
        sleep(.01)
    raise AssertionError('本地网页任务未及时完成')


class CustomerWebEntryTests(NoExternalIO):
    """入口必须显式选择演示，普通启动不能被终端的demo配置切回虚构报告。"""

    def run_entry(self, arguments):
        with patch.dict(os.environ, {'REPORT_DATA_SOURCE': 'demo', 'REPORT_EXTERNAL_MODEL': 'off'}, clear=True), \
                patch('sys.argv', ['web.py', *arguments]), patch('web.load_dotenv') as load_env, \
                patch('web.WebAssistant') as assistant, patch('web.WebSessions') as sessions, patch('web.make_server') as server, \
                patch('builtins.print'):
            web.main()
            return (assistant if '--demo' in arguments else sessions).call_args.kwargs, load_env.call_count

    def test_normal_start_uses_real_api_even_with_terminal_demo_configuration(self):
        options, env_reads = self.run_entry([])
        self.assertIn('base_url', options)
        self.assertNotIn('report_id', options)
        self.assertNotIn('token', options)
        self.assertEqual(env_reads, 1)

    def test_explicit_demo_keeps_fake_data_and_history_separate(self):
        options, env_reads = self.run_entry(['--demo', '--offline'])
        self.assertEqual(options['source'], 'demo')
        self.assertEqual(options['history_path'].parent.name, 'web-demo')
        self.assertEqual(env_reads, 0)


@unittest.skipUnless(os.name == 'nt', '实际加密历史需要Windows DPAPI')
class CustomerWebAppTests(NoExternalIO):
    """工作线程实际使用DPAPI和SQLite，外部网络及本机配置读取被阻断。"""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.history_path = Path(temporary.name) / 'history.sqlite3'
        self.settings = ModelSettings('zhipu', 'synthetic-model', enabled=False)

    def create_app(self):
        app = WebAssistant(self.settings, history_path=self.history_path,
                           tools_factory=lambda: LocalReportTools(*fixtures()))
        self.addCleanup(app.close)
        wait_until(lambda: not app.snapshot()['loading'])
        self.assertTrue(app.snapshot()['ready'])
        return app

    def test_messages_are_saved_then_restored_in_the_same_conversation(self):
        app = self.create_app()
        job_id = app.submit('你好')
        job = wait_until(lambda: app.job(job_id) if app.job(job_id)['status'] != 'pending' else None)
        self.assertEqual(job['status'], 'complete')
        state = app.snapshot()
        self.assertEqual(len(state['messages']), 2)
        self.assertEqual(state['messages'][0]['text'], '你好')
        self.assertIn('小贝', state['messages'][1]['text'])
        self.assertIsNone(state['pending'])
        # 另一个页面/刷新读取同一快照，不创建新报告或新会话。
        self.assertEqual(app.snapshot()['messages'], state['messages'])
        self.assertNotIn('api_key', json.dumps(state))
        self.assertNotIn('report_id', json.dumps(state))
        app.close()
        restored = self.create_app()
        self.assertEqual(restored.snapshot()['messages'], state['messages'])

    def test_parallel_submit_is_rejected_without_a_second_model_turn(self):
        app = self.create_app()
        entered, release = Event(), Event()
        original = app._conversation.answer
        def held_answer(*args):
            entered.set()
            release.wait(3)
            return original(*args)
        with patch.object(app._conversation, 'answer', side_effect=held_answer):
            job_id = app.submit('谢谢')
            self.assertTrue(entered.wait(2))
            with self.assertRaises(WebRequestError) as result:
                app.submit('你好')
            self.assertEqual(result.exception.status, 409)
            self.assertEqual(app.snapshot()['pending']['id'], job_id)
            release.set()
            wait_until(lambda: app.job(job_id)['status'] == 'complete')
        self.assertEqual(len(app.snapshot()['messages']), 2)

    def test_preview_is_live_before_completion_and_only_final_answer_is_saved(self):
        app = self.create_app()
        entered, release = Event(), Event()
        original = app._conversation.answer
        def held_answer(*args):
            answer_sink()('正在生成的临时文字')
            entered.set()
            release.wait(3)
            return original(*args)
        with patch.object(app._conversation, 'answer', side_effect=held_answer):
            job_id = app.submit('你好')
            self.assertTrue(entered.wait(2))
            job = app.watch_job(job_id, 0, timeout=.1)
            self.assertEqual(job['preview'], '正在生成的临时文字')
            self.assertEqual(app.snapshot()['pending']['preview'], job['preview'])
            self.assertEqual(app.snapshot()['messages'], [])
            release.set()
            wait_until(lambda: app.job(job_id)['status'] == 'complete')
        self.assertEqual(app.job(job_id)['preview'], '')
        self.assertNotIn('临时文字', app.snapshot()['messages'][-1]['text'])

    def test_failed_save_retracts_the_live_preview(self):
        app = self.create_app()
        def failed_answer(*args):
            answer_sink()('临时草稿')
            raise HistoryError('SYNTHETIC_PRIVATE_ERROR')
        with patch.object(app._conversation, 'answer', side_effect=failed_answer):
            job_id = app.submit('你好')
            wait_until(lambda: app.job(job_id)['status'] == 'error')
        self.assertEqual(app.job(job_id)['preview'], '')
        self.assertEqual(app.snapshot()['messages'], [])
        self.assertTrue(app.snapshot()['fatal'])

    def test_history_failure_never_publishes_answer_or_partial_state(self):
        app = self.create_app()
        with patch.object(HistoryStore, 'append', side_effect=HistoryError('SYNTHETIC_PRIVATE_ERROR')):
            job_id = app.submit('你好')
            job = wait_until(lambda: app.job(job_id) if app.job(job_id)['status'] != 'pending' else None)
        self.assertEqual(job['status'], 'error')
        self.assertTrue(app.snapshot()['fatal'])
        self.assertEqual(app.snapshot()['messages'], [])
        self.assertNotIn('SYNTHETIC_PRIVATE_ERROR', json.dumps(job))
        self.assertIn('官方热线', app.snapshot()['contact'])

    def test_unknown_jobs_and_invalid_questions_do_not_create_requests(self):
        app = self.create_app()
        for question in ('', ' ' * 2, '问' * 2001, 123, None, '\ud800'):
            with self.subTest(question_type=type(question).__name__), self.assertRaises(WebRequestError):
                app.submit(question)
        with self.assertRaises(WebRequestError) as result:
            app.job('other-session-job')
        self.assertEqual(result.exception.status, 404)

    def test_entry_credential_never_enters_question_history_or_next_worker_turn(self):
        app = self.create_app()
        secret = 'q9Y4v2P8r7K1z5L6u3D0e2A4'
        with credential_scope((secret,)):
            with self.assertRaises(WebRequestError):
                app.submit('请看' + secret)
        self.assertEqual(app.snapshot()['messages'], [])
        observed = []
        original = app._conversation.answer
        def answer(*args):
            observed.append(credential_values())
            return original(*args)
        with patch.object(app._conversation, 'answer', side_effect=answer):
            with credential_scope((secret,)):
                job = app.submit('谢谢')
            wait_until(lambda: app.job(job)['status'] == 'complete')
            next_job = app.submit('你好')
            wait_until(lambda: app.job(next_job)['status'] == 'complete')
        self.assertEqual(observed, [(secret,), ()])
        self.assertNotIn(secret, json.dumps(app.snapshot()))

    def test_binding_failure_keeps_contact_available_without_publishing_unsafe_error(self):
        def fail():
            raise RuntimeError('SYNTHETIC_PRIVATE_ERROR')
        app = WebAssistant(self.settings, history_path=self.history_path, tools_factory=fail)
        self.addCleanup(app.close)
        state = wait_until(lambda: app.snapshot() if not app.snapshot()['loading'] else None)
        self.assertFalse(state['ready'])
        self.assertIn('官方热线', state['contact'])
        self.assertNotIn('SYNTHETIC_PRIVATE_ERROR', json.dumps(state))
        with self.assertRaises(WebRequestError) as result:
            app.submit('你好')
        self.assertEqual(result.exception.status, 503)

    def test_failed_binding_reconnects_only_on_explicit_request(self):
        attempts = []
        def bind():
            attempts.append(True)
            if len(attempts) == 1:
                raise RuntimeError('SYNTHETIC_PRIVATE_ERROR')
            return LocalReportTools(*fixtures())
        app = WebAssistant(self.settings, history_path=self.history_path, tools_factory=bind)
        self.addCleanup(app.close)
        wait_until(lambda: not app.snapshot()['loading'])
        self.assertFalse(app.snapshot()['ready'])
        self.assertEqual(len(attempts), 1)
        app.reconnect()
        wait_until(lambda: app.snapshot()['ready'])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(app.snapshot()['messages'], [])
        with self.assertRaises(WebRequestError) as result:
            app.reconnect()
        self.assertEqual(result.exception.status, 409)
        self.assertEqual(len(attempts), 2)


class ReportBindingTests(NoExternalIO):
    """后台自动关联严格复用授权列表，页面没有任意报告ID读取能力。"""

    def test_multiple_reports_without_explicit_binding_never_choose_first(self):
        api = SimpleNamespace(list_my_reports=lambda page: {'total': 2, 'records': [
            {'reportId': 'synthetic-a'}, {'reportId': 'synthetic-b'}]},
            load_selected_report=lambda *args: self.fail('不允许猜选第一份报告'))
        with self.assertRaises(WebRequestError):
            WebAssistant._load_report(api, '')

    def test_explicit_binding_is_found_only_in_the_authorized_pages(self):
        selected = []
        order, catalog = fixtures()
        def listing(page):
            return {'total': 21, 'records': [{'reportId': 'synthetic-a' if page == 1 else 'synthetic-bound'}]}
        def load(page, report_id):
            selected.append((page, report_id))
            return order
        api = SimpleNamespace(list_my_reports=listing, load_selected_report=load)
        with patch('report_assistant.ui.web_app.LocalReportTools', side_effect=lambda value: LocalReportTools(value, catalog)):
            tools = WebAssistant._load_report(api, 'synthetic-bound')
        self.assertEqual(tools.theme, order['report_data']['template']['theme'])
        self.assertEqual(selected, [(2, 'synthetic-bound')])
        with self.assertRaises(WebRequestError):
            WebAssistant._load_report(api, 'not-authorized')
        self.assertEqual(len(selected), 1)


class CustomerWebHTTPTests(unittest.TestCase):
    """只连接测试创建的127.0.0.1服务器，app为内存桩，不访问业务及模型。"""

    def setUp(self):
        self.calls = []
        class FakeApp:
            def snapshot(inner):
                return {'ready': True, 'loading': False, 'messages': [], 'pending': None}
            def submit(inner, question):
                self.calls.append(question)
                return 'synthetic-job'
            def job(inner, job_id):
                raise WebRequestError('消息不存在。', 404)
            def reconnect(inner):
                self.calls.append('reconnect')
        self.app = FakeApp()
        self.server = make_server(self.app, 0)
        self.thread = Thread(target=lambda: self.server.serve_forever(poll_interval=.05), daemon=True)
        self.thread.start()
        self.addCleanup(self.cleanup_server)
        status, headers, _ = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.cookie = headers['Set-Cookie'].split(';')[0]
        _, _, body = self.request('GET', '/api/session', headers={'Cookie': self.cookie})
        self.csrf = json.loads(body)['csrf']

    def cleanup_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body.encode('utf-8') if isinstance(body, str) else body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def post_headers(self):
        return {'Cookie': self.cookie, 'X-CSRF-Token': self.csrf, 'Content-Type': 'application/json'}

    def test_real_http_cookie_csrf_and_final_task_contract(self):
        status, headers, body = self.request('POST', '/api/messages', json.dumps({'question': '你好'}), self.post_headers())
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)['id'], 'synthetic-job')
        self.assertEqual(self.calls, ['你好'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])

    def test_cross_site_and_untrusted_hosts_cannot_send_messages(self):
        for change in ({'Origin': 'https://untrusted.invalid'}, {'Host': 'untrusted.invalid'},
                       {'Sec-Fetch-Site': 'cross-site'}, {'X-CSRF-Token': 'bad'}, {'Cookie': ''},
                       {'X-CSRF-Token': '\u00e9'}, {'Cookie': 'xiaobei_session="\u00e9"'}):
            status, _, _ = self.request('POST', '/api/messages', json.dumps({'question': '不能入队'}),
                                         {**self.post_headers(), **change})
            self.assertEqual(status, 403)
        self.assertEqual(self.calls, [])

    def test_full_http_pool_delivers_busy_response_and_recovers(self):
        """Windows关闭含未读请求的连接不能吞掉503，释放槽位后仍能正常服务。"""
        wait_until(lambda: self.server._slots._value == 32)
        for _ in range(32):
            self.assertTrue(self.server._slots.acquire(blocking=False))
        try:
            for _ in range(12):
                for method, payload in (('GET', None), ('POST', '{"question":"虚构请求"}')):
                    status, headers, body = self.request(method, '/api/messages', payload, self.post_headers())
                    self.assertEqual(status, 503)
                    self.assertEqual(body, b'')
                    self.assertEqual(headers.get('Connection'), 'close')
        finally:
            for _ in range(32):
                self.server._slots.release()
        self.assertEqual(self.request('GET', '/api/session', headers={'Cookie': self.cookie})[0], 200)
        self.assertEqual(self.calls, [])

    def test_busy_connection_drain_has_total_deadline(self):
        """满载拒绝后持续滴入字节也只能清理50毫秒，不能阻塞后续连接。"""
        import socket
        wait_until(lambda: self.server._slots._value == 32)
        for _ in range(32):
            self.assertTrue(self.server._slots.acquire(blocking=False))
        stopped = Event()
        connection = socket.create_connection(('127.0.0.1', self.server.server_port), timeout=2)
        def drip():
            try:
                while not stopped.wait(.01):
                    connection.sendall(b' ')
            except OSError:
                pass
        sender = Thread(target=drip, daemon=True)
        try:
            connection.sendall(b'GET / HTTP/1.0\r\nX-Drip: ')
            self.assertIn(b'503', connection.recv(1024))
            sender.start()
            started = monotonic()
            self.assertEqual(self.request('GET', '/')[0], 503)
            self.assertLess(monotonic() - started, .5)
        finally:
            stopped.set()
            connection.close()
            if sender.ident is not None:
                sender.join(2)
            for _ in range(32):
                self.server._slots.release()
        self.assertEqual(self.request('GET', '/api/session', headers={'Cookie': self.cookie})[0], 200)

    def test_rejected_post_drain_has_total_deadline(self):
        """未通过CSRF的POST也只能限时清理，滴流正文不能长期占住HTTP槽位。"""
        import socket
        wait_until(lambda: self.server._slots._value == 32)
        stopped = Event()
        connection = socket.create_connection(('127.0.0.1', self.server.server_port), timeout=2)
        def drip():
            try:
                while not stopped.wait(.01):
                    connection.sendall(b' ')
            except OSError:
                pass
        sender = Thread(target=drip, daemon=True)
        try:
            request = (f'POST /api/messages HTTP/1.0\r\nHost: 127.0.0.1:{self.server.server_port}\r\n'
                       'Content-Length: 16000\r\nContent-Type: application/json\r\n\r\nx')
            connection.sendall(request.encode('ascii'))
            self.assertIn(b'403', connection.recv(1024))
            sender.start()
            deadline = monotonic() + .8
            while self.server._slots._value < 32 and monotonic() < deadline:
                sleep(.01)
            self.assertEqual(self.server._slots._value, 32)
        finally:
            stopped.set()
            connection.close()
            if sender.ident is not None:
                sender.join(2)
        self.assertEqual(self.calls, [])

    def test_request_handler_is_released_without_waiting_for_cyclic_gc(self):
        """请求结束后计时器不得循环持有处理对象，避免高频请求累积socket和线程句柄。"""
        import gc
        import weakref
        from unittest.mock import patch
        handler_type = self.server.RequestHandlerClass
        original = handler_type.finish
        references = []
        wait_until(lambda: self.server._slots._value == 32)
        def finished(handler):
            references.append(weakref.ref(handler))
            original(handler)
        enabled = gc.isenabled()
        gc.disable()
        try:
            with patch.object(handler_type, 'finish', finished):
                for _ in range(12):
                    self.assertEqual(self.request('GET', '/api/session', headers={'Cookie': self.cookie})[0], 200)
                wait_until(lambda: len(references) == 12 and all(ref() is None for ref in references))
        finally:
            if enabled:
                gc.enable()
            gc.collect()

    def test_no_report_selection_or_path_traversal_endpoint_exists(self):
        status, _, body = self.request('GET', '/../../.env', headers={'Cookie': self.cookie})
        self.assertEqual(status, 404)
        self.assertNotIn(b'OPENAI_API_KEY', body)
        for body in ('{"question":"你好","report_id":"other"}', '{"question":"一","question":"二"}', '[]'):
            status, _, _ = self.request('POST', '/api/messages', body, self.post_headers())
            self.assertEqual(status, 400)
        self.assertEqual(self.calls, [])

    def test_input_size_and_session_access_are_bounded(self):
        status, _, _ = self.request('GET', '/api/session')
        self.assertEqual(status, 401)
        for size in (16001, 100000):
            with self.subTest(size=size):
                status, _, _ = self.request('POST', '/api/messages', 'x' * size, self.post_headers())
                self.assertEqual(status, 400)
        status, _, _ = self.request('GET', '/api/turn?id=unknown', headers={'Cookie': self.cookie})
        self.assertEqual(status, 404)

    def test_reconnect_requires_csrf_and_accepts_no_identity_parameters(self):
        status, _, _ = self.request('POST', '/api/reconnect', '{}', {'Cookie': self.cookie, 'Content-Type': 'application/json'})
        self.assertEqual(status, 403)
        status, _, _ = self.request('POST', '/api/reconnect', '{"report_id":"other"}', self.post_headers())
        self.assertEqual(status, 400)
        self.assertEqual(self.calls, [])
        status, _, body = self.request('POST', '/api/reconnect', '{}', self.post_headers())
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(body)['status'], 'connecting')
        self.assertEqual(self.calls, ['reconnect'])

    def test_sse_flushes_preview_before_final_and_reuses_existing_job(self):
        release = Event()
        self.addCleanup(release.set)
        self.app.job = lambda _: {'id': 'synthetic-job', 'status': 'pending', 'revision': 1, 'preview': '生成中'}
        def watch(*args):
            release.wait(2)
            return {'id': 'synthetic-job', 'status': 'complete', 'revision': 2, 'preview': '', 'answer': '正式回答'}
        self.app.watch_job = watch
        status, _, _ = self.request('GET', '/api/stream?id=synthetic-job')
        self.assertEqual(status, 401)
        connection = HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.request('GET', '/api/stream?id=synthetic-job', headers={'Cookie': self.cookie})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('Content-Type'), 'text/event-stream; charset=utf-8')
            lines = [response.readline().decode('utf-8') for _ in range(4)]
            self.assertIn('event: turn\n', lines)
            self.assertIn('生成中', ''.join(lines))
            self.assertNotIn('正式回答', ''.join(lines))
            release.set()
            self.assertIn('正式回答', response.read().decode('utf-8'))
        finally:
            release.set()
            connection.close()
        self.assertEqual(self.calls, [])
