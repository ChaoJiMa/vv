"""核对可明确绑定的核验结论及申请次数；不以同段词语或数字集合代替事实对应。"""

import re

from report_assistant.reports.tools import time_windows
from report_assistant.security.privacy import PrivacyError
from report_assistant.security.text import normalized


_WINDOW = r'(?:最近|过去|近)\s*(?:\d{1,4}|十二|十五|一个|[一二两三六七])\s*(?:个月|天|周|月|年)'
# 两种谓语共用同一绑定：既识别“申请次数为”，也识别“申请了/共申请”。
APPLICATION_COUNT_CLAIM = re.compile(
    r'(?<![^。；;！？!?，,\n])\s*(?P<provider_before>非银行|银行)?\s*'
    r'(?P<window>' + _WINDOW + r')(?:内|的)?\s*'
    r'(?P<provider>非银行|银行)?(?:共|累计|一共|总共)?申请(?:总)?'
    r'(?:次数(?:为|是|：|:)|(?:了|过)?(?:共|累计|一共|总共)?)\s*'
    r'(?P<count>\d{1,10})\s*次(?=\s*(?:[。；;！？!?，,、]|$))')
_PHONE_SUBJECT = re.compile(r'手机号检测(?:结果)?|运营商核验(?:结果)?')
_PHONE_NEGATION = r'不是|并非|不为|未发现|未见|没有(?:发现|出现)?|并无|不存在|未出现'
_PHONE_VALUE = re.compile(r'(?P<negative>(?:(?:' + _PHONE_NEGATION + r')\s*)+)?'
                          r'\s*(?:(?:明显|任何)的?)?\s*[“"「『‘]?(?P<value>不一致|一致)')


def check_phone_results(text, facts):
    """仅以已引用的手机检测结果核对一致/不一致；元数据目录不授予结果值。

    混合来源段落只检查明确手机主语的分句；纯手机结果段落也检查省略主语的结论。
    否定词属于断言的一部分；“未见不一致”不能误判成相反结论，连续完整否定按奇偶处理。
    """
    phone = [fact for fact in facts if fact.get('name', '').startswith('手机号检测结果')
             and 'status' in fact]
    if not phone:
        # 整体总结的名称元数据没有status，留给其最终实际来源组检查；其他来源不能背书手机结论。
        if any('status' in fact for fact in facts) and any(
                _PHONE_SUBJECT.search(clause) and _PHONE_VALUE.search(clause)
                for clause in re.split(r'[，,。；;！？!?\n]', normalized(text))):
            raise PrivacyError('手机号检测结论与引用结果不一致。')
        return
    values = {fact.get('value') for fact in phone if fact.get('status') == 'provided'
              and fact.get('value') in ('一致', '不一致')}
    for clause in re.split(r'[，,。；;！？!?\n]', normalized(text)):
        if len(phone) != len(facts) and not _PHONE_SUBJECT.search(clause):
            continue
        for match in _PHONE_VALUE.finditer(clause):
            value = match['value']
            if match['negative'] and len(re.findall(_PHONE_NEGATION, match['negative'])) % 2:
                value = '一致' if value == '不一致' else '不一致'
            if values != {value}:
                raise PrivacyError('手机号检测结论与引用结果不一致。')


def check_application_counts(text, facts, module_names):
    """逐个核对明确的周期次数断言；模块名称仅作本地机构类型绑定，不扩充来源。

    输入必须是当前段实际引用的已投影事实。一个来源有歧义、缺值或只有档位时，
    不能用其他周期、机构数、另一类机构或未引用的总次数背书。
    """
    totals = []
    for fact in facts:
        name = re.sub(r'[（(]柱状图[，,]按窗口[）)]$', '', fact.get('name', ''))
        label = re.fullmatch(r'(?P<provider>非银行|银行)?申请(?:总)?次数', name)
        if not label or fact.get('status') != 'provided':
            continue
        value = fact.get('value')
        if type(value) is bool or not re.fullmatch(r'\d{1,10}(?:次)?', str(value)):
            continue
        provider = label['provider'] or module_names.get(fact.get('module_ref'), '').removesuffix('申请')
        totals.append((fact, provider, int(str(value).removesuffix('次'))))
    for match in APPLICATION_COUNT_CLAIM.finditer(normalized(text)):
        provider = match['provider'] or match['provider_before']
        if match['provider'] and match['provider_before'] and match['provider'] != match['provider_before']:
            raise PrivacyError('申请次数与对应周期来源不一致。')
        windows = time_windows(match['window'])
        candidates = [(fact, count) for fact, family, count in totals
                      if time_windows(fact.get('window', '')) == windows and (not provider or family == provider)]
        # 不同模块即使同值也不能默认合成一个“申请次数”。
        if (not candidates or len({fact.get('module_ref') for fact, _ in candidates}) != 1
                or {count for _, count in candidates} != {int(match['count'])}):
            raise PrivacyError('申请次数与对应周期来源不一致。')
