"""网页流式回调上下文：只在当前问答线程启用，不改变终端或评测的默认协议。"""

from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
import time

import httpx
from openai import APITimeoutError


_answer_sink = ContextVar('answer_stream_sink', default=None)
_model_sink = ContextVar('model_text_sink', default=None)


@contextmanager
def answer_stream(sink):
    """绑定本轮网页草稿接收器，退出或异常时恢复，防止后续会话串流。"""
    token = _answer_sink.set(sink)
    try:
        yield
    finally:
        _answer_sink.reset(token)


def answer_sink():
    """仅返回当前执行上下文的接收器；不放入模型参数或持久化记录。"""
    return _answer_sink.get()


@contextmanager
def model_output(sink):
    """每个模型请求单独绑定正文增量接收器，路由与工具读取阶段不启用。"""
    token = _model_sink.set(sink)
    try:
        yield
    finally:
        _model_sink.reset(token)


def model_sink():
    """Responses适配器用它决定是否将已收到的正文增量交给本地草稿解析器。"""
    return _model_sink.get()


def emit_model_text(text, channel='text'):
    """只接收正文或固定提交结论工具的参数；推理和其他工具参数不进入此出口。"""
    sink = model_sink()
    if sink is not None and isinstance(text, str) and text:
        sink(text, channel)


def collect_chat_stream(client, options):
    """收集智谱/DeepSeek的真实增量，重建原会话需要的完整工具消息。

    工具调用仍在完整响应后执行；只提前解析固定submit_report_analysis的正文。
    保留请求时限并限制事件数、文本总量，截断、过滤及缺失结束状态交由原校验拒绝。
    """
    started, size, content, calls, finish = time.monotonic(), 0, [], {}, None
    stream = client.chat.completions.create(**{**options, 'stream': True})
    try:
        for count, chunk in enumerate(stream, 1):
            if time.monotonic() - started > options['timeout']:
                raise APITimeoutError(request=httpx.Request('POST', 'https://model.invalid/stream'))
            size += len(chunk.model_dump_json().encode('utf-8'))
            if count > 4096 or size > 2_000_000:
                raise ValueError('模型流超过本地读取预算。')
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            if isinstance(delta.content, str):
                content.append(delta.content)
                emit_model_text(delta.content)
            for part in delta.tool_calls or []:
                row = calls.setdefault(part.index, {'id': '', 'name': '', 'arguments': '', 'emitted': 0})
                if part.id:
                    row['id'] += part.id
                if part.function:
                    row['name'] += part.function.name or ''
                    row['arguments'] += part.function.arguments or ''
                if row['name'] == 'submit_report_analysis':
                    emit_model_text(row['arguments'][row['emitted']:], 'call:' + str(part.index))
                    row['emitted'] = len(row['arguments'])
            if choice.finish_reason:
                finish = choice.finish_reason
    finally:
        stream.close()
    rebuilt = [SimpleNamespace(id=row['id'], function=SimpleNamespace(
        name=row['name'], arguments=row['arguments'])) for _, row in sorted(calls.items())]
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish or 'length',
        message=SimpleNamespace(content=''.join(content), tool_calls=rebuilt or None))])
