"""独立网页的单份报告会话：专属线程复用原问答、流式草稿和加密历史。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
import secrets
from threading import Condition, Lock
from time import monotonic, time

from report_assistant.conversation.session import Conversation
from report_assistant.conversation.service import service_reply
from report_assistant.integrations.history import HistoryError, HistoryStore, default_history_path
from report_assistant.reports.tools import LocalReportTools
from report_assistant.runtime.models import create_model_client
from report_assistant.runtime.streaming import answer_stream
from report_assistant.runtime.credentials import credential_scope, credential_values
from report_assistant.security.text import normalized


class WebRequestError(Exception):
    """仅承载网页可展示的固定提示与HTTP状态，不拼接业务或SDK异常正文。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class _ConversationHistory:
    """网页历史绑定已验证的用户及报告；不依赖token或旧终端的订单历史范围。"""

    def __init__(self, store, scope):
        self.store, self.scope = store, scope

    def read(self, _scope):
        return self.store.read(self.scope)

    def append(self, _scope, entry):
        self.store.append(self.scope, entry)

    def append_diagnostic(self, *args, **kwargs):
        self.store.append_diagnostic(*args, **kwargs)

    def append_module_diagnostic(self, *args, **kwargs):
        self.store.append_module_diagnostic(*args, **kwargs)


class WebAssistant:
    """一个已绑定用户报告对应一个对话，资源由该对话的工作线程拥有。"""

    def __init__(self, settings, *, source='demo', history_path=None, tools_factory=None, history_scope=None):
        """接收服务端验证的工具与历史范围；浏览器不能直接构造会话或选择模型出口。"""
        self.settings, self.source = settings, source
        self.history_path = history_path or default_history_path()
        self.tools_factory = tools_factory
        self.history_scope = history_scope
        self._lock = Lock()
        self._changed = Condition(self._lock)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='customer-web')
        self._stack, self._conversation, self._client = None, None, None
        self._jobs = {}
        self._closed = False
        self._state = {'ready': False, 'loading': True, 'is_demo': source == 'demo', 'messages': [],
                       'pending': None, 'notice': '', 'error': '', 'fatal': False,
                       'contact': service_reply('human', allow_personal=True)}
        self._pool.submit(self._initialize)

    def _bind_api_report(self):
        """普通网页必须由链接会话管理器提供已验证报告，禁止回退本机账号自动登录。"""
        raise WebRequestError('请从报告页面重新进入客服。', 401)

    @staticmethod
    def _report_page(api, report_id, *, deadline=None):
        """定位授权报告页；持续验权复用此方法，不重读报告正文。"""
        if not report_id:
            raise WebRequestError('入口未提供报告，请从报告页面重新进入客服。')
        first = api.list_my_reports(1)
        # 链接ID只是候选；仍须在当前token的授权列表找到，不能直接绕过列表取正文。
        pages = (first['total'] + 19) // 20
        if pages > 100:
            raise WebRequestError('暂时无法关联您的报告，请联系人工客服核实。')
        for page in range(1, pages + 1):
            if deadline is not None and monotonic() >= deadline:
                raise WebRequestError('报告验证超时，请稍后再试。', 503)
            data = first if page == 1 else api.list_my_reports(page)
            if any(row['reportId'] == report_id for row in data['records']):
                return page
        raise WebRequestError('您暂时无法访问这份报告，请从报告页面重新进入客服。', 403)

    @staticmethod
    def _load_report(api, report_id, *, deadline=None):
        """只有授权列表定位成功才读正文，正文标识仍由原客户端复核。"""
        return LocalReportTools(api.load_selected_report(WebAssistant._report_page(api, report_id, deadline=deadline), report_id))

    def _initialize(self):
        """资源和历史均在工作线程创建；不向浏览器输出报告标识、凭据或原始错误。"""
        self._stack = ExitStack()
        try:
            history = HistoryStore(self.history_path)
            self._stack.callback(history.close)
            if self.history_scope is not None:
                history = _ConversationHistory(history, self.history_scope)
            tools = (self.tools_factory() if self.tools_factory else LocalReportTools.demo()
                     if self.source == 'demo' else self._bind_api_report())
            self._conversation = Conversation(tools, history, strategy='analysis', allow_personal=True)
            model_notice = ''
            try:
                self._client = create_model_client(self._stack, self.settings, interactive=False)
            except Exception:
                # 浏览器页面不触发账号授权弹窗或更换计费路线；仍允许已核实本地查询。
                model_notice = '智能解读暂时未连接，您仍可查询明确结果或咨询人工客服。'
            if self._client is not None:
                notice = f'解读时，问题及所需报告内容会发送至{self.settings.provider_name}。'
            elif self.source == 'demo':
                notice = '当前为虚构报告演示，您可以先试试查询报告分数或联系人工客服。'
            else:
                notice = '当前可查询已核实的报告结果，或咨询人工客服。'
            with self._lock:
                self._state.update(ready=True, loading=False, notice=model_notice or notice,
                                   messages=self._messages(self._conversation.local_history))
        except Exception:
            self._stack.close()
            self._conversation = None
            with self._lock:
                self._state.update(loading=False, error='暂时无法连接您的报告，请稍后再试或联系人工客服。')

    @staticmethod
    def _messages(entries):
        """只重建客户问答；不将独立诊断、字段清单或报告原始内容加入网页历史。"""
        messages = []
        for entry in entries:
            messages.extend([{'role': 'user', 'text': entry['question'], 'time': entry['time']},
                             {'role': 'assistant', 'text': entry['answer'], 'time': entry['time']}])
        return messages

    def snapshot(self):
        """HTTP线程只读取安全副本，轮询不进入可能被长问答占用的工作线程。"""
        with self._lock:
            return deepcopy(self._state)

    def reconnect(self):
        """只在初始化失败后按用户操作重新关联；不自动重试或重置已建立的对话。"""
        with self._lock:
            if self._closed:
                raise WebRequestError('对话暂时不可用，请稍后重新打开页面。', 503)
            if self._state['loading'] or self._state['ready']:
                raise WebRequestError('对话正在连接或已连接，请刷新页面查看。', 409)
            self._state.update(loading=True, error='')
            self._pool.submit(self._initialize)

    def submit(self, question):
        """接收唯一在途问题；并发重发不会排队创建第二轮或串用旧上下文。"""
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise WebRequestError('请输入1至2000字的问题。')
        try:
            question.encode('utf-8')
        except UnicodeError:
            raise WebRequestError('消息包含无法识别的字符，请重新输入。') from None
        question = question.strip()
        credentials = credential_values()
        if any(normalized(value).casefold() in normalized(question).casefold() for value in credentials):
            raise WebRequestError('消息含有登录凭据，请移除后再发送。')
        with self._lock:
            if self._closed:
                raise WebRequestError('对话暂时不可用，请稍后重新打开页面。', 503)
            if self._state['loading']:
                raise WebRequestError('正在连接您的报告，请稍候。', 409)
            if self._state['fatal']:
                raise WebRequestError('对话暂时不可用，请稍后重新打开页面。', 503)
            if self._state['pending']:
                raise WebRequestError('小贝正在回答上一条消息，请稍候。', 409)
            if not self._state['ready']:
                raise WebRequestError('暂时无法连接您的报告，您可以通过页面右上角联系人工客服。', 503)
            job_id = secrets.token_urlsafe(24)
            job = {'id': job_id, 'status': 'pending', 'question': question, 'started_at': time(),
                   'revision': 0, 'preview': ''}
            # 仅保留有限完成任务；完整历史由原DPAPI存储保存。
            self._jobs = {key: value for key, value in list(self._jobs.items())[-15:]}
            self._jobs[job_id] = job
            self._state['pending'] = deepcopy(job)
            self._pool.submit(self._answer, job_id, question, credentials)
        return job_id

    def _preview(self, job_id, text):
        """仅在内存保留当前生成草稿；刷新/SSE重连获取同一版本，不写入历史。"""
        with self._changed:
            job = self._jobs[job_id]
            if job['status'] != 'pending' or job['preview'] == text:
                return
            job.update(preview=text, revision=job['revision'] + 1)
            self._state['pending'] = deepcopy(job)
            self._changed.notify_all()

    def _answer(self, job_id, question, credentials=()):
        """临时草稿不入历史，最终答案校验保存后确认；失败撤回草稿且不回显异常。"""
        fatal = False
        try:
            with credential_scope(credentials), answer_stream(lambda text: self._preview(job_id, text)):
                answer = self._conversation.answer(question, self._client, self.settings.model)
            messages = self._messages(self._conversation.local_history)
        except HistoryError:
            fatal = True
            error = '对话记录暂时无法保存，请稍后再试。'
        except Exception:
            error = '这次回答暂未完成，请稍后重试。'
        else:
            with self._changed:
                self._state['messages'] = messages
                self._state['pending'] = None
                job = self._jobs[job_id]
                job.update(status='complete', answer=answer, preview='', revision=job['revision'] + 1)
                self._changed.notify_all()
            return
        with self._changed:
            self._state.update(pending=None, fatal=fatal)
            job = self._jobs[job_id]
            job.update(status='error', error=error, fatal=fatal, preview='', revision=job['revision'] + 1)
            self._changed.notify_all()

    def job(self, job_id):
        """仅允许查询本进程现有任务，不接受报告或业务身份参数。"""
        with self._lock:
            if job_id not in self._jobs:
                raise WebRequestError('这条消息的状态已更新，请刷新页面查看。', 404)
            return deepcopy(self._jobs[job_id])

    def watch_job(self, job_id, revision, timeout=15):
        """等待版本变化或结束，供SSE读线程使用；超时只发心跳，不触发模型请求。"""
        with self._changed:
            if job_id not in self._jobs:
                raise WebRequestError('这条消息的状态已更新，请刷新页面查看。', 404)
            changed = self._changed.wait_for(lambda: self._closed or job_id not in self._jobs
                or self._jobs[job_id]['revision'] > revision, timeout)
            if self._closed:
                raise WebRequestError('对话已关闭，请重新打开页面。', 503)
            if job_id not in self._jobs:
                raise WebRequestError('这条消息的状态已更新，请刷新页面查看。', 404)
            return deepcopy(self._jobs[job_id]) if changed else None

    def close(self):
        """资源关闭也在所属工作线程执行，避免跨线程关闭SQLite连接。"""
        with self._changed:
            if self._closed:
                return
            self._closed = True
            self._changed.notify_all()
        def cleanup():
            if self._stack is not None:
                self._stack.close()
        self._pool.submit(cleanup).result()
        self._pool.shutdown()
