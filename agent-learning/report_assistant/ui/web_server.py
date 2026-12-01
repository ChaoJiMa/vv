"""仅回环地址的网页HTTP入口：静态白名单、同源校验及后台任务SSE订阅。"""

from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import socket
from threading import BoundedSemaphore, Timer
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from report_assistant.ui.web_app import WebRequestError
from report_assistant.ui.web_sessions import WebSessions
from report_assistant.runtime.credentials import credential_scope


STATIC_ROOT = Path(__file__).resolve().parents[2] / 'web'
STATIC_FILES = {'/': ('index.html', 'text/html; charset=utf-8'),
                '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
                '/styles.css': ('styles.css', 'text/css; charset=utf-8')}


class _BoundedHTTPServer(ThreadingHTTPServer):
    """最多32个处理线程，头和正文共用10秒读取预算，另保留单次读取超时。"""

    daemon_threads = True
    REQUEST_TIMEOUT = 10

    def __init__(self, *args, **kwargs):
        self._slots = BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(self.REQUEST_TIMEOUT)
        return connection, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n')
                # Windows直接关闭带未读请求的socket可能以RST吞掉503。先送FIN，再有界清理；
                # 不为拒绝请求创建额外线程，最多读取64KiB，总清理预算50毫秒。
                request.shutdown(socket.SHUT_WR)
                deadline = monotonic() + .05
                remaining = 65536
                while remaining:
                    budget = deadline - monotonic()
                    if budget <= 0:
                        break
                    # 使用总截止时间，避免不断滴入字节的连接独占接入线程。
                    request.settimeout(budget)
                    chunk = request.recv(min(remaining, 8192))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _same_token(value, expected):
    """随机令牌只含ASCII；畸形请求头直接拒绝，不能使常量时间比较抛出异常。"""
    return isinstance(value, str) and value.isascii() and secrets.compare_digest(value, expected)


def make_server(app, port=8765):
    """构造按浏览器及报告隔离的回环服务；直接注入app仅用于显式演示与测试。"""
    sessions = app if isinstance(app, WebSessions) else WebSessions(None, demo_app=app)

    class Handler(BaseHTTPRequestHandler):
        """只记录固定响应，关闭默认请求日志以避免问题、标识及请求头进入日志。"""
        def setup(self):
            """从连接处理开始计时，滴流字节不能延长整次请求的输入期限。"""
            super().setup()
            self._read_deadline = monotonic() + self.server.REQUEST_TIMEOUT
            self._read_timer = Timer(self.server.REQUEST_TIMEOUT, self._expire_read)
            self._read_timer.daemon = True
            self._read_timer.start()

        def _expire_read(self):
            """半关闭读端唤醒头/正文读取；保留写端以便返回固定拒绝响应。"""
            try:
                self.connection.shutdown(socket.SHUT_RD)
            except OSError:
                pass

        def _read_complete(self):
            """输入读取结束即释放计时器，不能把Java验权或SSE生成算作慢请求。"""
            self._read_timer.cancel()
            if monotonic() >= self._read_deadline:
                raise TimeoutError('请求读取超时。')

        def finish(self):
            # Timer.function绑定当前handler；清除反向引用，避免已结束请求等待循环GC才释放。
            timer, self._read_timer = self._read_timer, None
            try:
                timer.cancel()
                super().finish()
            except OSError:
                # 客户端断开和截止半关闭不输出可能携带用户请求的异常堆栈。
                pass

        def handle(self):
            """读取截止或客户中断可能由Windows抛出连接异常，按关闭连接处理。"""
            try:
                super().handle()
            except OSError:
                pass

        def log_message(self, *_):
            pass

        def _reply(self, status, body, content_type='application/json; charset=utf-8', *, cookie=False):
            self._read_timer.cancel()
            encoded = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(encoded)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            if cookie:
                # Lax允许从业务报告页顶层跳入并保留其他标签页；所有API仍拒绝跨站且写入检查CSRF。
                self.send_header('Set-Cookie', f'xiaobei_session={self.session_id}; HttpOnly; SameSite=Lax; Path=/')
            self.end_headers()
            try:
                self.wfile.write(encoded)
                self.wfile.flush()
            except OSError:
                pass
            # 拒绝POST时可能仍有未读正文。先送完响应并半关闭写端，再限量限时清理，
            # 避免Windows以RST关闭含未读数据的连接，吞掉客户应看到的错误提示。
            unread = getattr(self, '_unread_body', 0)
            if unread:
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                    deadline = monotonic() + .2
                    remaining = min(unread, 65536)
                    while remaining > 0:
                        budget = deadline - monotonic()
                        if budget <= 0:
                            break
                        # 已撤销读取计时器，此处必须另用总期限，不能按每个字节续期。
                        self.connection.settimeout(budget)
                        chunk = self.rfile.read1(min(remaining, 8192))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except OSError:
                    pass

        def _origin_ok(self, *, navigation=False):
            host = self.headers.get('Host', '')
            allowed = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
            if host not in allowed:
                return False
            if navigation and self.headers.get('Sec-Fetch-Mode') == 'navigate' and self.headers.get('Sec-Fetch-Dest') == 'document':
                return True
            return (self.headers.get('Sec-Fetch-Site') != 'cross-site'
                    and self.headers.get('Origin', 'http://' + host) == 'http://' + host)

        def _session_cookie(self):
            try:
                cookie = SimpleCookie(self.headers.get('Cookie', ''))
                value = cookie['xiaobei_session'].value
                return value if value.isascii() else ''
            except (KeyError, ValueError, CookieError):
                return ''

        def _stream(self, app, job, conversation):
            """按真实草稿版本推送SSE；断开只停止订阅，不重发问题或终止后台保存。"""
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Accel-Buffering', 'no')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.connection.settimeout(15)
            self.close_connection = True
            try:
                while True:
                    # 等待期间可能到期/撤权，必须在写出当前快照之前复核；最终结果不使用缓存。
                    sessions.resolve(self.session_id, conversation, force=job['status'] != 'pending')
                    encoded = json.dumps(job, ensure_ascii=False).encode('utf-8')
                    revision = job['revision']
                    self.wfile.write(f'id: {revision}\nevent: turn\ndata: '.encode('ascii') + encoded + b'\n\n')
                    self.wfile.flush()
                    if job['status'] != 'pending':
                        return
                    while True:
                        # 长流也重新核对cookie/句柄时限，不能因保持连接而无限延长授权。
                        sessions.resolve(self.session_id, conversation, force=False)
                        update = app.watch_job(job['id'], revision, 5)
                        if update is not None:
                            job = update
                            break
                        sessions.resolve(self.session_id, conversation, force=False)
                        self.wfile.write(b': heartbeat\n\n')
                        self.wfile.flush()
            except WebRequestError as error:
                try:
                    data = json.dumps({'status': error.status, 'error': str(error)}, ensure_ascii=False).encode('utf-8')
                    self.wfile.write(b'event: denied\ndata: ' + data + b'\n\n')
                    self.wfile.flush()
                except OSError:
                    pass
                return
            except OSError:
                # 浏览器断线不将SDK/历史异常转成流内容，重连可获取当前安全快照。
                return

        def do_GET(self):
            """页面与会话初始化不读取业务凭据；后续API须携带本机同源会话。"""
            self._read_complete()
            path = urlsplit(self.path).path
            if not self._origin_ok(navigation=path == '/'):
                return self._reply(403, {'error': '无法访问此页面。'})
            if path in STATIC_FILES:
                filename, content_type = STATIC_FILES[path]
                try:
                    body = (STATIC_ROOT / filename).read_bytes()
                except OSError:
                    return self._reply(503, {'error': '页面暂时不可用，请稍后重试。'})
                if path == '/':
                    try:
                        self.session_id, _ = sessions.browser(self._session_cookie(), peer=self.client_address[0])
                    except WebRequestError as error:
                        return self._reply(error.status, {'error': str(error)})
                return self._reply(200, body, content_type, cookie=path == '/')
            if path == '/favicon.ico':
                return self._reply(204, b'', 'image/x-icon')
            try:
                self.session_id = self._session_cookie()
                csrf = sessions.csrf(self.session_id)
                conversation = self.headers.get('X-Conversation-ID', '')
                if path == '/api/session':
                    return self._reply(200, {**sessions.snapshot(self.session_id, conversation), 'csrf': csrf})
                if path in {'/api/turn', '/api/stream'}:
                    params = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=4)
                    if any(len(values) != 1 for values in params.values()):
                        raise ValueError()
                    conversation = params.get('conversation', [conversation])[0]
                    bound_app = sessions.resolve(self.session_id, conversation)
                    job = bound_app.job(params.get('id', [''])[0])
                    if path == '/api/stream':
                        with sessions.stream_slot(self.session_id, conversation):
                            return self._stream(bound_app, job, conversation)
                    return self._reply(200, job)
            except WebRequestError as error:
                return self._reply(error.status, {'error': str(error)})
            except ValueError:
                return self._reply(400, {'error': '消息格式不正确。'})
            return self._reply(404, {'error': '页面不存在。'})

        def do_POST(self):
            """只接收有限长度的普通问题，拒绝跨站、未知键和非JSON请求。"""
            try:
                self._unread_body = max(0, int(self.headers.get('Content-Length', '0')))
            except ValueError:
                self._unread_body = 0
            self.session_id = self._session_cookie()
            path = urlsplit(self.path).path
            ticket_exchange = path == '/api/entry-ticket'
            try:
                csrf = sessions.csrf(self.session_id)
            except WebRequestError:
                csrf = None
            # 票据交换只接受业务服务器带显式凭据调用，不使用浏览器cookie作为授权。
            allowed_ticket = ticket_exchange and not self.headers.get('Origin') and not self.headers.get('Sec-Fetch-Site')
            if (not self._origin_ok() or (ticket_exchange and not allowed_ticket)
                    or (not ticket_exchange and (csrf is None or not _same_token(self.headers.get('X-CSRF-Token', ''), csrf)))):
                return self._reply(403, {'error': '连接已更新，请刷新页面重试。'})
            if path not in {'/api/entry-ticket', '/api/bootstrap', '/api/messages', '/api/reconnect'}:
                return self._reply(404, {'error': '操作不存在。'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 16000 or self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    raise ValueError()
                def unique_pairs(pairs):
                    data = {}
                    for key, value in pairs:
                        if key in data:
                            raise ValueError()
                        data[key] = value
                    return data
                body = self.rfile.read(length)
                self._unread_body -= len(body)
                self._read_complete()
                if len(body) != length:
                    raise ValueError()
                payload = json.loads(body.decode('utf-8'), object_pairs_hook=unique_pairs)
                if ticket_exchange:
                    if not isinstance(payload, dict) or set(payload) != {'reportId', 'token'}:
                        raise ValueError()
                    ticket = sessions.issue_ticket(payload['reportId'], payload['token'])
                    return self._reply(201, {'ticket': ticket, 'expires_in': 60})
                if path == '/api/bootstrap':
                    if isinstance(payload, dict) and set(payload) == {'ticket'}:
                        conversation = sessions.consume_ticket(self.session_id, payload['ticket'])
                    elif isinstance(payload, dict) and set(payload) == {'reportId', 'token'}:
                        conversation = sessions.bootstrap(self.session_id, payload['reportId'], payload['token'])
                    else:
                        raise ValueError()
                    return self._reply(202, {'conversation': conversation})
                bound_app = sessions.resolve(self.session_id, self.headers.get('X-Conversation-ID', ''))
                if path == '/api/reconnect':
                    if not isinstance(payload, dict) or payload:
                        raise ValueError()
                    bound_app.reconnect()
                    return self._reply(202, {'status': 'connecting'})
                if not isinstance(payload, dict) or set(payload) != {'question'}:
                    raise ValueError()
                conversation = self.headers.get('X-Conversation-ID', '')
                sessions.message_limit(self.session_id, conversation)
                with credential_scope(sessions.credentials(self.session_id, conversation)):
                    job_id = bound_app.submit(payload['question'])
                return self._reply(202, {'id': job_id})
            except WebRequestError as error:
                return self._reply(error.status, {'error': str(error)})
            except (ValueError, UnicodeError, TypeError, OSError):
                return self._reply(400, {'error': '消息格式不正确，请重新输入。'})

    server = _BoundedHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    return server
