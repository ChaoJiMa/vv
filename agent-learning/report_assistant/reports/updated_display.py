"""新版目录的受限展示器：固定适配器状态门槛及可证明同字段的叶子表达式。"""

import re
from decimal import Decimal, ROUND_HALF_UP

from report_assistant.reports.display_values import MISSING, HIDDEN, UNCONFIRMED, js_truthy, js_string, js_number


# 来源：9c21099e的ssjVehicle/ssjEnterprise/socialSecurity适配器及VehicleQuery/presentation。
_SSJ_TYPES = {176: 'module_ssj_vehicle', 177: 'module_ssj_enterprise_simple',
              178: 'module_ssj_enterprise_cases', 179: 'module_ssj_enterprise_detail',
              180: 'module_ssj_enterprise_summary'}
_SSJ_PATHS = {
    176: {'vehicleCount', 'rows[].plateNum', 'rows[].plateColor', 'rows[].vehicleType'},
    177: {'executive', 'legalRepresentative'},
    178: {'rows[].' + key for key in ('punishNumber', 'departmentName', 'type', 'decisionDate', 'reason', 'content')},
    179: ({'rows[].' + key for key in ('name', 'regStatus', 'relationship', 'typeJoin', 'creditCode', 'regNumber',
                                     'legalPersonName', 'regCapital', 'estiblishTime', 'industry', 'companyOrgType')}
          | {'rows[].historicalShareholdings[].' + key for key in ('orgHolderType', 'investDate', 'subscriptAmt', 'investRate')}),
    180: {'rows', 'rows[].name', 'rows[].regStatus', 'rows[].relationship', 'rows[].typeJoin'},
}
_ROLES = {'lp': '法人', 'tm': '高管', 'sh': '股东', 'his_tm': '历史高管', 'his_sh': '历史股东'}
_COLORS = {0: '蓝色', 1: '黄色', 2: '黑色', 3: '白色', 4: '渐变绿色', 5: '黄绿双拼色',
           6: '蓝白渐变色', 7: '临时牌照', 11: '绿色', 12: '红色'}
_VEHICLES = {1: '车长 <6 米且载客 ≤9 人的客车', 2: '车长 <6 米且载客 [10–19] 人的客车',
             3: '车长 ≥6 米且载客 ≤39 人的客车', 4: '车长 ≥6 米且载客 ≥40 人的客车',
             11: '2 轴，车长 <6 米且总质量 <4.5 吨的货车', 12: '2 轴，车长 ≥6 米或总质量 ≥4.5 吨的货车',
             13: '3 轴货车', 14: '4 轴货车', 15: '5 轴货车', 16: '6 轴货车',
             21: '2 轴，车长 <6 米且总质量 <4.5 吨的专项作业车',
             22: '2 轴，车长 ≥6 米或总质量 ≥4.5 吨的专项作业车',
             23: '3 轴专项作业车', 24: '4 轴专项作业车', 25: '5 轴专项作业车', 26: '6 轴及以上专项作业车'}
_ACCESS = r'[A-Za-z_]\w*(?:(?:\?\.|\.)[A-Za-z_]\w*)+'


def updated_dependencies(field):
    """只声明已核实模块的状态依赖；由现有工具在本地读取并过滤凭据。"""
    mid, path = field.get('module_id'), field.get('path', '')
    if mid in _SSJ_TYPES and path.startswith(f'report.ssjModules.{mid}.'):
        return (f'report.ssjModules.{mid}',)
    if mid == 175 and path.startswith('report.socialSecurity.'):
        return ('report.socialSecurity.flag', 'report.socialSecurity.found')
    if mid == 11 and path.startswith('report.abnormalBehavior.'):
        return ('report.abnormalBehavior',)
    if (type(mid) is int and (73 <= mid <= 103 or 110 <= mid <= 123)
            and field.get('frontend_processing', '').startswith(('企业专用入口', '安徽企业专用入口'))):
        return ('report.spData',)
    return ()


def _text(value):
    """适配器仅接受字符串，空白占位不被当作新的事实值。"""
    return value if isinstance(value, str) and value.strip() else ''


def _list_text(value, roles=False):
    """列表先过滤字符串、去空白和去重；角色编码只用核实词表映射。"""
    if not isinstance(value, list):
        return ''
    texts = [entry.strip() for entry in value if isinstance(entry, str) and entry.strip()]
    return '、'.join(dict.fromkeys(_ROLES.get(entry, '未知身份') if roles else entry for entry in texts))


def _ssj_leaf(field, value):
    """执行SSJ适配器的严格标量类型；编码转文字，普通文字不反推数值。"""
    key, mid = field['path'].rsplit('.', 1)[-1], field['module_id']
    if mid == 176 and key == 'vehicleCount':
        return value if type(value) in (int, float) and js_number(value) is not None else MISSING
    if mid == 176 and key in ('plateColor', 'vehicleType'):
        if type(value) not in (int, float) or js_number(value) is None:
            return ''
        mapping, unknown = (_COLORS, '未知颜色') if key == 'plateColor' else (_VEHICLES, '未知类型')
        return mapping.get(value, unknown + '（' + js_string(value) + '）')
    if mid == 177 and key in ('executive', 'legalRepresentative'):
        return '是' if value is True else '否' if value is False else ''
    if key in ('relationship', 'typeJoin'):
        return _list_text(value, roles=key == 'relationship')
    return _text(value)


def _ssj_rows(field, rows, segments):
    """复现适配器过滤非对象记录，并按原记录位置投影嵌套明细，避免串行。"""
    if not isinstance(rows, list):
        return []
    key, *tail = segments
    result = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if key.endswith('[]'):
            value = _ssj_rows(field, row.get(key[:-2]), tail)
            result.append({'present': key[:-2] in row, 'value': value})
        else:
            result.append({'present': key in row, 'value': _ssj_leaf(field, row.get(key, MISSING))})
    return result


def _case_companies(source):
    """构造与适配器相同的选项标识和文案；标识只在本地配对，不进入字段事实。"""
    if isinstance(source.get('enterprises'), list):
        rows = [row for row in source['enterprises'] if isinstance(row, dict) and isinstance(row.get('enterpriseId'), str)]
        names = [_text(row.get('name')).strip() or '企业名称未提供' for row in rows]
        labels = [f'{i}. {name}' for i, name in enumerate(names, 1)] if len(set(names)) != len(names) else names
        return [(row['enterpriseId'], label) for row, label in zip(rows, labels)]
    rows = source.get('rows', [])
    names = [row.get('name') if isinstance(row.get('name'), str) else '' for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return [(name, name.strip() or '企业名称未提供') for name in dict.fromkeys(names)]


def _case_details(field, source):
    """处罚结果携带可见企业文案，按enterpriseId配对；不能把同名企业的日期混用。"""
    if not isinstance(source.get('rows'), list):
        return MISSING
    options = _case_companies(source)
    has_ids = isinstance(source.get('enterprises'), list)
    labels = dict(options)
    if len(labels) != len(options):
        return UNCONFIRMED
    key = field['path'].rsplit('.', 1)[-1]
    result = []
    for row in source['rows']:
        if not isinstance(row, dict):
            continue
        identity = row.get('enterpriseId') if has_ids else row.get('name') if isinstance(row.get('name'), str) else ''
        if not isinstance(identity, str) or identity not in labels:
            continue
        result.append({'present': key in row, 'value': {'企业名称': labels[identity], '结果': _text(row.get(key))}})
    return result


def updated_display(field, value, present, deps, theme):
    """返回(是否接管, 展示值)；未知字段不接管，明确失败状态不展示残留值。"""
    mid, path = field.get('module_id'), field.get('path', '')
    if mid in _SSJ_TYPES and path.startswith(f'report.ssjModules.{mid}.'):
        tail = path.removeprefix(f'report.ssjModules.{mid}.')
        company_selector = (mid == 178 and path == 'report.ssjModules.178.enterprises[].name | report.ssjModules.178.rows[].name'
                            and field.get('name') == '企业名称')
        if tail not in _SSJ_PATHS[mid] and not company_selector:
            # 后续新增路径必须重新核实，不把同模块任何文字字段都视作已支持。
            return False, None
        source = deps.get(f'report.ssjModules.{mid}', MISSING)
        if source is MISSING or source is None:
            return True, MISSING
        if not isinstance(source, dict) or source.get('type') != _SSJ_TYPES[mid]:
            return True, MISSING
        if source.get('available') is not True:
            return True, UNCONFIRMED
        if '|' in tail:
            # 企业选择器的候选名称由同一模块快照生成，不自行选择处罚字段的回退优先级。
            if mid != 178 or field.get('name') != '企业名称':
                return True, UNCONFIRMED
            return True, [label for _, label in _case_companies(source)]
        if tail == 'rows':
            # 序号是视图位置，不作为报告事实指标暴露。
            return True, HIDDEN
        if tail.startswith('rows[].'):
            if mid == 178:
                return True, _case_details(field, source)
            if not isinstance(source.get('rows'), list):
                return True, MISSING
            return True, _ssj_rows(field, source.get('rows'), tail[len('rows[].'):].split('.'))
        if '.' not in tail:
            return True, _ssj_leaf(field, source.get(tail, MISSING))
        return True, UNCONFIRMED
    if mid == 175 and path.startswith('report.socialSecurity.'):
        if path.rsplit('.', 1)[-1] not in {'baseRange', 'company', 'paymentMonth', 'paymentStatus', 'statusLabel'}:
            return False, None
        flag, found = deps.get('report.socialSecurity.flag'), deps.get('report.socialSecurity.found')
        if type(flag) not in (int, float) or flag != 0 or type(found) is not bool:
            return True, UNCONFIRMED
        if found is False:
            return True, HIDDEN
        return True, _text(value)
    if mid == 11 and path.startswith('report.abnormalBehavior.'):
        # hasNested按非null判断，但小微企业和专业版分支不展示嵌套结果。
        if theme in (6, 40) or deps.get('report.abnormalBehavior', MISSING) in (MISSING, None):
            return True, HIDDEN
        return True, value if value is MISSING or value is None or type(value) in (str, int, float, bool) else UNCONFIRMED
    if 'report.spData' in deps and not js_truthy(deps['report.spData']):
        # CompanyModule/AhCompanyModule只在spData真值存在时挂载详情，残留叶子不能越过入口。
        return True, HIDDEN
    return False, None


def simple_source_formatter(field):
    """只识别已登记同字段的直出、真值占位及空值占位；绝不执行表达式。

    表达式的访问链必须是当前字段路径的完整后缀，谓语两侧须相同。函数调用、
    组合运算、多个字段、任意字符串占位及动态下标均拒绝，交给后续专项核实。
    """
    rule, path = field.get('frontend_processing', ''), field.get('path', '')
    number_formatter = _source_number_formatter(field)
    if number_formatter is not None:
        return number_formatter
    allowed = rule.startswith(('按源码表达式读取并展示', '案号按源码候选字段取值', '安徽企业专用入口', '企业专用入口'))
    if not allowed or '|' in path or field.get('enum_mapping'):
        return None
    marker = ' 表达式：' if ' 表达式：' in rule else ' 当前绑定：'
    if marker not in rule:
        return None
    expression = rule.split(marker, 1)[1].split('；', 1)[0].strip().rstrip(',')
    placeholder = r'(?P<fallback>0|"——"|\'——\'|"-"|\'-\'|"--"|\'--\'|""|\'\')'
    match = re.fullmatch(r'(?P<access>' + _ACCESS + r')\s*(?:(?P<op>\|\||\?\?)\s*' + placeholder + r')?', expression)
    if match is None:
        match = re.fullmatch(r'(?P<access>' + _ACCESS + r')\s*\?\s*(?P<repeat>' + _ACCESS + r')\s*:\s*' + placeholder, expression)
        if match is None or match['access'] != match['repeat']:
            return None
        op = '||'
    else:
        op = match['op']
    suffix = match['access'].replace('?.', '.').split('.', 1)[1]
    if not path.endswith('.' + suffix):
        return None
    raw_fallback = match['fallback']
    fallback = 0 if raw_fallback == '0' else raw_fallback[1:-1] if raw_fallback else None

    def display(value):
        if isinstance(value, (dict, list)):
            return UNCONFIRMED
        if fallback == 0 and (value is MISSING or value is None or value == ''):
            # 页面占位零不代表真实结果；继续保留报告缺失、null和空白状态。
            return value
        if op == '||' and not js_truthy(value) or op == '??' and (value is MISSING or value is None):
            return fallback
        return value
    return display


def _source_number_formatter(field):
    """复现已核实的同叶子format和比例toFixed；不解析其他函数或补造缺失的零。"""
    rule, path = field.get('frontend_processing', ''), field.get('path', '')
    if ' 表达式：' not in rule or '|' in path or field.get('enum_mapping'):
        return None
    expression = rule.split(' 表达式：', 1)[1].split('；', 1)[0].strip()
    percent = rule.startswith('按表达式先乘100、toFixed(2)保留两位并加%')
    if percent:
        match = re.fullmatch(r'\(\((' + _ACCESS + r')\s*\|\|\s*0\)\s*\*\s*100\)\.toFixed\(2\)', expression)
        places = 2
    elif rule.startswith('调用common.format：'):
        match = re.fullmatch(r'format\((' + _ACCESS + r')(?:,\s*([0-6]))?\)', expression)
        places = int(match[2]) if match and match[2] is not None else 0
    else:
        return None
    if match is None or not path.endswith('.' + match[1].replace('?.', '.').split('.', 1)[1]):
        return None

    def display(value):
        if value is MISSING or value is None or value == '':
            return value
        if isinstance(value, str) and not value.strip():
            return ''
        number = js_number(value)
        if type(value) is bool or number is None or abs(number) > 10 ** 15:
            return UNCONFIRMED
        shown = number * 100 if percent else abs(number)
        if places:
            # JS toFixed从实际二进制数舍入，不能用Python默认的十进制银行家舍入。
            text = format(Decimal.from_float(shown).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP), f'.{places}f')
        else:
            text = js_string(shown)
            if 'e' in text.casefold():
                return UNCONFIRMED
        if percent:
            return text + '%'
        integer, dot, fraction = text.partition('.')
        return ('-' if number < 0 else '') + format(int(integer), ',') + (dot + fraction if dot else '')
    return display
