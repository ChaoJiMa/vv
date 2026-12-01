"""展示器共用的状态哨兵和JavaScript标量语义，避免各规则模块循环导入。"""

import math


UNCONFIRMED = object()
MISSING = object()
HIDDEN = object()


def js_truthy(value):
    """字符串0、空数组和空对象为真；缺失、null、false、零和非有限数值为假。"""
    if value is MISSING or value is None or value is False:
        return False
    if type(value) in (int, float):
        return value != 0 and math.isfinite(value)
    return value != '' if isinstance(value, str) else True


def js_number(value):
    """仅复现显示器使用的标量Number转换，容器及未知文本不作隐式换算。"""
    if value is MISSING:
        return None
    if value is None or value is False:
        return 0
    if value is True:
        return 1
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value.strip() or '0') if isinstance(value, str) else float(value)
        return number if math.isfinite(number) else None
    except (ValueError, OverflowError):
        return None


def js_string(value):
    """按页面拼接标量，保持undefined/null/布尔及整数浮点的显示差别。"""
    if value is MISSING:
        return 'undefined'
    if value is None:
        return 'null'
    if type(value) is bool:
        return 'true' if value else 'false'
    if type(value) is float and math.isfinite(value) and value.is_integer():
        return str(int(value))
    return str(value)
