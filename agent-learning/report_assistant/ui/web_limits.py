"""网页资源预算：滑动窗口限制和有限并发，所有计数仅存内存且不记录凭据。"""

from collections import deque
from threading import Lock
from time import monotonic

from report_assistant.ui.web_app import WebRequestError


class WindowLimits:
    """用于少量固定业务键；限制计数表大小，避免限流器自身被无限键占满。"""

    def __init__(self):
        self._lock, self._rows = Lock(), {}

    def take(self, key, limit, window=60):
        """计入一次请求；窗口超额返回429，不等待排队占用HTTP线程。"""
        now = monotonic()
        with self._lock:
            if key not in self._rows and len(self._rows) >= 512:
                self._rows = {name: row for name, row in self._rows.items() if row and row[-1] > now - 60}
                if len(self._rows) >= 512:
                    raise WebRequestError('请求较多，请稍后再试。', 429)
            row = self._rows.setdefault(key, deque())
            while row and row[0] <= now - window:
                row.popleft()
            if len(row) >= limit:
                raise WebRequestError('请求较频繁，请稍后再试。', 429)
            row.append(now)
