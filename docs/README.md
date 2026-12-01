# 项目开发文档

开发规范位于根目录 [AGENTS.md](../AGENTS.md) 和
[project-dev skill](../.agents/skills/project-dev/SKILL.md)。本次及后续开发统一记录需求、
改动、接口影响和实际验证结果；同一需求继续更新原记录。

## 项目公共规范

| 文档 | 内容 |
|---|---|
| [Git 提交与合并规范](conventions/git-workflow.md) | 提交格式、暂存快照、PR/MR 完整差异、合并门禁及任务分支收尾 |
| [统一提交规范开发记录](development/project/2026-10-30-git-workflow.md) | 规范来源、接入入口、验证结果及执行边界 |
| [两个 Python 入口直接运行](development/project/2026-11-18-direct-python-launch.md) | 根目录启动练习与报告助手，验证跨目录导入和虚拟环境回退 |

## 报告助手

| 文档 | 内容 |
|---|---|
| [运行说明](../agent-learning/README.md) | 启动、配置、本地问答和现有功能限制 |
| [现有能力整理](development/agent-learning/2026-10-30-local-assistant-baseline.md) | 本地字段查询、模型消息限制与加密历史的实现快照 |
| [Java 登录开发记录](development/agent-learning/2026-10-30-java-login.md) | 登录封装、测试服务实连结果、报告重选提示排查和离线验证 |
| [多版本报告接入记录](development/agent-learning/2026-10-30-multiple-report-themes.md) | 12 种报告主题的目录匹配、字段与规则隔离、路径支持及验证边界 |
| [自然问法与本地追问记录](development/agent-learning/2026-10-30-natural-questions.md) | 口语和字段别名识别、总次数口径、时间追问、候选选择与83项回归 |
| [AI分析策略与隐私出口](development/agent-learning/2026-10-30-ai-analysis-strategy.md) | AI理解及工具选择、统计事实投影、整体分析超时、短编号及固定协议文本重合误拦截、预算收尾与本地兜底、离线及实连验证 |
| [报告模型数据范围](development/agent-learning/2026-10-31-report-data-scope.md) | 仅过滤姓名、证件、手机号、地址，开放其他报告文字与脱敏明细、字段说明及离线验证 |
| [整份报告按模块总结](development/agent-learning/2026-10-31-module-overview.md) | 从报告首模块顺序归纳、独立整体总结、完整字段投影、取消字段清单及验证范围 |
| [小贝客服与解读话术](development/agent-learning/2026-10-30-xiaobei-service-conversation.md) | 客服主题、隐藏内部字段与依据、分数及当前模板区间解释、离线与Sol验证 |
| [客服持续模拟评测](development/agent-learning/2026-10-31-customer-evaluation.md) | 共享规则、逐题记录、校验误判及页面显示修正、简明客服与明细归纳、同版本连续验证 |
| [万次不同问题模拟](development/agent-learning/2026-11-02-ten-thousand-evaluation.md) | 原版10000会话、个人资料授权及精准问答；跨轮模块范围承接和按意图限制失败回退后578项离线通过，实连成绩与未验收范围分开记载 |
| [报告正文 503 诊断与提示修复](development/agent-learning/2026-11-13-report-body-unavailable.md) | 测试网关正文读取返回503的脱敏核查、按HTTP状态分类提示与仍待服务恢复的范围 |
| [问答与模块取值的私有诊断](development/agent-learning/2026-11-16-private-failure-diagnostics.md) | 模型失败、校验证据、模块数据缺口的加密记录及维护方式 |
| [每个模块分析失败修复](development/agent-learning/2026-11-17-each-module-analysis-failure.md) | 全模块问法、年份区间来源校验、整体总结引用与模块遗漏追问 |
| [报告模块结果与客户小结](development/agent-learning/2026-11-19-overview-result-coverage.md) | 申请次数、限高日期、社交风险、手机检测和履行状态 |
| [回答事实一致性修复](development/agent-learning/2026-11-30-answer-fact-consistency.md) | 手机核验相反结论、口语申请次数与周期来源的对应检查及回归 |
| [字段目录及2.0说明更新](development/agent-learning/2026-11-30-report-fields-refresh.md) | 23666条字段、2.0参照、新版展示和别名释义接入、696项离线验证及剩余规则 |
| [独立客服页面开发](development/agent-learning/2026-11-30-customer-web-page.md) | 报告对话、实时回复、安全修复与复查、Python升级及验收 |
| [独立客服网页接口](interfaces/agent-learning/customer-web.md) | 单次票据、持续验权、限流、SSE及加密历史边界 |
| [模块问题与关注项追问](development/agent-learning/2026-12-01-module-attention-followup.md) | 问题模块等同关注项、仅展示关注模块、流式筛选、范围绑定及验证 |
| [客服本地多用户压测](development/agent-learning/2026-12-01-customer-web-load-test.md) | 独立端口、虚构模型、分档并发、隔离及限流边界、资源与延迟 |
| [DeepSeek与GPT-6.1 Sol接入](development/agent-learning/2026-10-31-deepseek-provider.md) | 厂商切换、独立密钥、自定义网关、Responses与JSON兼容、Sol在线验证 |
| [注释和规范建设记录](development/agent-learning/2026-10-30-comments-and-skill.md) | 中文注释、项目级 skill 及验证证据 |
| [Java 接口对接说明](interfaces/agent-learning/java-business-api.md) | 验证码、登录、报告列表及正文接口契约 |
| [Python模型接入说明](interfaces/agent-learning/model-providers.md) | 智谱、DeepSeek与Sol的配置、HTTP协议、工具调用及失败回退 |

## Python / Agent 练习项目

- [项目运行与学习说明](../agent-practice/README.md)
- [完整课程（D1–D56）](../agent-practice/docs/course.md)
- [每次学习与动态调整流程](../agent-practice/docs/study-workflow.md)
- [求职导向学习路线](../agent-practice/docs/roadmap.md)
- [当前学习计划](../agent-practice/docs/current-plan.md)
- [当前练习：批量执行任务指令](../agent-practice/exercises/day07/task_commands.py)
- [多任务看板练习](../agent-practice/exercises/day04/task_board.py)
- [反馈、验收与调整规则](../agent-practice/docs/feedback.md)
- [动态学习路线开发记录](development/agent-practice/2026-11-10-adaptive-learning.md)
- [完整课程开发记录](development/agent-practice/2026-11-13-complete-course.md)

## 历史资料

已有邻里互助设计与计划仍保存在 `superpowers/specs/` 和 `superpowers/plans/`，保留原路径。
报告助手的已有开发记录仅覆盖已核实内容，没有追溯补写其他项目的历史实现或验证结论。

## 邻里互助

- [会话隔离与图片生命周期](development/neighbor-help/2026-11-03-session-images.md)
- [图片绑定及读取协议](interfaces/neighbor-help/images.md)
- [前端体验优化记录](development/neighbor-help/2026-11-03-frontend-ux.md)
- [前端导航与浏览恢复约定](interfaces/neighbor-help/frontend-navigation.md)
- [注册、邀请码与住址展示约定](interfaces/neighbor-help/registration.md)
- [简洁线性图标调整](development/neighbor-help/2026-11-03-linear-icons.md)
- [原布局下的糖果胶质视觉调整](development/neighbor-help/2026-11-03-gummy-theme.md)
