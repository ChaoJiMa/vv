"""链接入场与用户报告会话隔离：Java验权后绑定，浏览器只持有不透明会话标识。"""

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import re
import secrets
from threading import BoundedSemaphore, Lock, RLock
from time import monotonic

from report_assistant.conversation.service import service_reply
from report_assistant.integrations.api import ReportApi
from report_assistant.integrations.history import default_history_path
from report_assistant.ui.web_app import WebAssistant, WebRequestError
from report_assistant.ui.web_limits import WindowLimits


ENTRY_ERROR = '请从报告页面进入客服，链接需包含报告和登录信息。'


def entry_state(error=ENTRY_ERROR):
    """未入场时只提供固定提示和人工入口，不猜测本机用户或已有报告。"""
    return {'ready': False, 'loading': False, 'is_demo': False, 'messages': [], 'pending': None,
            'notice': '进入后，小贝会结合这份报告为您解答。', 'error': error, 'fatal': False,
            'requires_entry': True, 'can_reconnect': False,
            'contact': service_reply('human', allow_personal=True)}


class WebSessions:
    """一个用户的每份报告复用一个Conversation，浏览器和标签页独立绑定。

    当前仍为单进程Windows服务：应用会话只在内存，历史继续DPAPI加密。
    browser cookie不能单独选择任意报告；每个conversation句柄必须属于该cookie。
    """

    def __init__(self, settings, *, base_url='', history_root=None, validator=None,
                 assistant_factory=WebAssistant, demo_app=None, lifetime=3600, max_apps=32,
                 revalidator=None, allow_legacy=True):
        """validator只供离线注入；真实入口固定用配置网关，不接受URL中的网关或userId。"""
        self.settings, self.base_url = settings, base_url
        self.history_root = Path(history_root) if history_root else None
        self.validator, self.assistant_factory = validator, assistant_factory
        self.demo_app, self.lifetime, self.max_apps = demo_app, lifetime, max_apps
        self._lock, self._browsers, self._apps = RLock(), {}, {}
        self._closed = False
        self.revalidator, self.allow_legacy = revalidator, allow_legacy
        self._limits, self._validation_slots = WindowLimits(), BoundedSemaphore(4)
        self._streams, self._tickets = {}, {}

    def _browser(self, session_id):
        """锁内检查空闲到期；绝不因未知cookie创建一个已授权浏览器。"""
        browser = self._browsers.get(session_id)
        if browser is None or monotonic() - browser['touched'] >= self.lifetime:
            self._browsers.pop(session_id, None)
            raise WebRequestError('连接已过期，请从报告页面重新进入客服。', 401)
        browser['touched'] = monotonic()
        return browser

    def browser(self, session_id='', *, peer='local'):
        """GET页面复用现有cookie；新浏览器产生独立cookie/CSRF，允许多标签页共存。"""
        with self._lock:
            if self._closed:
                raise WebRequestError('客服暂时不可用。', 503)
            try:
                browser = self._browser(session_id)
            except WebRequestError:
                self._limits.take(('new-browser', peer), 20)
                now = monotonic()
                self._browsers = {key: row for key, row in self._browsers.items()
                                  if now - row['touched'] < self.lifetime}
                # 匿名预会话不允许占满已登录名额；最多32个，短时到期或回收最旧匿名项。
                anonymous = [(key, row) for key, row in self._browsers.items()
                             if not any(binding['expires'] > now for binding in row['bindings'].values())]
                for key, row in anonymous:
                    if now - row['touched'] >= 120:
                        self._browsers.pop(key, None)
                anonymous = [(key, row) for key, row in anonymous if key in self._browsers]
                if len(anonymous) >= 32:
                    self._browsers.pop(min(anonymous, key=lambda pair: pair[1]['touched'])[0], None)
                if len(self._browsers) >= 128:
                    raise WebRequestError('当前连接较多，请稍后再试。', 503)
                session_id = secrets.token_urlsafe(32)
                browser = {'csrf': secrets.token_urlsafe(32), 'touched': now, 'bindings': {}}
                self._browsers[session_id] = browser
            return session_id, browser['csrf']

    def csrf(self, session_id):
        with self._lock:
            return self._browser(session_id)['csrf']

    def _binding(self, session_id, conversation):
        """锁内核对本地期限和归属；每次网络复核返回后也要再次执行。"""
        browser = self._browser(session_id)
        binding = browser['bindings'].get(conversation)
        if binding is None or binding['expires'] <= monotonic():
            browser['bindings'].pop(conversation, None)
            raise WebRequestError('此报告会话已过期，请从报告页面重新进入客服。', 401)
        return binding

    @contextmanager
    def _validation_slot(self, kind, session_id=''):
        """验权本身有并发及频率预算，不能只在昂贵请求完成后限制对话数量。"""
        self._limits.take(('validation-global',), 300)
        if kind in {'entry', 'ticket'}:
            self._limits.take(('entry-global',), 40)
        if kind == 'entry':
            self._limits.take(('entry-browser', session_id), 10)
        if not self._validation_slots.acquire(blocking=False):
            raise WebRequestError('当前验证较多，请稍后再试。', 429)
        try:
            yield
        finally:
            self._validation_slots.release()

    @staticmethod
    def _safe_validation_error(error):
        if isinstance(error, WebRequestError):
            return error
        status = getattr(error, 'status_code', None)
        if status in {401, 403}:
            return WebRequestError('登录状态或报告权限已失效，请从报告页面重新进入客服。', status)
        return WebRequestError('暂时无法验证报告，请稍后从报告页面重新进入客服。', 503)

    def _check_access(self, token, report_id):
        """持续验权只查身份与授权列表，不重复获取正文；上游不可确认时停止展示。"""
        if self.revalidator is not None:
            return self.revalidator(token, report_id)
        if self.validator is not None:
            return self.validator(token, report_id)[0]
        api = ReportApi(self.base_url, token)
        try:
            api.client.timeout = 5.0
            user_id = api.current_user_id()
            WebAssistant._report_page(api, report_id, deadline=monotonic() + 10)
            return user_id
        finally:
            api.close()

    def _revoke(self, token):
        """只撤销同一凭据的句柄；其他浏览器用新token完成的授权保持独立。"""
        with self._lock:
            for browser in self._browsers.values():
                browser['bindings'] = {handle: row for handle, row in browser['bindings'].items()
                                       if row['credential'] != token}

    def resolve(self, session_id, conversation='', *, force=True):
        """普通API强制复核Java权限；SSE增量最长缓存10秒，最终发送前仍强制复核。"""
        with self._lock:
            self._browser(session_id)
            if self.demo_app is not None:
                return self.demo_app
            binding = self._binding(session_id, conversation)
            needs_check = force or monotonic() - binding['checked'] >= 10
        if needs_check:
            if not binding['check_lock'].acquire(timeout=1):
                raise WebRequestError('报告正在验证，请稍后再试。', 429)
            try:
                with self._validation_slot('recheck'):
                    user_id = self._check_access(binding['credential'], binding['report_id'])
                if user_id != binding['user_id']:
                    raise WebRequestError('登录身份已更新，请从报告页面重新进入客服。', 401)
                with self._lock:
                    if self._binding(session_id, conversation) is not binding:
                        raise WebRequestError('连接已更新，请从报告页面重新进入客服。', 401)
                    binding['checked'] = monotonic()
            except Exception as error:
                safe_error = self._safe_validation_error(error)
                if safe_error.status in {401, 403}:
                    self._revoke(binding['credential'])
                raise safe_error from None
            finally:
                binding['check_lock'].release()
        with self._lock:
            binding = self._binding(session_id, conversation)
            row = self._apps[binding['key']]
            row['touched'] = monotonic()
            return row['app']

    def credentials(self, session_id, conversation):
        """仅供当前请求的问答守卫读取，不能加入HTTP响应、诊断或历史。"""
        with self._lock:
            if self.demo_app is not None:
                return ()
            return (self._binding(session_id, conversation)['credential'],)

    def message_limit(self, session_id, conversation):
        with self._lock:
            key = self._binding(session_id, conversation)['key'] if self.demo_app is None else 'demo'
        self._limits.take(('message-global',), 60)
        self._limits.take(('message', key), 10)

    @contextmanager
    def stream_slot(self, session_id, conversation):
        """每个浏览器报告最多2个SSE、全局16个，退出或异常总是释放。"""
        key = (session_id, conversation)
        with self._lock:
            self._browser(session_id)
            self._limits.take(('stream-open', session_id), 20)
            if sum(self._streams.values()) >= 16 or self._streams.get(key, 0) >= 2:
                raise WebRequestError('实时连接较多，请稍后再试。', 429)
            self._streams[key] = self._streams.get(key, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                count = self._streams.get(key, 1) - 1
                if count:
                    self._streams[key] = count
                else:
                    self._streams.pop(key, None)

    def snapshot(self, session_id, conversation=''):
        if not conversation and self.demo_app is None:
            self.csrf(session_id)
            return entry_state()
        state = self.resolve(session_id, conversation).snapshot()
        return {**state, 'requires_entry': False, 'can_reconnect': True}

    @staticmethod
    def validate_entry(report_id, token):
        """token保持原字节，拒绝空白/换行；报告标识只传Java参数，不拼路径。"""
        if (not isinstance(report_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', report_id)
                or not isinstance(token, str) or not re.fullmatch(r'[\x21-\x7e]{1,8192}', token)):
            raise WebRequestError('入口链接不完整或已失效，请从报告页面重新进入客服。')

    def _authorize(self, token, report_id):
        """先获取Java确认的userId，再从该token授权列表复核指定报告与正文ID。"""
        api = ReportApi(self.base_url, token)
        try:
            api.client.timeout = 5.0
            user_id = api.current_user_id()
            tools = WebAssistant._load_report(api, report_id, deadline=monotonic() + 20)
            return user_id, tools
        finally:
            api.close()

    def _evict_idle(self):
        """锁内只清理没有有效浏览器引用且无在途问答的会话，历史文件保留以便恢复。"""
        now = monotonic()
        live = {binding['key'] for browser in self._browsers.values()
                if now - browser['touched'] < self.lifetime
                for binding in browser['bindings'].values() if binding['expires'] > now}
        for key, row in sorted(self._apps.items(), key=lambda item: item[1]['touched']):
            state = row['app'].snapshot()
            if key not in live and not state['pending'] and not state['loading']:
                row['app'].close()
                del self._apps[key]
                if len(self._apps) < self.max_apps:
                    return

    def bootstrap(self, session_id, report_id, token, *, from_ticket=False):
        """每次链接入场都重新验权；相同userId/reportId即使token刷新也复用原对话。"""
        self.validate_entry(report_id, token)
        with self._lock:
            self._browser(session_id)
            if self._closed or self.demo_app is not None:
                raise WebRequestError('当前入口不接受报告链接。', 400)
            if not self.allow_legacy and not from_ticket:
                raise WebRequestError('请从业务报告页面通过安全入口重新进入。', 400)
        try:
            with self._validation_slot('entry', session_id):
                user_id, tools = (self.validator or self._authorize)(token, report_id)
        except Exception as error:
            raise self._safe_validation_error(error) from None
        if not isinstance(user_id, str) or not user_id.strip():
            raise WebRequestError('登录状态未通过验证，请从报告页面重新进入客服。', 401)
        # 网关纳入范围，避免不同环境同名用户/报告共享历史；token不作为持久化键。
        scope = json.dumps(['customer-web-v2', self.base_url.rstrip('/'), user_id, report_id], ensure_ascii=False)
        key = hashlib.sha256(scope.encode('utf-8')).hexdigest()
        with self._lock:
            browser = self._browser(session_id)
            if self._closed:
                raise WebRequestError('客服暂时不可用。', 503)
            now = monotonic()
            browser['bindings'] = {handle: row for handle, row in browser['bindings'].items()
                                   if row['expires'] > now}
            for handle, binding in browser['bindings'].items():
                if binding['key'] == key:
                    # 重新入场已经完成Java验权：续用该浏览器的同一报告句柄，不因token轮换占满限额。
                    browser['bindings'][handle] = self._grant(key, user_id, report_id, token, now)
                    self._apps[key]['touched'] = now
                    return handle
            if len(browser['bindings']) >= 16:
                raise WebRequestError('当前报告会话较多，请稍后再试。', 429)
            if key not in self._apps:
                if len(self._apps) >= self.max_apps:
                    self._evict_idle()
                if len(self._apps) >= self.max_apps:
                    raise WebRequestError('当前解读较多，请稍后再试。', 503)
                root = self.history_root or default_history_path().parent / 'web-conversations'
                app = self.assistant_factory(self.settings, source='api',
                    history_path=root / (key + '.sqlite3'), history_scope=scope,
                    tools_factory=lambda: tools)
                self._apps[key] = {'app': app, 'touched': monotonic()}
            # 句柄不携带身份，绑定数量有界；不会切换同一浏览器其他标签页的报告。
            handle = secrets.token_urlsafe(24)
            browser['bindings'][handle] = self._grant(key, user_id, report_id, token, now)
            return handle

    def _grant(self, key, user_id, report_id, token, now):
        return {'key': key, 'expires': now + self.lifetime, 'checked': now, 'user_id': user_id,
                'report_id': report_id, 'credential': token, 'check_lock': Lock()}

    def issue_ticket(self, report_id, token):
        """供业务服务器以JSON凭据交换60秒单次票据；只限指定报告，不返回历史或账号信息。"""
        self.validate_entry(report_id, token)
        try:
            with self._validation_slot('ticket'):
                self._check_access(token, report_id)
        except Exception as error:
            raise self._safe_validation_error(error) from None
        with self._lock:
            now = monotonic()
            self._tickets = {key: row for key, row in self._tickets.items() if row['expires'] > now}
            if self._closed or len(self._tickets) >= 128:
                raise WebRequestError('入口暂时繁忙，请稍后再试。', 503)
            ticket = secrets.token_urlsafe(32)
            self._tickets[ticket] = {'report_id': report_id, 'credential': token, 'expires': now + 60}
            return ticket

    def consume_ticket(self, session_id, ticket):
        """先原子消费再验权；并发重放、过期或失败均不能再次使用同一票据。"""
        if not isinstance(ticket, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket):
            raise WebRequestError('入口已失效，请从报告页面重新进入。', 401)
        with self._lock:
            self._browser(session_id)
            grant = self._tickets.pop(ticket, None)
            if grant is None or grant['expires'] <= monotonic():
                raise WebRequestError('入口已失效，请从报告页面重新进入。', 401)
        return self.bootstrap(session_id, grant['report_id'], grant['credential'], from_ticket=True)

    def close(self):
        """停止接收入场，按各自线程关闭会话；业务token从不写入历史或文件。"""
        with self._lock:
            self._closed = True
            apps = [row['app'] for row in self._apps.values()]
            self._apps.clear()
            self._browsers.clear()
            self._tickets.clear()
        for app in apps:
            app.close()
