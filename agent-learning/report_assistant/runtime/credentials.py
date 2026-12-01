"""当前问答的运行凭据只留在执行上下文，供守卫识别，禁止加入模型载荷和历史。"""

from contextlib import contextmanager
from contextvars import ContextVar


_credentials = ContextVar('private_request_credentials', default=())


@contextmanager
def credential_scope(values):
    """HTTP线程显式传给问答线程；退出总是清理，不串到同一工作线程的下一轮。"""
    token = _credentials.set(tuple(value for value in values if isinstance(value, str) and value))
    try:
        yield
    finally:
        _credentials.reset(token)


def credential_values():
    """返回当前受保护值，仅用于本地匹配，调用方不得序列化或记录。"""
    return _credentials.get()
