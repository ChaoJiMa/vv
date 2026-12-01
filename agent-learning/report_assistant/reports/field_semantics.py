"""已核实的新版字段释义和常见别名；按模块及完整路径绑定，不解释未知旧参考。"""

import re


# 来源：固定9c21099e的SSJ与社保适配器。释义说明字段口径，不把定义当作用户结果。
_MEANINGS = {
    (176, 'report.ssjModules.176.vehicleCount'): (
        '报告返回的名下登记车辆总数；车辆明细条数不能代替这个总数。',
        ('我有几辆车', '我有多少辆车', '我名下有几辆车', '名下有多少辆车', '车辆总数', '名下车辆数量'), '辆'),
    (177, 'report.ssjModules.177.executive'): (
        '报告中查询人当前是否担任企业高管的核验结果。', ('我是企业高管吗', '我是不是企业高管', '是否担任企业高管'), ''),
    (177, 'report.ssjModules.177.legalRepresentative'): (
        '报告中查询人当前是否担任企业法人的核验结果。', ('我是企业法人吗', '我是不是企业法人', '是否担任企业法人'), ''),
    (175, 'report.socialSecurity.baseRange'): (
        '报告返回的社保缴费基数区间；区间不能反推精确金额。', ('社保缴费基数', '社保基数', '我的社保基数'), ''),
    (175, 'report.socialSecurity.company'): (
        '报告中已经脱敏的社保缴费单位名称。', ('社保缴费单位', '社保在哪家公司缴纳', '我的社保缴费单位'), ''),
    (175, 'report.socialSecurity.paymentMonth'): (
        '报告返回的最近社保缴费年月。', ('社保最近缴费时间', '最近社保缴费月份', '社保缴到什么时候'), ''),
    (175, 'report.socialSecurity.paymentStatus'): (
        '报告返回的社保参保缴费状态。', ('社保状态', '我的社保状态', '社保参保状态'), ''),
}


def field_profile(field):
    """只返回当前字段精确登记的释义、别名和量词；未知字段返回空元信息。"""
    meaning, aliases, unit = _MEANINGS.get((field.get('module_id'), field.get('path')), ('', (), ''))
    return {'meaning': meaning, 'aliases': aliases, 'unit': unit}


def normalize_alias(text):
    """去掉普通空白及标点，使同一业务别名在目标账本和本地查询中一致。"""
    return re.sub(r'[\s，,。.!！?？、：:（）()]', '', text)


def matching_aliases(question, field):
    """以完整登记短语匹配当前字段；不按单个“车”或“状态”扩大范围。"""
    text = normalize_alias(question)
    return [alias for alias in field_profile(field)['aliases'] if normalize_alias(alias) in text]
