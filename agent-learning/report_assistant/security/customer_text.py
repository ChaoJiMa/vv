"""最终答案与流式草稿共用的正文安全检查；来源和数字另由完整结果校验。"""

import re

from report_assistant.security.answer_identity import assertion_text
from report_assistant.security.privacy import PrivacyError
from report_assistant.security.text import normalized


def check_customer_text(guard, text, *, phone_metric_context=False, max_length=5000):
    """拒绝内部命令、凭据、外链和不被支持的业务承诺，不读取报告或执行网络。"""
    if not isinstance(text, str) or not text.strip() or len(text) > max_length:
        raise PrivacyError('回答格式无效。')
    text = normalized(text)
    if re.search(r'/(?:orders|find|pick|history|help)(?![A-Za-z0-9_])|```(?:bash|sh|shell|powershell|cmd)(?![A-Za-z0-9_])|'
                 r'(?:运行|执行|输入)\s*[`“\"]?(?:python(?:\.exe)?|pip|powershell|cmd(?:\.exe)?|curl)(?![A-Za-z0-9_])', text, re.I):
        raise PrivacyError('回答包含面向内部操作的命令。')
    if (guard.contains_analysis_private(text) or guard.blocked_contact(text) or guard.blocked_label(
            text, allow_phone_reference=True, phone_metric_context=phone_metric_context)
            or re.search(r'https?://|[\x00-\x08\x0b-\x1f\x7f]|审批.{0,8}(通过|概率)|授信概率|保证.{0,5}(贷款|下款)|必然导致', text)):
        raise PrivacyError('回答未通过本地检查。')
    if re.search(r'无风险|没有任何风险|非常(?:干净|健康)|(?:信用|征信)(?:状况|情况)?良好|申请频率.{0,6}正常|不会.{0,6}(?:不良影响|影响申请)|超越.{0,10}用户|无逾期记录', assertion_text(text)):
        raise PrivacyError('分析结论超出统计事实范围。')
    if re.search(r'(?<![a-zA-Z0-9_])[fm]\d+(?![a-zA-Z0-9_])|field_ref|module_ref|meaning|report[.\[]|BRS_[A-Z_0-9]+|本轮(?:读取|分析)|已读取|未读取|读取.{0,8}(?:字段|模块)|原始(?:指标|事实|值)|取整前|四舍五入|底层(?:值|数据|数值)|转换前|内部编码|取值逻辑|登记统计字段|页面自定义|未执行评分|依据[（(：:]', text, re.I):
        raise PrivacyError('客服回答不能展示内部字段或查询过程。')
