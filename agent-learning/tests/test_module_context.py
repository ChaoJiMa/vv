"""模块指代只承接上一轮已展示范围；失败时保留范围且不发布未核验小结。"""

from copy import deepcopy
import json
from types import SimpleNamespace

from report_assistant.conversation.session import Conversation
from report_assistant.conversation.analysis_protocol import MODULE_ATTENTION_INSTRUCTION
from report_assistant.reports.tools import LocalReportTools
from report_assistant.integrations.history import HistoryError
from support.analysis import ScriptClient
from support.overview import OverviewClient, overview_tools
from support.privacy import NoExternalIO


class ModuleContextTests(NoExternalIO):
    """全部使用虚构目录与脚本模型，避免读取本机配置、真实报告或外网。"""

    @staticmethod
    def conversation(count=4, history=None):
        return Conversation(overview_tools(count=count), history, strategy='analysis', allow_personal=True)

    def test_catalog_then_these_modules_uses_exact_current_directory(self):
        conversation = self.conversation()
        directory_client = ScriptClient([])
        conversation.answer('目前有哪些模块', directory_client, 'synthetic-model')
        self.assertEqual(conversation.module_context, (20, 21, 22, 23))
        self.assertEqual(directory_client.requests, [])

        client = OverviewClient()
        answer = conversation.answer('给我分析下这些模块', client, 'synthetic-model')
        self.assertIn('整体总结', answer)
        self.assertNotIn('所选模块总结', answer)
        self.assertNotIn('请说明具体指标和周期', answer)
        self.assertEqual(len(client.requests), 2)
        self.assertEqual(conversation.module_context, (20, 21, 22, 23))
        self.assertEqual(len(conversation.analysis_context.field_refs), 4)

    def test_selected_scope_is_reused_without_expanding_to_all_modules(self):
        conversation = self.conversation(count=10)
        conversation.answer('分析前三个模块', OverviewClient(), 'synthetic-model')
        self.assertEqual(conversation.module_context, (20, 21, 22))
        client = OverviewClient()
        answer = conversation.answer('这些模块怎么样', client, 'synthetic-model')
        self.assertIn('所选模块总结', answer)
        self.assertNotIn('**测试模块D**', answer)
        self.assertEqual(len(client.requests), 2)

    def test_catalog_then_problem_and_attention_followups_use_overview_without_field_guessing(self):
        """复现真实两轮问法；模块及总结均收到关注意图，语义路由不再猜栏目名。"""
        for count in (4, 10):
            conversation = self.conversation(count=count)
            conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
            for question in ('这些模块有哪些有问题的', '哪些需要关注'):
                client = OverviewClient()
                answer = conversation.answer(question, client, 'synthetic-model')
                self.assertNotIn('请按当前模块目录', answer)
                self.assertNotIn('关注内容', answer)
                self.assertEqual(conversation.module_context, tuple(range(20, 20 + count)))
                self.assertEqual(len(client.requests), (count + 7) // 8)
                self.assertNotIn('整体总结', answer)
                for request in client.requests:
                    self.assertIn(MODULE_ATTENTION_INSTRUCTION, [row['content'] for row in request['messages']])
                    payload = json.loads(request['messages'][-1]['content'])
                    self.assertEqual(payload['question'], question)
                    self.assertTrue(payload['modules'])

    def test_attention_query_keeps_selected_subset_and_missing_context_does_not_guess(self):
        conversation = self.conversation(count=10)
        conversation.answer('分析前三个模块', OverviewClient(), 'synthetic-model')
        client = OverviewClient()
        answer = conversation.answer('哪些需要关注', client, 'synthetic-model')
        self.assertIn('需要关注的模块', answer)
        self.assertNotIn('**测试模块D**', answer)
        self.assertEqual(conversation.module_context, (20, 21, 22))
        self.assertEqual(len(client.requests), 1)
        fresh, unused = self.conversation(), ScriptClient([])
        self.assertIn('可确定的模块范围', fresh.answer('哪些需要关注', unused, 'synthetic-model'))
        self.assertFalse(unused.requests)

    def test_attention_renders_only_selected_items_and_followup_uses_visible_scope(self):
        """完整检查三个模块，仅展示关注项；正常零值和缺失项都不生成客户小结。"""
        tools = overview_tools(count=3)
        tools._order['report_data']['report']['item_1_0'] = 0
        tools._order['report_data']['report']['item_2_0'] = None
        conversation = Conversation(LocalReportTools(tools._order, tools._catalog), strategy='analysis', allow_personal=True)
        conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
        def mutate(stage, value, payload, count):
            if stage == 'modules':
                for row in value['modules']:
                    row['needs_attention'] = row['module_ref'] == payload['modules'][0]['module_ref']
                    row['text'] = '存在需要核对的记录。' if row['needs_attention'] else ''
            return value
        client = OverviewClient(mutate)
        answer = conversation.answer('这些模块有哪些有问题的', client, 'synthetic-model')
        self.assertIn('**测试模块A**', answer)
        self.assertNotIn('测试模块B', answer)
        self.assertNotIn('测试模块C', answer)
        self.assertNotIn('整体总结', answer)
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(conversation.analysis_context.overview_module_ids, (20, 21, 22))
        self.assertEqual(conversation.module_context, (20,))
        self.assertEqual(conversation.answer('有遗漏的模块吗', ScriptClient([]), 'synthetic-model'),
                         '没有遗漏，上一轮已检查全部3个模块。')
        follow = conversation.answer('这些模块怎么样', OverviewClient(), 'synthetic-model')
        self.assertIn('测试模块A', follow)
        self.assertNotIn('测试模块B', follow)

    def test_attention_empty_or_unknown_results_do_not_list_normal_or_missing_modules(self):
        for unknown in (False, True):
            tools = overview_tools(count=3)
            if unknown:
                for key in ('item_0_0', 'item_1_0', 'item_2_0'):
                    tools._order['report_data']['report'][key] = None
            conversation = Conversation(LocalReportTools(tools._order, tools._catalog), strategy='analysis', allow_personal=True)
            conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
            def mutate(stage, value, payload, count):
                if stage == 'modules':
                    for row in value['modules']:
                        # 即使模型把纯缺失标成关注，也不能变成客户的问题模块。
                        row.update(needs_attention=unknown, text='需要关注缺失。' if unknown else '')
                return value
            answer = conversation.answer('哪些需要关注', OverviewClient(mutate), 'synthetic-model')
            self.assertNotIn('**', answer)
            self.assertNotIn('测试模块', answer)
            self.assertIn('信息不足' if unknown else '暂未发现需要重点关注', answer)
            self.assertNotIn('全部正常', answer)

    def test_attention_flag_requires_boolean_and_false_items_require_empty_text(self):
        for flag, text in (('false', ''), (0, ''), (False, '不应展示的普通小结')):
            def mutate(stage, value, *_):
                if stage == 'modules':
                    value['modules'][0].update(needs_attention=flag, text=text)
                return value
            conversation = self.conversation()
            conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
            answer = conversation.answer('哪些需要关注', OverviewClient(mutate), 'synthetic-model')
            self.assertIn('整体分析暂未完成', answer)
            self.assertNotIn('不应展示', answer)

    def test_semantic_attention_route_filters_without_generating_overall_summary(self):
        def mutate(stage, value, *_):
            if stage == 'route':
                value['scope'] = 'attention'
            return value
        client = OverviewClient(mutate)
        answer = self.conversation().answer('请找出这份报告值得留意的地方', client, 'synthetic-model')
        self.assertIn('需要关注的模块', answer)
        self.assertNotIn('整体总结', answer)
        self.assertEqual(len(client.requests), 2)

    def test_attention_subset_failure_does_not_dump_unfiltered_local_results(self):
        conversation = self.conversation(count=4)
        conversation.answer('分析前三个模块', OverviewClient(), 'synthetic-model')
        answer = conversation.answer('哪些需要关注')
        self.assertIn('未完成', answer)
        self.assertNotIn('**测试模块', answer)
        self.assertNotIn('展示结果', answer)

    def test_attention_numeric_retry_uses_filter_schema_and_can_omit_unsupported_duration(self):
        """关注格式继承已有时长约束；一次修正只省略错误细节，不能变回全模块摘要。"""
        from report_assistant.conversation.overview import MODULE_ATTENTION_PROMPT, MODULE_ATTENTION_NUMERIC_RETRY_PROMPT
        self.assertIn('统计周期', MODULE_ATTENTION_PROMPT)
        self.assertIn('时长指标全名', MODULE_ATTENTION_PROMPT)
        def mutate(stage, value, payload, count):
            if stage == 'modules' and count == 1:
                value['modules'][0]['text'] = '相关记录已持续三年。'
            return value
        conversation = self.conversation()
        conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
        client = OverviewClient(mutate)
        answer = conversation.answer('哪些需要关注', client, 'synthetic-model')
        self.assertEqual(len(client.requests), 2)
        self.assertIn('上一次数字、统计周期或时长未通过来源核对', client.requests[1]['messages'][0]['content'])
        self.assertNotIn('持续三年', answer)
        self.assertIn('需要关注的模块', answer)
        self.assertNotIn('整体总结', answer)

    def test_attention_phone_correction_reuses_one_budget_and_never_publishes_wrong_claim(self):
        """只重发失败模块的原事实，不能直接放行相反结论或把原草稿发给模型。"""
        from test_answer_fact_consistency import AnswerFactConsistencyTests
        for persistent in (False, True):
            def mutate(stage, value, payload, count):
                if stage == 'modules':
                    value['modules'][0]['text'] = ('手机号检测结果为不一致。' if persistent or count == 1
                                                  else '手机号检测结果为一致。')
                elif stage == 'summary':
                    value['text'] = '手机号检测结果为一致。'
                return value
            conversation = Conversation(AnswerFactConsistencyTests.phone_tools(), strategy='analysis', allow_personal=True)
            conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
            client = OverviewClient(mutate)
            answer = conversation.answer('这些模块有哪些有问题的', client, 'synthetic-model')
            self.assertNotIn('手机号检测结果为不一致。', answer)
            self.assertEqual(len(client.requests), 2)
            if persistent:
                self.assertIn('整体分析暂未完成', answer)
            else:
                self.assertIn('手机号检测结果为一致。', answer)
            self.assertNotIn('手机号检测结果为不一致。', json.dumps(client.requests, ensure_ascii=False))

    def test_attention_scope_correction_is_shared_between_modules(self):
        """关注筛选跨模块共用一次纠错，不因隐藏普通模块而跳过失败或回传草稿。"""
        bad = '当前仅有这一模块，暂时没有可供整体归纳的已确认结果。'
        for second_bad in (False, True):
            def mutate(stage, value, payload, count):
                if stage == 'modules' and count == 1:
                    value['modules'][0]['text'] = bad
                    if second_bad:
                        value['modules'][1]['text'] = bad
                return value
            conversation = self.conversation()
            conversation.answer('有哪些模块呢', ScriptClient([]), 'synthetic-model')
            client = OverviewClient(mutate)
            answer = conversation.answer('哪些需要关注', client, 'synthetic-model')
            self.assertNotIn(bad, answer)
            self.assertEqual(len(client.requests), 2)
            self.assertNotIn(bad, json.dumps(client.requests, ensure_ascii=False))
            self.assertEqual('整体分析暂未完成' in answer, second_bad)

    def test_coverage_question_after_full_analysis_only_returns_the_result(self):
        conversation = self.conversation()
        conversation.answer('分析每个模块', OverviewClient(), 'synthetic-model')
        previous_context = conversation.analysis_context
        client = ScriptClient([])
        for question in ('有遗漏的模块吗', '上一轮模块都分析完了吗？'):
            self.assertEqual(conversation.answer(question, client, 'synthetic-model'),
                             '没有遗漏，上一轮已列出全部4个模块。')
            self.assertIs(conversation.analysis_context, previous_context)
            self.assertEqual(conversation.module_context, (20, 21, 22, 23))
        self.assertEqual(client.requests, [])

    def test_coverage_question_only_identifies_modules_outside_the_selected_analysis(self):
        for count, expected in ((4, '上一轮还有1个模块未纳入分析：测试模块D。'),
                                (10, '上一轮还有7个模块未纳入分析。')):
            with self.subTest(count=count):
                conversation = self.conversation(count=count)
                conversation.answer('列一下模块，然后分析前三个', OverviewClient(), 'synthetic-model')
                client = ScriptClient([])
                self.assertEqual(conversation.answer('有遗漏的模块吗', client, 'synthetic-model'), expected)
                self.assertEqual(conversation.module_context, (20, 21, 22))
                self.assertEqual(client.requests, [])

    def test_followup_answers_exactly_the_requested_count_or_names(self):
        conversation, client = self.conversation(count=8), ScriptClient([])
        conversation.answer('分析前三个模块', OverviewClient(), 'synthetic-model')
        previous_context = conversation.analysis_context
        for question, expected in (
            ('这份报告有多少个模块', '这份报告有8个模块。'),
            ('刚才分析了几个模块', '上一轮的分析覆盖了3个模块。'),
            ('上一轮解读了哪些模块', '上一轮的分析覆盖了3个模块：测试模块A、测试模块B、测试模块C。'),
            ('还剩几个模块没分析', '上一轮还有5个模块未纳入分析。'),
            ('还有哪些模块没分析', '上一轮还有5个模块未纳入分析：测试模块D、测试模块E、测试模块F、测试模块G、测试模块H。'),
            ('刚才漏了模块吗', '上一轮还有5个模块未纳入分析。'),
        ):
            with self.subTest(question=question):
                self.assertEqual(conversation.answer(question, client, 'synthetic-model'), expected)
                self.assertIs(conversation.analysis_context, previous_context)
                self.assertEqual(conversation.module_context, (20, 21, 22))
        self.assertEqual(client.requests, [])

    def test_coverage_question_does_not_treat_catalog_or_failed_analysis_as_completion(self):
        conversation, client = self.conversation(), ScriptClient([])
        unknown = '上一轮没有可核对的模块分析，暂无法确认是否有遗漏。'
        self.assertEqual(conversation.answer('有遗漏的模块吗', client, 'synthetic-model'), unknown)
        conversation.answer('目前有哪些模块', client, 'synthetic-model')
        self.assertEqual(conversation.answer('有遗漏的模块吗', client, 'synthetic-model'), unknown)
        conversation.answer('分析每个模块')
        self.assertEqual(conversation.answer('有遗漏的模块吗', client, 'synthetic-model'), unknown)
        self.assertEqual(client.requests, [])

    def test_coverage_question_with_other_requests_keeps_normal_routing(self):
        conversation, client = self.conversation(), OverviewClient()
        conversation.answer('有遗漏的模块吗，顺便说怎么退款', client, 'synthetic-model')
        self.assertTrue(client.requests)
        self.assertIn('怎么退款', client.requests[0]['messages'][-1]['content'])

    def test_unbound_or_stale_reference_clarifies_without_model(self):
        conversation = self.conversation()
        client = ScriptClient([])
        answer = conversation.answer('给我分析下这些模块', client, 'synthetic-model')
        self.assertIn('可确定的模块范围', answer)
        self.assertNotIn('请说明具体指标和周期', answer)
        self.assertEqual(client.requests, [])

        conversation.answer('目前有哪些模块', ScriptClient([]), 'synthetic-model')
        conversation.answer('怎么退款', ScriptClient([]), 'synthetic-model')
        self.assertIsNone(conversation.module_context)
        client = ScriptClient([])
        self.assertIn('可确定的模块范围', conversation.answer('分析这些模块', client, 'synthetic-model'))
        self.assertEqual(client.requests, [])

    def test_numeric_failure_after_full_catalog_keeps_atomic_full_scope(self):
        def mutate(stage, value, payload, count):
            if stage == 'modules':
                value['modules'][3]['text'] = '申请次数为999次。'
            return value

        conversation = self.conversation(count=10)
        conversation.answer('目前有哪些模块', ScriptClient([]), 'synthetic-model')
        client = OverviewClient(mutate)
        answer = conversation.answer('给我分析下这些模块', client, 'synthetic-model')
        self.assertIn('分析暂未完成', answer)
        self.assertIn('整体分析暂未完成', answer)
        self.assertNotIn('本次未展示', answer)
        self.assertNotIn('详细解读请稍后再试', answer)
        self.assertNotIn('999', answer)
        self.assertNotIn('请说明具体指标和周期', answer)
        self.assertNotIn('**测试模块I**', answer)
        self.assertEqual(len(client.requests), 2)
        self.assertIsNone(conversation.analysis_context)
        self.assertEqual(conversation.module_context, tuple(range(20, 30)))

    def test_full_selection_offline_has_no_partial_preview(self):
        """全目录位置选择与目录指代在离线失败时也保持整份范围。"""
        for question in ('分析前十个模块', '给我分析下这些模块，怎么退款'):
            with self.subTest(question=question):
                conversation = self.conversation(count=10)
                conversation.answer('目前有哪些模块', ScriptClient([]), 'synthetic-model')
                answer = conversation.answer(question)
                self.assertIn('整体分析暂未完成', answer)
                self.assertNotIn('本次未展示', answer)
                self.assertNotIn('**测试模块', answer)
                if '退款' in question:
                    self.assertIn('退款', answer)

    def test_explicit_full_failure_uses_full_scope_clarification_without_partial_draft(self):
        def mutate(stage, value, payload, count):
            if stage == 'modules':
                value['modules'][0]['text'] = '报告共有999条记录。'
            return value

        conversation, client = self.conversation(), OverviewClient(mutate)
        answer = conversation.answer('分析下我的报告', client, 'synthetic-model')
        self.assertIn('整体分析暂未完成', answer)
        self.assertIn('AI分析未完成', answer)
        self.assertNotIn('请说明具体指标和周期', answer)
        self.assertNotIn('**测试模块', answer)
        self.assertNotIn('999', answer)
        self.assertEqual(len(client.requests), 2)
        self.assertIsNone(conversation.analysis_context)

    def test_full_failure_keeps_separate_service_answer(self):
        def mutate(stage, value, payload, count):
            if stage == 'modules':
                value['modules'][0]['text'] = '报告共有999条记录。'
            return value

        conversation, client = self.conversation(), OverviewClient(mutate)
        answer = conversation.answer('整体分析这份报告，怎么退款', client, 'synthetic-model')
        self.assertIn('整体分析暂未完成', answer)
        self.assertIn('退款', answer)
        self.assertNotIn('请说明具体指标和周期', answer)
        self.assertNotIn('999', answer)
        self.assertIsNone(conversation.analysis_context)

    def test_history_failure_does_not_commit_module_context(self):
        history = SimpleNamespace(read=lambda _: [], append=lambda *_: (_ for _ in ()).throw(HistoryError('synthetic')))
        conversation = self.conversation(history=history)
        before = deepcopy((conversation.module_context, conversation.local_history, conversation.analysis_context))
        with self.assertRaises(HistoryError):
            conversation.answer('目前有哪些模块', ScriptClient([]), 'synthetic-model')
        self.assertEqual((conversation.module_context, conversation.local_history, conversation.analysis_context), before)
