"""报告正文HTTP失败分类与重选提示回归；只用内存响应和虚构报告标识。"""

from contextlib import redirect_stdout
import io
from unittest.mock import patch

import httpx

from report_assistant.integrations.api import MY_REPORTS_PATH, REPORT_DATA_PATH, ReportApi
from report_assistant.integrations.http import ReportApiError
from report_assistant.ui.report_selection import select_report
from support.privacy import NoExternalIO


REPORT_ID = 'SYNTHETIC_REPORT_ID'
HIDDEN_MESSAGE = 'SYNTHETIC_RESPONSE_SECRET'


class ApiHttpStatusTests(NoExternalIO):
    """检查固定阶段和状态分类，不读取本机配置，也不发起真实HTTP请求。"""

    def api(self, status):
        """列表始终成功，只有正文接口返回指定状态；响应正文故意放入敏感标记。"""
        def respond(request):
            if request.url.path == MY_REPORTS_PATH:
                return httpx.Response(200, json={'code': 200, 'data': {
                    'records': [{'reportId': REPORT_ID, 'title': '虚构报告'}], 'total': 1}})
            self.assertEqual(request.url.path, REPORT_DATA_PATH)
            return httpx.Response(status, headers={'location': 'https://synthetic.invalid/private'},
                                  json={'code': 403, 'message': HIDDEN_MESSAGE})

        return ReportApi('https://synthetic.invalid', 'SYNTHETIC_TOKEN', httpx.MockTransport(respond))

    def test_body_statuses_have_fixed_distinct_safe_messages(self):
        expected = {302: '暂不能直接访问', 400: '请求未成功', 401: '登录状态未通过验证',
                    403: '访问被拒绝', 404: '未找到所请求的接口或报告',
                    408: '服务响应超时', 429: '请求暂时受限',
                    500: '服务暂不可用', 502: '服务暂不可用', 503: '服务暂不可用'}
        for status, fragment in expected.items():
            with self.subTest(status=status):
                api = self.api(status)
                try:
                    with self.assertRaises(ReportApiError) as caught:
                        api.load_selected_report(1, REPORT_ID)
                    message = str(caught.exception)
                    self.assertIn('报告正文接口', message)
                    self.assertIn(fragment, message)
                    self.assertFalse(caught.exception.suggest_reselect)
                    for marker in (HIDDEN_MESSAGE, REPORT_ID, 'SYNTHETIC_TOKEN',
                                   'synthetic.invalid', 'location'):
                        self.assertNotIn(marker, message)
                finally:
                    api.close()

    def test_503_selection_prompt_suggests_waiting_instead_of_reselection(self):
        api, output = self.api(503), io.StringIO()
        try:
            with patch('builtins.input', side_effect=['1', 'exit']), redirect_stdout(output):
                self.assertIsNone(select_report(api))
        finally:
            api.close()
        text = output.getvalue()
        self.assertIn('读取失败：报告正文接口所在服务暂不可用，请稍后再试。', text)
        self.assertNotIn('请重新选择', text)
        self.assertNotIn(HIDDEN_MESSAGE, text)

    def test_non_http_business_failure_keeps_existing_reselection_contract(self):
        """业务包装失败仍沿用原固定提示与默认重选信号，不混为HTTP 503。"""
        error = ReportApiError('虚构业务错误。')
        self.assertTrue(error.suggest_reselect)
