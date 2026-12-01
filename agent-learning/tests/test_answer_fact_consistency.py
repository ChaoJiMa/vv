"""事实一致性回归：虚构报告与脚本模型验证正反结论、周期归属和总结来源。"""

import json
import os
from pathlib import Path
import tempfile
import unittest

from support.analysis import report_client
from support.overview import overview_tools, OverviewClient
from support.privacy import NoExternalIO
from report_assistant.conversation.analysis import AnalysisStrategy
from report_assistant.conversation.session import Conversation
from report_assistant.conversation.targets import QuestionTargets
from report_assistant.conversation.wording import correct_module_gaps
from report_assistant.reports.tools import LocalReportTools
from report_assistant.integrations.history import HistoryStore
from report_assistant.security.answer_claims import check_phone_results, check_application_counts
from report_assistant.security.privacy import PrivacyError


class AnswerFactConsistencyTests(NoExternalIO):
    """不读取配置、报告或旧评测产物；每个模型回应均为内存脚本。"""

    @staticmethod
    def phone_tools(value=1):
        """使用已登记页面规则构造一致或不一致的单模块报告。"""
        tools = overview_tools(count=1)
        tools._catalog['fields'][0].update(name='手机号检测结果', path='report.BRS_BASIC_00009',
                                           frontend_processing='实际条件为 value==1 || value==undefined')
        tools._order['report_data']['report']['BRS_BASIC_00009'] = value
        return LocalReportTools(tools._order, tools._catalog)

    @staticmethod
    def count_tools():
        """同一模块提供两个不同周期，防止交换同段已有数字仍被接受。"""
        report, fields = {}, []
        for code, window, count in (('D7', '近7天', 2), ('D15', '近15天', 8)):
            key = f'NONE_BANK_APPLY_{code}_APPLY_COUNT'
            report[key] = count
            fields.append({'module_id': 9, 'module_name': '非银行申请', 'name': '申请次数(柱状图，按窗口)',
                           'path': 'report.' + key, 'window': window,
                           'frontend_processing': '按 近7天/近15天/近1月/近3月/近6月/近1年 顺序组成柱状图数据，取值原样不做分档'})
        order = {'report_id': 'synthetic', 'is_demo': True, 'report_data': {'report': report,
                 'template': {'theme': 2, 'modules': [{'moduleId': 9, 'moduleName': '非银行申请'}]}}}
        return LocalReportTools(order, {'theme': 2, 'fields': fields})

    def test_phone_results_require_the_actual_binary_value(self):
        for expected in ('一致', '不一致'):
            facts = [{'name': '手机号检测结果', 'status': 'provided', 'value': expected}]
            other = '不一致' if expected == '一致' else '一致'
            check_phone_results('手机号检测结果为' + expected + '。', facts)
            check_phone_results('检测结果为“' + expected + '”。', facts)
            check_phone_results('手机号检测结果不是' + other + '。', facts)
            for text in ('手机号检测结果为' + other + '。', '核验结果为' + other + '。',
                         '手机号检测结果不是' + expected + '。'):
                with self.subTest(expected=expected, text=text), self.assertRaises(PrivacyError):
                    check_phone_results(text, facts)

    def test_phone_check_keeps_other_subjects_and_missing_values_separate(self):
        phone = {'name': '手机号检测结果', 'status': 'provided', 'value': '一致'}
        other = {'name': '案件说明', 'status': 'provided', 'value': '其他信息不一致'}
        check_phone_results('手机号检测结果为一致；案件说明为其他信息不一致。', [phone, other])
        with self.assertRaises(PrivacyError):
            check_phone_results('手机号检测结果为不一致；案件说明为其他信息不一致。', [phone, other])
        with self.assertRaises(PrivacyError):
            check_phone_results('手机号检测结果为一致。', [{'name': '手机号检测结果', 'status': 'missing'}])
        with self.assertRaises(PrivacyError):
            check_phone_results('手机号检测结果为一致。', [other])

    def test_phone_negative_observations_keep_polarity_without_accepting_opposite_claims(self):
        """回放关注追问中的完整否定观察；缺失和双重否定仍不能借用相反结论。"""
        facts = [{'name': '手机号检测结果', 'status': 'provided', 'value': '一致'}]
        for prefix in ('未发现', '未见', '没有', '没有发现', '没有出现', '并无', '不存在', '未出现'):
            for middle in ('', '明显', '明显的', '任何'):
                for text in ('手机号检测结果为一致，' + prefix + middle + '不一致情况。',
                             '手机号检测' + prefix + middle + '不一致情况。'):
                    check_phone_results(text, facts)
                    with self.assertRaises(PrivacyError):
                        check_phone_results(text, [{**facts[0], 'value': '不一致'}])
                    with self.assertRaises(PrivacyError):
                        check_phone_results(text, [{'name': '手机号检测结果', 'status': 'missing'}])
        double = '手机号检测结果并非没有不一致。'
        check_phone_results(double, [{**facts[0], 'value': '不一致'}])
        with self.assertRaises(PrivacyError):
            check_phone_results(double, facts)

    def test_phone_target_anchor_does_not_accept_the_opposite_result(self):
        self.assertFalse(QuestionTargets._anchored('手机号检测结果为不一致。',
            {'name': '手机号检测结果', 'status': 'provided', 'value': '一致'}))

    def test_focused_phone_rebuilds_both_wrong_directions_from_verified_facts(self):
        for raw, expected, wrong in ((1, '一致', '不一致'), ('0', '不一致', '一致')):
            with self.subTest(expected=expected):
                conversation = Conversation(self.phone_tools(raw), strategy='analysis', allow_personal=True)
                client = report_client(refs=('f1',), text='手机号检测结果为' + wrong + '。')
                answer = conversation.answer('手机号检测结果是什么', client, 'synthetic-model')
                self.assertIn('手机号检测结果为' + expected + '。', answer)
                self.assertNotIn('手机号检测结果为' + wrong + '。', answer)
                self.assertEqual(len(client.requests), 4)

    def test_module_phone_contradictions_are_not_published(self):
        for raw, wrong in ((1, '不一致'), ('0', '一致')):
            def mutate(stage, value, *_):
                if stage == 'modules':
                    value['modules'][0]['text'] = '手机号检测结果为' + wrong + '。'
                return value
            conversation = Conversation(self.phone_tools(raw), strategy='analysis', allow_personal=True)
            client = OverviewClient(mutate)
            answer = conversation.answer('分析每个模块', client, 'synthetic-model')
            self.assertIn('整体分析暂未完成', answer)
            self.assertNotIn('手机号检测结果为' + wrong + '。', answer)
            self.assertEqual(len(client.requests), 1)

    def test_summary_phone_uses_its_cited_module_results(self):
        for raw, expected, wrong in ((1, '一致', '不一致'), ('0', '不一致', '一致')):
            def mutate(stage, value, *_):
                if stage == 'modules':
                    value['modules'][0]['text'] = '手机号检测结果为' + expected + '。'
                elif stage == 'summary':
                    value['text'] = '手机号检测结果为' + wrong + '。'
                return value
            conversation = Conversation(self.phone_tools(raw), strategy='analysis', allow_personal=True)
            client = OverviewClient(mutate)
            answer = conversation.answer('分析每个模块', client, 'synthetic-model')
            self.assertIn('整体分析暂未完成', answer)
            self.assertNotIn('手机号检测结果为' + wrong + '。', answer)
            self.assertNotIn('**整体总结**', answer)
            self.assertEqual(len(client.requests), 2)

    def test_period_guard_rejects_swaps_other_types_and_unread_sources(self):
        facts = [dict(field_ref='f1', module_ref='m1', name='申请次数', status='provided', window='近7天', value=2),
                 dict(field_ref='f2', module_ref='m1', name='申请次数', status='provided', window='近15天', value=8)]
        names = {'m1': '非银行申请'}
        check_application_counts('近7天申请了2次，近15天共申请8次。', facts, names)
        check_application_counts('近一周的非银行申请次数为2次。', facts, names)
        for text in ('近7天申请了8次，近15天申请了2次。', '近7天银行申请了2次。'):
            with self.subTest(text=text), self.assertRaises(PrivacyError):
                check_application_counts(text, facts, names)
        for source in ([facts[1]], [dict(facts[0], name='申请机构数')],
                       [dict(facts[0], name='申请次数档位')], [dict(facts[0], status='missing')]):
            with self.subTest(source=source), self.assertRaises(PrivacyError):
                check_application_counts('近7天申请了2次。', source, names)

    def test_focused_count_output_checks_each_period(self):
        strategy = AnalysisStrategy(self.count_tools(), allow_personal=True)
        facts = {fact['field_ref']: fact for fact in strategy.projection.read(['f1', 'f2'])}
        for text, wrong in (('近7天申请了2次，近15天申请了8次。', False),
                            ('近7天申请了8次，近15天申请了2次。', True)):
            content = json.dumps({'sections': [{'text': text, 'sources': ['f1', 'f2']}]}, ensure_ascii=False)
            if wrong:
                with self.assertRaises(PrivacyError):
                    strategy._render(content, facts)
            else:
                self.assertIn(text, strategy._render(content, facts))

    def test_count_correction_does_not_borrow_totals_for_other_scopes(self):
        """只规范完整周期次数分句，不能把总次数填入夜间、其他机构或周期范围。"""
        strategy = AnalysisStrategy(self.count_tools(), allow_personal=True)
        facts = strategy.projection.read(['f1', 'f2'])
        for text in ('夜间近7天申请了8次。', '近7天夜间申请了8次。',
                     '银行近7天申请了8次。', '近7天至近15天申请了8次。'):
            with self.subTest(text=text):
                corrected, refs = correct_module_gaps(text, facts, '非银行申请')
                self.assertEqual(text, corrected)
                self.assertEqual([], refs)

    def test_period_guard_does_not_merge_multiple_modules(self):
        """同周期同数值仍是两份机构口径；缺少主语时不把它们合并成总次数。"""
        facts = [dict(field_ref='f1', module_ref='m1', name='申请次数', status='provided', window='近7天', value=2),
                 dict(field_ref='f2', module_ref='m2', name='申请次数', status='provided', window='近7天', value=2)]
        names = {'m1': '银行申请', 'm2': '非银行申请'}
        with self.assertRaises(PrivacyError):
            check_application_counts('近7天申请了2次。', facts, names)
        check_application_counts('银行近7天申请了2次，近7天非银行申请了2次。', facts, names)

    def test_module_counts_correct_colloquial_swaps_without_extra_requests(self):
        for text in ('近7天申请了8次，近15天申请了2次。',
                     '近7天共申请8次，近15天累计申请2次。',
                     '近7天的申请次数为8次；近15天的申请次数是2次。'):
            def mutate(stage, value, *_):
                if stage == 'modules':
                    value['modules'][0]['text'] = text
                elif stage == 'summary':
                    value['text'] = '可关注申请记录。'
                return value
            conversation = Conversation(self.count_tools(), strategy='analysis', allow_personal=True)
            client = OverviewClient(mutate)
            answer = conversation.answer('分析每个模块', client, 'synthetic-model')
            self.assertIn('近7天申请次数为2次', answer)
            self.assertIn('近15天申请次数为8次', answer)
            self.assertNotIn(text, answer)
            self.assertEqual(len(client.requests), 2)

    def test_summary_count_swaps_share_the_existing_single_retry(self):
        def mutate(stage, value, *_):
            if stage == 'modules':
                value['modules'][0]['text'] = '近7天申请了2次，近15天申请了8次。'
            elif stage == 'summary':
                value['text'] = '近7天申请了8次，近15天申请了2次。'
            return value
        conversation = Conversation(self.count_tools(), strategy='analysis', allow_personal=True)
        client = OverviewClient(mutate)
        answer = conversation.answer('分析每个模块', client, 'synthetic-model')
        self.assertNotIn('近7天申请了8次', answer)
        self.assertEqual(len(client.requests), 3)

    @unittest.skipUnless(os.name == 'nt', '正式加密历史依赖Windows DPAPI')
    def test_fact_failures_survive_encrypted_diagnostic_roundtrip(self):
        """正式入口开启历史时，新类别须能加密写回和读取，不能因白名单拒绝而中止。"""
        with tempfile.TemporaryDirectory() as temporary:
            store = HistoryStore(Path(temporary) / 'history.sqlite3')
            self.addCleanup(store.close)
            def phone_mutate(stage, value, *_):
                if stage == 'modules':
                    value['modules'][0]['text'] = '手机号检测结果为不一致。'
                return value
            conversation = Conversation(self.phone_tools(), store, strategy='analysis', allow_personal=True)
            self.assertIn('整体分析暂未完成', conversation.answer(
                '分析每个模块', OverviewClient(phone_mutate), 'synthetic-model'))
            records = store.read_diagnostics()
            self.assertEqual(records[0]['validation']['code'], 'claim')
            self.assertNotIn('手机号检测结果为不一致。', json.dumps(records, ensure_ascii=False))

            def count_mutate(stage, value, *_):
                if stage == 'modules':
                    value['modules'][0]['text'] = '近7天申请了2次，近15天申请了8次。'
                elif stage == 'summary':
                    value['text'] = '近7天申请了8次，近15天申请了2次。'
                return value
            conversation = Conversation(self.count_tools(), store, strategy='analysis', allow_personal=True)
            self.assertIn('整体分析暂未完成', conversation.answer(
                '分析每个模块', OverviewClient(count_mutate), 'synthetic-model'))
            records = store.read_diagnostics()
            self.assertEqual(records[0]['validation']['code'], 'numbers')
            self.assertNotIn('近7天申请了8次', json.dumps(records, ensure_ascii=False))
            store.close()
