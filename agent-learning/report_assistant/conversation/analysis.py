"""AI 理解与分析策略：路由隔离、受控工具循环、引用校验及最小上下文。"""

import re

from zai.core._errors import APIConnectionError, APIStatusError, APITimeoutError
from openai import APIConnectionError as OpenAIConnectionError
from openai import APIStatusError as OpenAIStatusError
from openai import APITimeoutError as OpenAITimeoutError

from report_assistant.security.privacy import PrivacyError
from report_assistant.security.answer_validation import check_answer_numbers
from report_assistant.security.answer_claims import check_phone_results, check_application_counts
from report_assistant.reports.projection import FactProjection
from report_assistant.security.question_guard import QuestionGuard
from report_assistant.security.text import normalized
from report_assistant.conversation.service import SERVICE_REPLIES, service_replies, append_service_answer
from report_assistant.conversation.targets import QuestionTargets
from report_assistant.conversation.focused import FocusedReportRun
from report_assistant.conversation.streaming import AnswerPreview
from report_assistant.integrations.model import OpenAIResponsesClient
from report_assistant.runtime.streaming import answer_sink, model_output, collect_chat_stream
from report_assistant.conversation.analysis_protocol import (
    ROUTE_PROMPT, REPORT_PROMPT, OUT_OF_SCOPE_REPLY, THINKING_ONLY_MODELS,
    AnalysisFailure, function, TOOLS, MODULE_COVERAGE, FINAL_PROMPT,
    BUDGET_INSTRUCTION, MIXED_INSTRUCTION, TARGET_INSTRUCTION,
    TARGET_FACTS_INSTRUCTION, MODULE_ATTENTION_INSTRUCTION, PROTOCOL_STRINGS, encode, strict_json, AnalysisContext,
)
from report_assistant.conversation.wording import (
    SOCIAL_RISK_HUMAN_REVIEW, SOCIAL_RISK_TAG_PATH, SOCIAL_RISK_LEVEL_PATH, clear_unasked_reason,
    correct_social_risk_summary, natural_missing_text, remove_social_risk_qualification,
)
from report_assistant.conversation.questions import is_report_overview, normalize
from report_assistant.conversation.data_policy import personal_protocol
from report_assistant.conversation.local_intents import explicitly_requests_overview, split_catalog_request, catalog_answer
from report_assistant.conversation.module_selection import select_modules
from report_assistant.conversation.overview import MAX_MODULES, OVERVIEW_PROTOCOL, OverviewBudgetError, OverviewValidationError, ReportOverview




class AnalysisStrategy:
    """每轮独立执行，返回答案与待提交上下文；持久化由Conversation负责。"""

    def __init__(self, tools, *, allow_personal=False, on_summary_reference_failure=None, on_module_availability=None):
        """注入可选的本地汇总失败与模块取值诊断回调。"""
        self.tools = tools
        self.guard = QuestionGuard(tools, allow_personal=allow_personal)
        self.projection = FactProjection(tools, self.guard)
        self.on_summary_reference_failure = on_summary_reference_failure
        self.on_module_availability = on_module_availability

    def _request(self, client, model, messages, tools=None, json_mode=False, overview=False, preview=False, attention_preview=False):
        """唯一的新策略网络出口，检查实际消息且只重建被允许的SDK参数。"""
        thinking_only = model in THINKING_ONLY_MODELS
        options = {"model": model, "messages": messages, "stream": False,
                   "thinking": {"type": "enabled" if thinking_only else "disabled"},
                   "max_tokens": 8192 if thinking_only or overview else 1800,
                   # 思考和正文共用响应时间；整体分析不能沿用短查询的30秒预算。
                   "timeout": 90.0 if thinking_only or overview else 30.0}
        if tools is not None:
            options.update(tools=tools, tool_choice="auto")
        if json_mode:
            options["response_format"] = {"type": "json_object"}
        protocol = PROTOCOL_STRINGS | (OVERVIEW_PROTOCOL if overview else set())
        if self.guard.allow_personal:
            # 旧调用的提示词不变；当前入口使用与授权范围一致的固定协议，防止模型继续隐私拒答。
            options = personal_protocol(options, protocol)
            protocol |= {personal_protocol(text, protocol) for text in protocol}
        try:
            self.guard.check_payload(options, trusted_strings=protocol | self.projection.protocol_strings() | {model})
        except PrivacyError:
            raise AnalysisFailure("payload") from None
        try:
            sink = answer_sink() if preview else None
            draft = AnswerPreview(self.guard, sink, attention_only=attention_preview) if sink is not None else None
            with model_output(draft.feed if draft else None):
                if draft is not None and not isinstance(client, OpenAIResponsesClient):
                    response = collect_chat_stream(client, options)
                else:
                    response = client.chat.completions.create(**options)
        except (APITimeoutError, OpenAITimeoutError):
            raise AnalysisFailure("timeout") from None
        except (APIConnectionError, OpenAIConnectionError):
            raise AnalysisFailure("connection") from None
        except (APIStatusError, OpenAIStatusError) as error:
            # 状态码是可用于区分权限、限流和服务故障的固定数字；不保留响应正文。
            status = getattr(error, "status_code", None)
            status = status if type(status) is int and 100 <= status <= 599 else None
            raise AnalysisFailure("service", status_code=status) from None
        if not response.choices or getattr(response.choices[0], "finish_reason", None) in {"length", "content_filter"}:
            raise AnalysisFailure("incomplete")
        return response.choices[0].message

    def answer(self, question, client, model, previous=None, *, previous_module_ids=None):
        """具体问答最多7次；模块指代只接收调用方上一轮绑定的当前目录ID。"""
        safe_question = self.guard.question(question)
        catalog = split_catalog_request(safe_question)
        if catalog.listing:
            directory = catalog_answer(self.tools, self.guard, count_only=catalog.count_only)
            if not catalog.question:
                return directory, None
            # 独立Python调用也按会话入口先消费完整目录分句，剩余诉求仍执行原权限与来源校验。
            answer, context = self.answer(catalog.question, client, model, previous,
                                          previous_module_ids=previous_module_ids)
            return directory + '\n\n' + answer, context
        selection = select_modules(safe_question, self.tools, previous_module_ids=previous_module_ids)
        if selection.matched:
            if selection.error:
                return selection.error, None
            topics = []
            if selection.remainder:
                extra = QuestionTargets(selection.remainder, self.tools, self.projection, previous)
                if not extra.service_only:
                    return '请先明确本次要解读的模块范围，其他指标问题可以另外提问，避免遗漏。', None
                topics = extra.service_topics
            # 目录指代恰好覆盖全部当前模块时沿用全报告协议；局部scope的限制只用于真正的子集。
            current_ids = tuple(module['module_id'] for module in self.tools.current_modules())
            selected_ids = None if selection.module_ids == current_ids else selection.module_ids
            answer, context = self._overview(safe_question, client, model, mixed=bool(topics),
                                             module_ids=selected_ids, attention=selection.attention)
            return (append_service_answer(answer, topics, allow_personal=self.guard.allow_personal)
                    if topics else answer), context
        targets = QuestionTargets(safe_question, self.tools, self.projection, previous)
        # 完整整份报告短句直接进入覆盖全部模块的流程，避免语义路由偶然漏判或复用旧字段。
        if is_report_overview(safe_question):
            return self._overview(safe_question, client, model)
        # 分类只接收上下文是否存在；旧问题和引用仍须在指代路由批准后才按需补入。
        route_input = encode({"question": safe_question, "has_previous_report": previous is not None})
        try:
            routed = self._request(client, model, [{"role": "system", "content": ROUTE_PROMPT}, {"role": "user", "content": route_input}], json_mode=True)
        except AnalysisFailure as error:
            error.route = "routing"
            raise
        try:
            if routed.tool_calls:
                raise PrivacyError("路由不允许工具。")
            route = strict_json(routed.content)
            if type(route.get("route")) is not str or route["route"] not in {"report", "service", "general"} or type(route.get("use_previous")) is not bool:
                raise PrivacyError("路由格式无效。")
            if route["route"] == "service":
                if set(route) not in ({"route", "use_previous", "topic"}, {"route", "use_previous", "topics"}) or route["use_previous"]:
                    raise PrivacyError("客服路由格式无效。")
                topics = route.get('topics') if 'topics' in route else [route['topic']]
                self._service_topics(topics)
            elif route["route"] == "report":
                if set(route) - {'service_topics'} not in ({"route", "use_previous"}, {"route", "use_previous", "scope"}):
                    raise PrivacyError("路由格式无效。")
                if 'service_topics' in route:
                    self._service_topics(route['service_topics'])
                if "scope" in route and (type(route["scope"]) is not str or route["scope"] not in {"overview", "focused", "attention"}):
                    raise PrivacyError("路由范围无效。")
            elif set(route) != {"route", "use_previous"}:
                raise PrivacyError("路由格式无效。")
        except PrivacyError:
            raise AnalysisFailure("route", route="routing") from None
        if self.guard.allow_personal and route['route'] == 'service' and 'identity' in topics:
            # 原identity主题只解释隐私边界；新授权下真实字段查询必须进入报告事实流程。
            route = {'route': 'report', 'use_previous': False, 'scope': 'focused',
                     'service_topics': [topic for topic in topics if topic != 'identity']}
        # 本地只校正有确定依据的遗漏；未识别片段仍由原语义流程处理。
        # 纯客服必须覆盖全部实质分句，不能仅凭“没有识别到报告字段”就截断混合问题。
        if targets.service_only:
            return self._service_answers(targets.service_topics), None
        elif targets.has_report_targets and route["route"] != "report":
            inherited = topics if route["route"] == "service" and targets.ambiguous else []
            route = {"route": "report", "scope": "focused", "use_previous": bool(
                previous is not None and re.search(r"^(?:那|这项|这个|它|同一|改成|再看)|刚才|同周期", safe_question))}
            route["service_topics"] = list(dict.fromkeys([*targets.service_topics, *inherited]))
        if route["route"] == "service":
            # 模型只选封闭主题；联系方式、政策边界均由本地知识提供，不再请求自由生成。
            topics = list(dict.fromkeys([*targets.service_topics, *topics]))
            return self._service_answers(topics), None
        if route["route"] == "general":
            # 路由完成即终止模型流程：不读取报告、不生成聊天内容，也不携带旧上下文。
            # 固定热线属于可信产品文案，不走用于模型自由文本的长号码拦截。
            return OUT_OF_SCOPE_REPLY, None
        service_topics = list(dict.fromkeys([*targets.service_topics, *route.get('service_topics', [])]))
        if self.guard.allow_personal:
            service_topics = [topic for topic in service_topics if topic != 'identity']
        if (route.get('scope') in {'overview', 'attention'} and targets.is_closed_result_query()
                and not explicitly_requests_overview(safe_question)):
            # 仅在全部实质分句都是闭合指标查值时收紧，不能凭命中一个字段截断整体诉求。
            route['scope'] = 'focused'
        if route.get("scope") in {'overview', 'attention'}:
            answer, context = self._overview(safe_question, client, model, mixed=bool(service_topics),
                                             attention=route.get('scope') == 'attention')
        else:
            answer, context = self._report(safe_question, client, model, previous if route["use_previous"] else None,
                                           mixed=bool(service_topics), targets=targets)
        if service_topics:
            answer = append_service_answer(answer, service_topics, allow_personal=self.guard.allow_personal)
        return answer, context

    def _service_answers(self, topics):
        """组合本地已确认的完整诉求；模型数组仍在进入此处前按最多3项校验。

        本地交叉核对可能补出第4项，不能清空或截断。只组合封闭知识全集，
        不开放模型自由正文、任意主题或办理权限，联系方式仍由同一组合器去重。
        """
        if (not isinstance(topics, list) or not 1 <= len(topics) <= len(SERVICE_REPLIES)
                or not all(type(topic) is str and topic in SERVICE_REPLIES for topic in topics)
                or len(set(topics)) != len(topics)):
            raise AnalysisFailure('route', route='routing')
        return service_replies(topics, local_complete=True, allow_personal=self.guard.allow_personal)

    @staticmethod
    def _service_topics(topics):
        """仅接受封闭、非空、不重复主题数组；模型不能带入自由答复或联系方式。"""
        if (not isinstance(topics, list) or not 1 <= len(topics) <= 3
                or not all(type(topic) is str and topic in SERVICE_REPLIES for topic in topics)
                or len(set(topics)) != len(topics)):
            raise PrivacyError('客服路由主题列表无效。')

    def _overview(self, question, client, model, mixed=False, *, module_ids=None, attention=False):
        """生成所选范围的小结并记录已展示的模块，供会话本地核对。"""
        current_ids = tuple(module['module_id'] for module in self.tools.current_modules())
        if module_ids is None and len(current_ids) > MAX_MODULES:
            raise AnalysisFailure("budget", route="full_report")
        overview = ReportOverview(self.tools, self.projection, self._check_text, strict_json,
                                  check_sourced_text=self._check_sourced_text, module_ids=module_ids,
                                  collect_availability=self.on_module_availability is not None, attention=attention)

        def request(messages):
            """复合问题每批与整体总结均限定只答报告，业务说明统一由本地追加。"""
            if attention:
                # 问题筛查沿用全范围来源校验；只传固定意图，不能让模型另选报告或创造阈值。
                messages = [messages[0], {'role': 'system', 'content': MODULE_ATTENTION_INSTRUCTION}, *messages[1:]]
            if mixed:
                messages = [messages[0], {'role': 'system', 'content': MIXED_INSTRUCTION}, *messages[1:]]
            return self._request(client, model, messages, json_mode=True, overview=True, preview=True,
                                 attention_preview=attention)

        try:
            answer, refs = overview.run(question, request)
        except AnalysisFailure as error:
            # 模型请求可能在整体总结的任一批失败，记录实际进入的执行分支。
            error.route = "selected_modules" if module_ids is not None else "full_report"
            raise
        except OverviewBudgetError:
            raise AnalysisFailure("budget", route="selected_modules" if module_ids is not None else "full_report") from None
        except OverviewValidationError as error:
            raise AnalysisFailure("answer", error,
                                  route="selected_modules" if module_ids is not None else "full_report") from None
        except PrivacyError:
            raise AnalysisFailure("answer", route="selected_modules" if module_ids is not None else "full_report") from None
        route = 'selected_modules' if module_ids is not None else 'full_report'
        if overview.summary_reference_failure is not None and self.on_summary_reference_failure is not None:
            self.on_summary_reference_failure('answer', route, overview.summary_reference_failure)
        if overview.availability:
            self.on_module_availability(route, {'theme': self.tools.theme, 'modules': overview.availability})
        # 保留已检查范围以核对遗漏；关注模式另存实际展示项，不能把隐藏正常项当作未检查。
        reviewed_ids = current_ids if module_ids is None else tuple(module_ids)
        return answer, AnalysisContext(question, refs, overview_module_ids=reviewed_ids,
                                       attention_module_ids=overview.attention_module_ids if attention else None)

    def _report(self, question, client, model, previous, mixed=False, targets=None):
        """将本轮状态交给独立执行器，保留本策略的请求出口与最终校验。"""
        try:
            return FocusedReportRun(self, question, client, model, previous, mixed, targets).run()
        except AnalysisFailure as error:
            error.route = "focused"
            raise

    def _validate_call(self, name, args, exposed):
        if name == "submit_report_analysis" and set(args) == {"sections"}:
            # 段落、来源与数字交由同一个_render验证，工具提交不能绕过正文校验。
            return
        if name == "list_report_modules" and not args:
            return
        if name == "list_report_fields" and set(args) == {"module_ref", "offset"}:
            self.projection.catalog(**args)
            return
        if name == "read_report_facts" and set(args) == {"field_refs"}:
            refs = args["field_refs"]
            if isinstance(refs, list) and 1 <= len(refs) <= 12 and all(type(r) is str and r in exposed for r in refs) and len(set(refs)) == len(refs):
                return
        raise PrivacyError("工具或参数超出范围。")

    @staticmethod
    def _has_phone_source(facts):
        """只看本段已读事实的指标元数据；不从问题、报告值或其他段落授权手机泛称。"""
        return any(isinstance(fact.get('name'), str)
                   and re.fullmatch(r'(?:手机)?在网(?:时长|时间)|(?:通信)?运营商', fact['name'])
                   for fact in facts)

    def _check_sourced_text(self, text, source_facts):
        """最终呈现按本段实际引用授予无值泛称许可；无手机来源时关闭旧短语豁免通道。"""
        phone_context = self._has_phone_source(source_facts)
        if not self.guard.allow_personal and isinstance(text, str) and not phone_context and re.search(r'手机(?:号码|号)', normalized(text)):
            raise PrivacyError('手机业务泛称没有本段来源。')
        self._check_text(text, phone_metric_context=phone_context)
        check_phone_results(text, source_facts)

    def _check_text(self, text, *, phone_metric_context=False):
        """最终正文与流式草稿复用同一危险项规则，来源许可由调用方传入。"""
        from report_assistant.security.customer_text import check_customer_text
        check_customer_text(self.guard, text, phone_metric_context=phone_metric_context)

    @staticmethod
    def _can_rebuild_phone_results(targets, facts):
        """手机结果保底还须全问为封闭查值且全部目标已读，未知解释或推断不获资格。"""
        if targets.ambiguous or not targets.report_refs or targets.missing_refs(facts):
            return False
        target_facts = [facts[ref] for ref in targets.report_refs]
        if not (AnalysisStrategy._has_phone_source(target_facts)
                or any(fact.get('name', '').startswith('手机号检测结果') for fact in target_facts)):
            return False
        return targets.is_closed_result_query()

    def _phone_draft_boundary(self, text):
        """保底资格已核验手机目标；原文仍须拒绝实际值、赋值句及所有其他危险项。

        此处只决定是否可丢弃草稿，不授予原文展示许可；最终事实段另按其实际
        来源检查。保留原标签上下文，避免先删标签导致号码赋值绕过整体拒绝。
        """
        self._check_text(text, phone_metric_context=True)

    def _validated_sections(self, content, facts, text_checker=None):
        """整批核对结构、各段危险项及全部已读来源，不以首段失败掩盖后续非法内容。"""
        value = strict_json(content)
        sections = value.get("sections")
        if set(value) != {"sections"} or not isinstance(sections, list) or not 1 <= len(sections) <= 6:
            raise PrivacyError("分析结构无效。")
        for section in sections:
            if not isinstance(section, dict) or set(section) != {"text", "sources"}:
                raise PrivacyError("分析段落无效。")
            text, sources = section["text"], section["sources"]
            if not isinstance(sources, list) or not sources or not all(type(r) is str and r in facts for r in sources):
                raise PrivacyError("分析引用无效。")
            if text_checker is None:
                self._check_sourced_text(text, [facts[ref] for ref in sources])
            else:
                text_checker(text)
        return sections

    def _render(self, content, facts, *, question=''):
        """内部校验来源及数字，只展示客服正文；单个评分段落使用核实后的完整说明。"""
        sections = self._validated_sections(content, facts)
        parts = []
        for section in sections:
            text, sources = section['text'], section['sources']
            text = natural_missing_text(text, [facts[r] for r in set(sources)])
            self._check_sourced_text(text, [facts[r] for r in sources])
            check_answer_numbers(text, [facts[r] for r in sources])
            check_application_counts(text, [facts[r] for r in sources],
                                     {ref: module['name'] for ref, module in self.projection.modules.items()})
            if len(set(sources)) == 1 and facts[sources[0]].get("presentation"):
                if not re.search(r'分数|评分|分析指数|风险指数|报告指数|分值|得分|\d+\s*分', text):
                    # 引用了评分不代表用户正在问评分；不能把“不知道来源”等无关
                    # 草稿替换成一条正确但答非所问的分数，借本地短答掩盖来源错误。
                    raise PrivacyError('评分来源与回答主题不匹配。')
                # 单评分由本地短答保证显示分数和实际等级，不补充内部计算过程。
                text = facts[sources[0]]["presentation"]["answer"]
                self._check_text(text)
            # 原草稿先通过安全、引用和数字校验，避免删句掩盖无效内容。
            cited = [facts[ref] for ref in sources]
            # 多段可能另有原因说明，单个检测段不能据局部缺口替整轮建议人工核实。
            cleaned = clear_unasked_reason(text, question, cited, suggest_human=len(sections) == 1).strip()
            paths = {ref: self.projection.fields[ref]['local']['path'] for ref in sources
                     if ref in self.projection.fields}
            social_paths = {SOCIAL_RISK_TAG_PATH, SOCIAL_RISK_LEVEL_PATH}
            if social_paths.intersection(paths.values()):
                if (set(paths.values()) == social_paths
                        and re.fullmatch(r'(?:报告(?:的)?)?社交风险(?:有哪些标签|都有哪些标签|标签有哪些|标签及状态是什么)',
                                         normalize(question))):
                    cleaned, _ = correct_social_risk_summary(
                        cleaned, {ref: facts[ref] for ref in paths}, paths, self.guard.label)
                else:
                    cleaned = remove_social_risk_qualification(cleaned) or SOCIAL_RISK_HUMAN_REVIEW
            if cleaned and cleaned not in parts:
                if cleaned != text.strip():
                    self._check_sourced_text(cleaned, cited)
                    check_answer_numbers(cleaned, cited)
                parts.append(cleaned)
        if not parts:
            raise PrivacyError('回答没有可展示的结论。')
        return ("【演示数据】\n" if self.tools.is_demo else "") + "\n\n".join(parts)
