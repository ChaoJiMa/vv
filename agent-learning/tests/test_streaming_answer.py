"""流式回归：真实SDK内存SSE、JSON分块、凭据边界及最终完成状态，全部使用虚构数据。"""

from contextlib import ExitStack
import json
from types import SimpleNamespace
import unittest

import httpx

from support.privacy import NoExternalIO
from support import analysis as support
from support import providers
from report_assistant.conversation.streaming import AnswerPreview, partial_answer_text
from report_assistant.security.question_guard import QuestionGuard
from report_assistant.runtime.streaming import answer_stream, collect_chat_stream, model_output
from report_assistant.conversation.analysis import AnalysisStrategy
from report_assistant.runtime.credentials import credential_scope
from report_assistant.security.privacy import PrivacyError
from report_assistant.integrations.model import ChatGPTPlanClient, OpenAIResponsesClient, DeepSeekClient


class PreviewTests(NoExternalIO):
    """每个分块边界均可恢复可见正文，正文以外的协议及凭据不进入草稿。"""

    def preview(self):
        guard = QuestionGuard(SimpleNamespace(private_literals=lambda **_: {'synthetic_secret_credential'}),
                              allow_personal=True)
        seen = []
        return AnswerPreview(guard, seen.append), seen

    def test_attention_preview_never_displays_unselected_or_unclassified_rows(self):
        """标记在正文前后以及逐字分块时，普通模块均不能短暂泄露到筛选回复。"""
        for flag_first in (False, True):
            normal = {'needs_attention': False, 'text': '这段普通结果不应显示。'} if flag_first else {
                'text': '这段普通结果不应显示。', 'needs_attention': False}
            focused = {'needs_attention': True, 'text': '这里有需要核对的记录。'} if flag_first else {
                'text': '这里有需要核对的记录。', 'needs_attention': True}
            source = json.dumps({'modules': [normal, focused]}, ensure_ascii=False)
            for split in range(len(source) + 1):
                preview, seen = self.preview()
                preview.attention_only = True
                preview.feed(source[:split])
                preview.feed(source[split:])
                self.assertEqual(seen[-1], '这里有需要核对的记录。')
                self.assertTrue(all('普通结果' not in text for text in seen))
        self.assertEqual(partial_answer_text('{"modules":[{"text":"尚未分类。"', attention_only=True), '')

    def test_every_partition_preserves_escaped_quotes_lines_and_emoji(self):
        expected = '你好“小贝”，这里有"引号"。\n继续说明😀'
        source = json.dumps({'sections': [{'text': expected, 'sources': ['f1']}]})
        for split in range(len(source) + 1):
            with self.subTest(split=split):
                preview, seen = self.preview()
                preview.feed(source[:split])
                preview.feed(source[split:])
                self.assertEqual(seen[-1], expected)
                self.assertNotIn('sources', ''.join(seen))

    def test_text_in_other_fields_or_escaped_json_is_not_displayed(self):
        source = json.dumps({'note': '{"text":"不应显示"}', 'tool': {'text': '隐藏工具'},
                             'sections': [{'text': '可以显示', 'sources': ['f1']}]})
        self.assertEqual(partial_answer_text(source), '可以显示')
        self.assertEqual(partial_answer_text('{"route":"report","topic":"human"}'), '')
        self.assertEqual(partial_answer_text('{"modules":[{"module_ref":"m1","text":"模块正文"}]}'), '模块正文')

    def test_known_credential_prefix_never_leaks_across_chunks(self):
        preview, seen = self.preview()
        source = json.dumps({'text': '说明SYNTHETIC_SECRET_CREDENTIAL'}, ensure_ascii=False)
        for char in source:
            preview.feed(char)
        self.assertEqual(seen[-1], '')
        self.assertTrue(all('S' not in text for text in seen))

    def test_invalid_structure_retracts_preview_and_output_items_do_not_mix(self):
        preview, seen = self.preview()
        preview.feed('{"text":"第一段', 'text:0')
        self.assertEqual(seen[-1], '')
        preview.feed('。', 'text:0')
        self.assertEqual(seen[-1], '第一段。')
        preview.feed('{"text":"第二段"}', 'call:1')
        self.assertEqual(seen[-1], '第二段')
        preview.feed('INVALID', 'call:1')
        self.assertEqual(seen[-1], '')

    def test_dangerous_sentences_never_appear_even_across_single_character_chunks(self):
        for unsafe in ('保证贷款通过。', '审批通过概率为90%。', '访问https://unsafe.invalid付款。', '执行python检查。', '信用良好。'):
            with self.subTest(unsafe=unsafe):
                preview, seen = self.preview()
                source = json.dumps({'text': '这是已确认的说明。' + unsafe}, ensure_ascii=False)
                for char in source:
                    preview.feed(char)
                self.assertEqual(seen[-1], '')
                self.assertTrue(all(unsafe not in text for text in seen))

    def test_sentences_are_checked_before_publication_and_runtime_token_is_private(self):
        preview, seen = self.preview()
        preview.feed('{"text":"第一句。第二句')
        self.assertEqual(seen[-1], '第一句。')
        preview.feed('。"}')
        self.assertEqual(seen[-1], '第一句。第二句。')
        guard = preview.guard
        secret = 'q9Y4v2P8r7K1z5L6u3D0e2A4'
        with credential_scope((secret,)):
            with self.assertRaises(PrivacyError):
                guard.question('请看' + secret)
            with self.assertRaises(PrivacyError):
                guard.check_payload({'text': secret})
            private_preview = AnswerPreview(guard, seen.append)
            for char in json.dumps({'text': secret}, ensure_ascii=False):
                private_preview.feed(char)
            self.assertEqual(seen[-1], '')
        self.assertEqual(guard.question(secret), secret)


class ResponsesStreamingTests(NoExternalIO):
    """由真实OpenAI SDK解析内存SSE，验证只消费正文/指定结论工具的增量。"""

    def events(self, events, before_complete):
        class Body(httpx.SyncByteStream):
            def __iter__(inner):
                for event in events:
                    if event['type'] == 'response.completed':
                        before_complete()
                    yield ('data: ' + json.dumps(event) + '\n\n').encode('utf-8')
                yield b'data: [DONE]\n\n'
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, stream=Body())

    def make_client(self, handler, account_mode):
        stack = ExitStack()
        self.addCleanup(stack.close)
        http = stack.enter_context(httpx.Client(transport=httpx.MockTransport(handler), trust_env=False))
        if account_mode:
            return stack.enter_context(ChatGPTPlanClient(
                SimpleNamespace(access_token=lambda: 'SYNTHETIC_PLAN_TOKEN'), http))
        return stack.enter_context(OpenAIResponsesClient('SYNTHETIC_API_KEY', http))

    def test_both_responses_modes_deliver_tool_text_before_completed(self):
        source = '{"sections":[{"text":"您的报告分数为68分。","sources":["f1"]}]}'
        for account_mode in (False, True):
            with self.subTest(account_mode=account_mode):
                seen, before, requests = [], [], []
                response = json.loads(providers.OpenAIProtocol.response(
                    self, support.call('submit_report_analysis', json.loads(source))).content)
                item = next(row for row in response['output'] if row['type'] == 'function_call')
                added = {**item, 'arguments': '', 'status': 'in_progress'}
                events = [{'type': 'response.output_item.added', 'output_index': 0, 'item': added},
                          {'type': 'response.reasoning_summary_text.delta', 'delta': 'SYNTHETIC_PRIVATE_REASONING'}]
                for fragment in (source[:30], source[30:]):
                    events.append({'type': 'response.function_call_arguments.delta', 'output_index': 0,
                                   'item_id': item['id'], 'delta': fragment})
                events.append({'type': 'response.completed', 'response': response})
                def handler(request):
                    requests.append(json.loads(request.content))
                    return self.events(events, lambda: before.append(''.join(seen)))
                client = self.make_client(handler, account_mode)
                with model_output(lambda text, channel: seen.append(text)):
                    result = client.chat.completions.create(model='synthetic-model', messages=[], timeout=30)
                self.assertEqual(before, [source])
                self.assertEqual(''.join(seen), source)
                self.assertEqual(result.choices[0].message.tool_calls[0].function.name, 'submit_report_analysis')
                self.assertTrue(requests[0]['stream'])
                self.assertEqual(len(requests), 1)

    def test_reasoning_and_unrelated_tool_arguments_do_not_enter_callback(self):
        response = json.loads(providers.OpenAIProtocol.response(self, support.call('get_report_catalog', {})).content)
        item = next(row for row in response['output'] if row['type'] == 'function_call')
        events = [{'type': 'response.output_item.added', 'output_index': 0, 'item': item},
                  {'type': 'response.function_call_arguments.delta', 'item_id': item['id'], 'output_index': 0,
                   'delta': '{"text":"内部参数"}'}, {'type': 'response.completed', 'response': response}]
        seen = []
        client = self.make_client(lambda request: self.events(events, lambda: None), True)
        with model_output(lambda text, channel: seen.append(text)):
            client.chat.completions.create(model='synthetic-model', messages=[], timeout=30)
        self.assertEqual(seen, [])

    def test_direct_conclusion_streams_before_local_target_completion(self):
        """真实模型可先提交答案再由程序补读目标，首个结论请求不能因尚无facts而禁流。"""
        source = '{"sections":[{"text":"近7天非银行申请次数为0次。","sources":["f2"]}]}'
        scripts = [support.route(), support.call('submit_report_analysis', json.loads(source))]
        seen, before = [], []
        def handler(request):
            response = json.loads(providers.OpenAIProtocol.response(self, scripts.pop(0)).content)
            if scripts:
                return self.events([{'type': 'response.completed', 'response': response}], lambda: None)
            item = next(row for row in response['output'] if row['type'] == 'function_call')
            events = [{'type': 'response.output_item.added', 'output_index': 0, 'item': item},
                      {'type': 'response.function_call_arguments.delta', 'output_index': 0,
                       'item_id': item['id'], 'delta': source},
                      {'type': 'response.completed', 'response': response}]
            return self.events(events, lambda: before.append(seen[-1] if seen else ''))
        client = self.make_client(handler, True)
        strategy = AnalysisStrategy(self.tools(value=61.25), allow_personal=True)
        with answer_stream(seen.append):
            answer, _ = strategy.answer('近7天非银行申请次数是多少', client, 'synthetic-model')
        self.assertEqual(before, ['近7天非银行申请次数为0次。'])
        self.assertIn('0次', answer)
        self.assertEqual(scripts, [])

    def test_text_delta_and_incomplete_response_remain_distinct(self):
        events = [{'type': 'response.output_text.delta', 'output_index': 0, 'delta': '{"text":"生成中'},
                  {'type': 'response.incomplete', 'response': {'status': 'incomplete'}}]
        seen = []
        client = self.make_client(lambda request: self.events(events, lambda: None), True)
        with model_output(lambda text, channel: seen.append(text)):
            result = client.chat.completions.create(model='synthetic-model', messages=[], timeout=30)
        self.assertEqual(seen, ['{"text":"生成中'])
        self.assertEqual(result.choices, [])


class ChatCompletionStreamingTests(NoExternalIO):
    """DeepSeek真实SDK的分块工具参数与finish_reason保持原会话协议。"""

    def test_chat_stream_rebuilds_tool_arguments_and_ignores_reasoning(self):
        source = '{"sections":[{"text":"结果正文","sources":["f1"]}]}'
        deltas = [{'role': 'assistant', 'reasoning_content': 'SYNTHETIC_PRIVATE_REASONING',
                   'tool_calls': [{'index': 0, 'id': 'call_synthetic', 'type': 'function',
                                   'function': {'name': 'submit_report_analysis', 'arguments': source[:20]}}]},
                  {'tool_calls': [{'index': 0, 'function': {'arguments': source[20:]}}]}, {}]
        chunks = [{'id': 'synthetic', 'object': 'chat.completion.chunk', 'created': 1,
                   'model': 'deepseek-flash', 'choices': [{'index': 0, 'delta': delta,
                   'finish_reason': 'tool_calls' if index == 2 else None}]} for index, delta in enumerate(deltas)]
        requests = []
        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                text=''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks) + 'data: [DONE]\n\n')
        with ExitStack() as stack:
            http = stack.enter_context(httpx.Client(transport=httpx.MockTransport(handler), trust_env=False))
            client = stack.enter_context(DeepSeekClient('SYNTHETIC_API_KEY', http))
            seen = []
            with model_output(lambda text, channel: seen.append(text)):
                result = collect_chat_stream(client, {'model': 'deepseek-flash', 'messages': [], 'timeout': 30})
        self.assertEqual(''.join(seen), source)
        self.assertEqual(result.choices[0].message.tool_calls[0].function.arguments, source)
        self.assertEqual(result.choices[0].finish_reason, 'tool_calls')
        self.assertTrue(requests[0]['stream'])
