"""本地客服压测：真实HTTP/SSE/会话与DPAPI，虚构授权及内存模型，禁止外部连接。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from http.client import HTTPConnection
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from threading import Barrier, Event, Lock, Thread, active_count, enumerate as threads
from time import monotonic, sleep
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def resources():
    """返回当前Windows进程的CPU累计秒、工作集、线程及句柄；不读取环境凭据。"""
    class Counters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('faults', wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in ('peak', 'working', 'peak_paged', 'paged',
            'peak_nonpaged', 'nonpaged', 'pagefile', 'peak_pagefile')]
    kernel, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    process = kernel.GetCurrentProcess()
    memory = Counters()
    memory.cb = ctypes.sizeof(memory)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(process, ctypes.byref(memory), memory.cb):
        raise RuntimeError('无法读取压测进程资源')
    values = [wintypes.FILETIME() for _ in range(4)]
    ctypes.windll.kernel32.GetProcessTimes(process, *(ctypes.byref(value) for value in values))
    cpu = sum((value.dwHighDateTime << 32) + value.dwLowDateTime for value in values[2:]) / 10_000_000
    handles = wintypes.DWORD()
    ctypes.windll.kernel32.GetProcessHandleCount(process, ctypes.byref(handles))
    return {'cpu_seconds': cpu, 'working_mb': round(memory.working / 1048576, 2),
            'threads': active_count(), 'handles': handles.value,
            'conversation_threads': sum(thread.name.startswith('customer-web') for thread in threads())}


class Simulation:
    """只承认本脚本生成的虚构用户；可控延迟用于重现验权并发和模型在途状态。"""
    def __init__(self, reply_seconds, validation_delay):
        self.reply_seconds, self.validation_delay = reply_seconds, validation_delay
        self.gate, self.lock = Event(), Lock()
        self.gate.set()
        self.active_checks, self.peak_checks, self.model_turns = 0, 0, 0

    def authorize(self, token, report_id):
        from report_assistant.ui.web_app import WebRequestError
        match = re.fullmatch(r'LOCAL_LOAD_(\d{4})', token)
        if not match or report_id not in {'load-report', 'load-secondary'}:
            raise WebRequestError('虚构测试凭据无效。', 403)
        index = int(match[1])
        with self.lock:
            self.active_checks += 1
            self.peak_checks = max(self.peak_checks, self.active_checks)
        try:
            sleep(self.validation_delay)
            return 'load-user-' + str(index), make_tools(100 + index + (1000 if report_id == 'load-secondary' else 0), report_id)
        finally:
            with self.lock:
                self.active_checks -= 1


def make_tools(count, report_id='load-report'):
    """独立虚构报告：相同reportId在不同用户下有不同值，便于发现会话或历史串用。"""
    from report_assistant.reports.tools import LocalReportTools
    path = 'NONE_BANK_APPLY_D7_APPLY_COUNT'
    return LocalReportTools({'report_id': report_id, 'is_demo': True,
        'report_data': {'report': {path: count}, 'template': {'theme': 2,
            'modules': [{'moduleId': 9, 'moduleName': '非银行申请'}]}}},
        {'theme': 2, 'fields': [{'module_id': 9, 'module_name': '非银行申请', 'name': '申请次数',
            'path': 'report.' + path, 'window': '近7天', 'frontend_processing': '直接输出原值'}]})


class SimulatedModel:
    """模拟路由/工具/流式正文；真实Conversation仍检查来源与数字并保存加密历史。"""
    def __init__(self, simulation, count):
        self.simulation, self.count, self.phase = simulation, count, 0
        self.chat = NS(completions=NS(create=self.create))

    def create(self, **options):
        if options['messages'][0]['content'].startswith('判断问题属于报告分析'):
            self.phase = 0
            return NS(choices=[NS(finish_reason='stop', message=NS(tool_calls=None,
                content=json.dumps({'route': 'report', 'use_previous': False, 'scope': 'focused'})))])
        self.phase += 1
        if self.phase < 3:
            name, arguments = (('list_report_fields', {'module_ref': 'all', 'offset': 0}) if self.phase == 1
                               else ('read_report_facts', {'field_refs': ['f1']}))
            call = NS(id='load-call-' + str(self.phase), function=NS(name=name, arguments=json.dumps(arguments)))
            if options.get('stream'):
                return self.tool_stream(call)
            return NS(choices=[NS(finish_reason='tool_calls', message=NS(content=None, tool_calls=[call]))])
        text = json.dumps({'sections': [{'text': f'近7天非银行申请次数为{self.count}次。这是可核对的申请记录。',
                                        'sources': ['f1']}]}, ensure_ascii=False)
        with self.simulation.lock:
            self.simulation.model_turns += 1
        if not options.get('stream'):
            return NS(choices=[NS(finish_reason='stop', message=NS(content=text, tool_calls=None))])
        return self.stream(text)

    @staticmethod
    def tool_stream(call):
        """工具参数也走既有分块收集器，避免压测只覆盖正文而绕过真实工具循环。"""
        yield NS(model_dump_json=lambda: '{}', choices=[NS(finish_reason=None,
            delta=NS(content=None, tool_calls=[NS(index=0, id=call.id, function=call.function)]))])
        yield NS(model_dump_json=lambda: '{}', choices=[NS(finish_reason='tool_calls',
            delta=NS(content=None, tool_calls=None))])

    def stream(self, text):
        """发出真实生成器增量；等待时间为模拟值，不宣称真实模型性能。"""
        size = max(1, math.ceil(len(text) / 24))
        pieces = [text[start:start + size] for start in range(0, len(text), size)]
        for piece in pieces:
            sleep(self.simulation.reply_seconds / len(pieces))
            yield NS(model_dump_json=lambda: '{}', choices=[NS(finish_reason=None,
                delta=NS(content=piece, tool_calls=None))])
        if not self.simulation.gate.wait(25):
            raise RuntimeError('模拟模型等待释放超时')
        yield NS(model_dump_json=lambda: '{}', choices=[NS(finish_reason='stop',
            delta=NS(content=None, tool_calls=None))])


def worker(args):
    """压测专用子进程：端口由系统分配，标准输入控制，禁止发起任何网络连接。"""
    from report_assistant.runtime.config import ModelSettings
    from report_assistant.runtime.logging import configure_private_logging
    from report_assistant.ui.web_app import WebAssistant
    from report_assistant.ui.web_sessions import WebSessions
    from report_assistant.ui.web_server import make_server
    configure_private_logging()
    simulation = Simulation(args.reply_seconds, args.validation_delay)
    local = __import__('threading').local()
    def authorize(token, report):
        identity, tools = simulation.authorize(token, report)
        # assistant在bootstrap调用线程构造，把对应虚构值绑定到独立模型工厂。
        local.count = 100 + int(token.rsplit('_', 1)[1]) + (1000 if report == 'load-secondary' else 0)
        return identity, tools
    def factory(settings, **kwargs):
        count = local.count
        def model_factory(stack, settings, **unused):
            return SimulatedModel(simulation, count)
        # _initialize在另一线程执行，不能在短暂patch退出后才读取工厂。
        class LoadAssistant(WebAssistant):
            def _initialize(self):
                with model_lock, patch('report_assistant.ui.web_app.create_model_client', model_factory):
                    super()._initialize()
        return LoadAssistant(settings, **kwargs)
    model_lock = Lock()
    def forbidden_connect(*unused, **kwargs):
        raise RuntimeError('压测工作进程禁止发起网络连接')
    with patch.object(socket.socket, 'connect', forbidden_connect):
        sessions = WebSessions(ModelSettings('zhipu', 'local-load-model'), base_url='https://load.invalid',
            history_root=args.history_root, validator=authorize,
            revalidator=lambda token, report: simulation.authorize(token, report)[0], assistant_factory=factory)
        server = make_server(sessions, 0)
        if server.server_port == 8765:
            raise RuntimeError('禁止使用真实客服端口')
        serving = Thread(target=lambda: server.serve_forever(poll_interval=.05), daemon=True)
        serving.start()
        print(json.dumps({'port': server.server_port, 'pid': os.getpid()}), flush=True)
        try:
            for line in sys.stdin:
                command = json.loads(line)['op']
                if command == 'hold':
                    simulation.gate.clear()
                    result = {'held': True}
                elif command == 'release':
                    simulation.gate.set()
                    result = {'released': True}
                elif command == 'sample':
                    with sessions._lock:
                        result = {**resources(), 'apps': len(sessions._apps),
                            'streams': sum(sessions._streams.values()), 'http_active': 32 - server._slots._value,
                            'peak_checks': simulation.peak_checks, 'model_turns': simulation.model_turns}
                elif command == 'stop':
                    simulation.gate.set()
                    server.shutdown()
                    server.server_close()
                    serving.join()
                    sessions.close()
                    print(json.dumps({'stopped': True, **resources()}), flush=True)
                    return
                else:
                    raise RuntimeError('未知压测控制命令')
                print(json.dumps(result), flush=True)
        finally:
            simulation.gate.set()
            server.shutdown()
            server.server_close()
            serving.join()
            sessions.close()


class Worker:
    """父进程只控制自己启动的子进程；控制通道不经过被测HTTP线程池。"""
    def __init__(self, root, name, reply=1, validation=.005):
        self.lock, self.samples = Lock(), []
        self.error_file = (root / (name + '-worker.log')).open('w', encoding='utf-8')
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(('REPORT_', 'OPENAI_', 'ZHIPU_', 'DEEPSEEK_'))}
        self.process = subprocess.Popen([sys.executable, '-X', 'utf8', '-u', str(Path(__file__).resolve()),
            '--worker', '--history-root', str(root / (name + '-history')), '--reply-seconds', str(reply),
            '--validation-delay', str(validation)], cwd=ROOT, env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.error_file,
            text=True, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW)
        self.port = json.loads(self.process.stdout.readline())['port']
        self.closed = None

    def command(self, op):
        with self.lock:
            self.process.stdin.write(json.dumps({'op': op}) + '\n')
            self.process.stdin.flush()
            line = self.process.stdout.readline()
            if not line:
                raise RuntimeError('压测工作进程未返回控制结果')
            return json.loads(line)

    def close(self):
        if self.closed is not None:
            return
        try:
            self.closed = self.command('stop')
            self.process.wait(timeout=15)
        finally:
            if self.process.poll() is None:
                self.process.terminate()
                self.process.wait(timeout=5)
            self.process.stdin.close()
            self.process.stdout.close()
            self.error_file.close()


class Browser:
    """每个虚拟浏览器独立Cookie/CSRF/句柄，按网页实际HTTP顺序请求。"""
    def __init__(self, port, index):
        self.port, self.index, self.cookie, self.csrf, self.handle = port, index, '', '', ''
        self.completed_turns = 0

    def request(self, method, path, payload=None, *, handle=None):
        connection = HTTPConnection('127.0.0.1', self.port, timeout=30)
        headers = {'Content-Type': 'application/json', 'Cookie': self.cookie,
                   'X-CSRF-Token': self.csrf, 'X-Conversation-ID': self.handle if handle is None else handle}
        try:
            connection.request(method, path, body=json.dumps(payload).encode() if payload is not None else None, headers=headers)
            response = connection.getresponse()
            cookie = response.getheader('Set-Cookie')
            if cookie:
                self.cookie = cookie.split(';')[0]
            raw = response.read()
            try:
                body = json.loads(raw)
            except ValueError:
                body = None
            return response.status, body
        finally:
            connection.close()

    def initialize(self):
        if self.request('GET', '/')[0] != 200:
            raise RuntimeError('browser_rejected')
        status, state = self.request('GET', '/api/session')
        if status != 200:
            raise RuntimeError('pre_session_rejected')
        self.csrf = state['csrf']

    def enter(self, report='load-report', index=None):
        status, body = self.request('POST', '/api/bootstrap', {'reportId': report,
            'token': f'LOCAL_LOAD_{self.index if index is None else index:04d}'})
        if status == 202:
            self.handle = body['conversation']
            self.completed_turns = 0
            for _ in range(100):
                code, state = self.request('GET', '/api/session')
                if code != 200:
                    raise RuntimeError('ready_rejected')
                if not state['loading']:
                    if not state['ready']:
                        raise RuntimeError('initialization_failed')
                    break
                sleep(.01)
            else:
                raise RuntimeError('initialization_timeout')
        return status

    def open_stream(self, job):
        connection = HTTPConnection('127.0.0.1', self.port, timeout=30)
        connection.request('GET', f'/api/stream?id={job}&conversation={self.handle}', headers={'Cookie': self.cookie})
        return connection, connection.getresponse()

    def turn(self):
        started = monotonic()
        status, body = self.request('POST', '/api/messages', {'question': '近7天非银行申请次数是多少？'})
        if status != 202:
            return {'ok': False, 'error': 'submit_' + str(status)}
        connection, response = self.open_stream(body['id'])
        first = None
        try:
            if response.status != 200:
                response.read()
                return {'ok': False, 'error': 'stream_' + str(response.status)}
            event, final = '', None
            while True:
                line = response.readline().decode('utf-8').rstrip('\r\n')
                if not line and response.isclosed():
                    break
                if line.startswith('event: '):
                    event = line[7:]
                if not line.startswith('data: '):
                    continue
                data = json.loads(line[6:])
                if event == 'denied':
                    return {'ok': False, 'error': 'denied_' + str(data['status'])}
                if data.get('preview') and first is None:
                    first = monotonic() - started
                if data.get('status') != 'pending':
                    final = data
                    if first is None and data.get('answer'):
                        # 极快回复可能在订阅前已完成，首段正文就是最终事件，仍属有效回答。
                        first = monotonic() - started
                    break
            if not final or final['status'] != 'complete':
                return {'ok': False, 'error': 'incomplete_task'}
        finally:
            connection.close()
        text = final.get('answer', '')
        match = re.search(r'申请次数为\s*(\d+)次', text)
        valid = match and int(match[1]) == 100 + self.index and 'AI分析未完成' not in text
        status, state = self.request('GET', '/api/session')
        history = [message['text'] for message in state['messages'] if message['role'] == 'assistant'] if status == 200 else []
        # 空历史和相近数字不能误判为隔离成功；每轮必须新增一条本用户的完整答案。
        history_counts = [re.search(r'申请次数为\s*(\d+)次', text) for text in history]
        own = len(history) == self.completed_turns + 1 and all(
            match and int(match[1]) == 100 + self.index for match in history_counts)
        if valid and own:
            self.completed_turns += 1
        return {'ok': bool(valid and own and first is not None), 'error': None if valid and own and first is not None
                else 'answer_or_isolation', 'first_seconds': first, 'complete_seconds': monotonic() - started}


def percentile(values, fraction):
    """小样本使用最近秩，避免把短测结果包装为精确容量预测。"""
    ordered = sorted(value for value in values if value is not None)
    return round(ordered[max(0, math.ceil(len(ordered) * fraction) - 1)], 3) if ordered else None


def plateau(root, count, duration, turns, reply):
    """错开正常入场/提问，遵守生产频率预算；并发在模型生成与SSE期间重叠。"""
    server = Worker(root, 'users-' + str(count), reply=reply)
    stop, samples, results = Event(), [], []
    baseline = server.command('sample')
    browsers = []
    try:
        for index in range(count):
            browser = Browser(server.port, index)
            browser.initialize()
            if browser.enter() != 202:
                raise RuntimeError('warmup_rejected')
            browsers.append(browser)
        warm = server.command('sample')
        def sampling():
            while not stop.wait(.25):
                samples.append(server.command('sample'))
        sampler = Thread(target=sampling, daemon=True)
        sampler.start()
        started = monotonic()
        def run(browser):
            rows = []
            for turn in range(turns):
                target = started + turn * duration / turns + browser.index * .06
                if target > monotonic():
                    sleep(target - monotonic())
                try:
                    rows.append(browser.turn())
                except Exception as error:
                    rows.append({'ok': False, 'error': type(error).__name__})
            return rows
        with ThreadPoolExecutor(max_workers=count) as pool:
            for rows in pool.map(run, browsers):
                results.extend(rows)
        remaining = started + duration - monotonic()
        if remaining > 0:
            sleep(remaining)
        stop.set()
        sampler.join()
        idle = server.command('sample')
        cpu = (idle['cpu_seconds'] - warm['cpu_seconds']) / max(.001, monotonic() - started) * 100
        stats = {'users': count, 'duration_seconds': round(monotonic() - started, 2), 'turns': len(results),
            'successful_turns': sum(row['ok'] for row in results),
            'errors': {key: sum(row.get('error') == key for row in results)
                       for key in {row.get('error') for row in results if not row['ok']}},
            'first_p50_seconds': percentile([row.get('first_seconds') for row in results], .5),
            'first_p95_seconds': percentile([row.get('first_seconds') for row in results], .95),
            'complete_p95_seconds': percentile([row.get('complete_seconds') for row in results], .95),
            'peak_streams': max((row['streams'] for row in samples), default=0),
            'peak_http': max((row['http_active'] for row in samples), default=0),
            'cpu_one_core_average_percent': round(cpu, 2),
            'peak_working_mb': max((row['working_mb'] for row in samples), default=0),
            'peak_threads': max((row['threads'] for row in samples), default=0),
            'peak_handles': max((row['handles'] for row in samples), default=0),
            'baseline': baseline, 'warm': warm, 'idle': idle}
    finally:
        stop.set()
        server.close()
    stats['closed'] = server.closed
    return stats


def boundaries(root):
    """独立进程验证受控拒绝和隔离，不清空或抬高生产限流计数。"""
    checks = []
    server = Worker(root, 'boundaries', reply=.08)
    try:
        first, second = Browser(server.port, 1), Browser(server.port, 2)
        for browser in (first, second):
            browser.initialize()
            assert browser.enter() == 202
        server.command('hold')
        status, job = first.request('POST', '/api/messages', {'question': '近7天非银行申请次数是多少？'})
        assert status == 202
        checks.append({'case': 'same_conversation_pending', 'expected': 409,
            'actual': first.request('POST', '/api/messages', {'question': '重复问题'})[0]})
        checks.append({'case': 'other_cookie_handle', 'expected': 401,
            'actual': second.request('GET', '/api/session', handle=first.handle)[0]})
        checks.append({'case': 'other_user_task', 'expected': 404,
            'actual': second.request('GET', '/api/turn?id=' + job['id'])[0]})
        server.command('release')
        sleep(.3)
        assert first.enter('load-secondary') == 202
        checks.append({'case': 'other_report_history', 'expected': 0,
            'actual': len(first.request('GET', '/api/session')[1]['messages'])})
    finally:
        server.close()
    server = Worker(root, 'entry-burst', reply=.01, validation=.2)
    try:
        browsers = [Browser(server.port, index) for index in range(5)]
        for browser in browsers:
            browser.initialize()
        barrier = Barrier(5)
        def enter(browser):
            barrier.wait()
            return browser.enter()
        with ThreadPoolExecutor(max_workers=5) as pool:
            statuses = list(pool.map(enter, browsers))
        checks.append({'case': 'four_validation_slots', 'expected': [202] * 4 + [429], 'actual': sorted(statuses)})
    finally:
        server.close()
    server = Worker(root, 'stream-boundary', reply=.08)
    opened = []
    try:
        browsers = [Browser(server.port, index) for index in range(17)]
        for browser in browsers:
            browser.initialize()
            assert browser.enter() == 202
        server.command('hold')
        for browser in browsers:
            status, job = browser.request('POST', '/api/messages', {'question': '近7天非银行申请次数是多少？'})
            assert status == 202
            connection, response = browser.open_stream(job['id'])
            opened.append((connection, response))
        checks.append({'case': 'sixteen_stream_slots', 'expected': [200] * 16 + [429],
                       'actual': [response.status for _, response in opened]})
        server.command('release')
    finally:
        for connection, response in opened:
            response.read()
            connection.close()
        server.close()
    server = Worker(root, 'app-capacity', reply=.01)
    try:
        browsers = [Browser(server.port, index) for index in range(4)]
        for browser in browsers:
            browser.initialize()
        statuses = [browsers[index % 4].enter(index=index) for index in range(33)]
        checks.append({'case': 'thirty_two_report_apps', 'expected': [202] * 32 + [503], 'actual': statuses})
    finally:
        server.close()
    server = Worker(root, 'anonymous-rate', reply=.01)
    try:
        statuses = [Browser(server.port, index).request('GET', '/')[0] for index in range(21)]
        checks.append({'case': 'twenty_new_browsers', 'expected': [200] * 20 + [429], 'actual': statuses})
    finally:
        server.close()
    server = Worker(root, 'message-rate', reply=.01)
    try:
        browser = Browser(server.port, 0)
        browser.initialize()
        assert browser.enter() == 202
        rows = [browser.turn() for _ in range(11)]
        checks.append({'case': 'ten_messages_per_report', 'expected': [True] * 10 + [False],
                       'actual': [row['ok'] for row in rows]})
        checks.append({'case': 'message_rate_status', 'expected': 'submit_429', 'actual': rows[-1].get('error')})
    finally:
        server.close()
    server = Worker(root, 'http-capacity', reply=.01)
    sockets = []
    try:
        for _ in range(32):
            client = socket.create_connection(('127.0.0.1', server.port), timeout=3)
            client.sendall(b'GET / HTTP/1.0\r\nX-Hold: ')
            sockets.append(client)
        deadline = monotonic() + 2
        while server.command('sample')['http_active'] < 32 and monotonic() < deadline:
            sleep(.02)
        checks.append({'case': 'thirty_two_http_threads', 'expected': 503,
            'actual': Browser(server.port, 99).request('GET', '/')[0]})
    finally:
        for client in sockets:
            client.close()
        server.close()
    return [{**row, 'ok': row['expected'] == row['actual']} for row in checks]


def main():
    """默认每档60秒、3轮，独立端口；--quick先验证压测器，不读取本机业务配置。"""
    parser = argparse.ArgumentParser(description='客服本地虚构多用户压测，不连接8765或外部服务')
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--boundaries-only', action='store_true', help='仅执行独立隔离与超额边界复测')
    parser.add_argument('--duration', type=float, default=60)
    parser.add_argument('--turns', type=int, default=3)
    parser.add_argument('--reply-seconds', type=float, default=8)
    parser.add_argument('--validation-delay', type=float, default=.005)
    parser.add_argument('--levels', default='1,3,5,10,16')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--history-root', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != 'nt':
        raise SystemExit('本工具需要Windows DPAPI环境')
    if args.worker:
        worker(args)
        return
    if args.quick:
        args.duration, args.turns, args.reply_seconds = 3, 1, .8
    levels = [int(value) for value in args.levels.split(',')]
    if (not levels or any(value < 1 or value > 16 for value in levels) or args.turns < 1
            or max(levels) * args.turns > 48 or args.duration <= 0 or args.reply_seconds <= 0
            or args.reply_seconds + max(levels) * .06 >= args.duration / args.turns):
        raise SystemExit('参数须给真实限流及每轮完成留出预算；最多16用户、每档48轮')
    from datetime import datetime
    root = args.output or ROOT / '.eval' / 'customer-web-load' / datetime.now().strftime('%Y%m%d-%H%M%S')
    root.mkdir(parents=True, exist_ok=False)
    report = {'kind': 'synthetic_local_load', 'real_java': False, 'real_ai': False,
              'reply_seconds': args.reply_seconds, 'levels': [], 'boundaries': []}
    try:
        for count in ([] if args.boundaries_only else levels):
            row = plateau(root, count, args.duration, args.turns, args.reply_seconds)
            report['levels'].append(row)
            (root / 'results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print(json.dumps({'users': count, 'success': row['successful_turns'], 'turns': row['turns'],
                'peak_streams': row['peak_streams'], 'errors': row['errors']}, ensure_ascii=False), flush=True)
        report['boundaries'] = boundaries(root)
        report['ok'] = all(row['successful_turns'] == row['turns'] and row['closed']['conversation_threads'] == 0
                           for row in report['levels']) and all(row['ok'] for row in report['boundaries'])
    finally:
        (root / 'results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'ok': report['ok'], 'boundary_checks': len(report['boundaries']),
                      'output': str(root)}, ensure_ascii=False), flush=True)
    if not report['ok']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
