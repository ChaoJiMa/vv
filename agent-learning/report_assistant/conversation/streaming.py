"""将模型分块JSON中的客户正文提取为临时草稿；内部协议、工具和来源不展示。"""

import json
import re

from report_assistant.security.privacy import PrivacyError


class _Incomplete(Exception):
    """JSON尚未收完，保留已读取的正文前缀继续等待。"""


def partial_answer_text(source, *, sentences=False, attention_only=False):
    """解析任意分块的JSON前缀，只提取sections/modules行及整体总结的text。

    按JSON结构遍历而不是匹配引号，避免把转义字符串或工具参数中的text当正文。
    不完整的转义和UTF-16代理对暂缓展示；非法结构交由调用者撤回草稿。
    """
    position, parts, attention = 0, [], {}

    def space():
        nonlocal position
        while position < len(source) and source[position] in ' \r\n\t':
            position += 1

    def string():
        nonlocal position
        start = position
        position += 1
        while position < len(source):
            char = source[position]
            if char == '"':
                position += 1
                return json.loads(source[start:position]), True
            if ord(char) < 32:
                raise ValueError('JSON字符串无效。')
            if char == '\\':
                size = 6 if source[position:position + 2] == '\\u' else 2
                if position + size > len(source):
                    break
                position += size
            else:
                position += 1
        prefix = json.loads(source[start:position] + '"')
        # 单个高代理项要等下一块的低代理项，不能先写入UTF-8响应。
        if prefix and 0xD800 <= ord(prefix[-1]) <= 0xDBFF:
            prefix = prefix[:-1]
        prefix.encode('utf-8')
        return prefix, False

    def value(path=()):
        nonlocal position
        if len(path) > 20:
            raise ValueError('JSON嵌套过深。')
        space()
        if position >= len(source):
            raise _Incomplete()
        char = source[position]
        if char == '"':
            text, complete = string()
            if path == ('text',) or (len(path) == 3 and path[0] in {'sections', 'modules'}
                                    and type(path[1]) is int and path[2] == 'text'):
                text.encode('utf-8')
                if sentences and not complete:
                    # 不先展示半句再判断承诺/外链；模型句子结束后才通过共用正文检查发布。
                    endings = list(re.finditer(r'[。！？!?；;\n]|(?<!\d)\.(?=\s|$)', text))
                    text = text[:endings[-1].end()] if endings else ''
                parts.append((path, text))
            if not complete:
                raise _Incomplete()
        elif char in '{[':
            object_value = char == '{'
            closing, keys, index = ('}' if object_value else ']'), set(), 0
            position += 1
            space()
            if position < len(source) and source[position] == closing:
                position += 1
                return
            while True:
                space()
                if position >= len(source):
                    raise _Incomplete()
                if object_value:
                    if source[position] != '"':
                        raise ValueError('JSON键无效。')
                    key, complete = string()
                    if not complete:
                        raise _Incomplete()
                    if key in keys:
                        raise ValueError('JSON键重复。')
                    keys.add(key)
                    space()
                    if position >= len(source):
                        raise _Incomplete()
                    if source[position] != ':':
                        raise ValueError('JSON分隔无效。')
                    position += 1
                else:
                    key = index
                value(path + (key,))
                space()
                if position >= len(source):
                    raise _Incomplete()
                separator = source[position]
                position += 1
                if separator == closing:
                    break
                if separator != ',':
                    raise ValueError('JSON分隔无效。')
                index += 1
        else:
            start = position
            while position < len(source) and source[position] not in ',]} \r\n\t':
                position += 1
            if position == len(source):
                raise _Incomplete()
            if start == position:
                raise ValueError('JSON值无效。')
            literal = json.loads(source[start:position])
            if len(path) == 3 and path[0] == 'modules' and type(path[1]) is int and path[2] == 'needs_attention':
                attention[path[1]] = literal is True

    if not source.lstrip().startswith('{'):
        return ''
    try:
        value()
    except _Incomplete:
        pass
    else:
        space()
        if position != len(source):
            raise ValueError('JSON结尾无效。')
    return '\n\n'.join(text for path, text in parts if text and (
        not attention_only or len(path) == 3 and path[0] == 'modules' and attention.get(path[1], False)))


class AnswerPreview:
    """每次模型请求独立解析；草稿只进内存流，完整答案继续走原最终校验和加密保存。"""

    def __init__(self, guard, sink, *, attention_only=False):
        self.guard, self.sink = guard, sink
        self.attention_only = attention_only
        self.source, self.channel, self.shown, self.blocked = '', None, '', False
        self.sink('')

    def feed(self, delta, channel='text'):
        """推理不进入此函数；切换输出项时撤回上一个临时片段，不拼接不同JSON。"""
        if self.channel != channel:
            self.source, self.channel, self.blocked = '', channel, False
            self.shown = ''
            self.sink('')
        if self.blocked:
            return
        self.source += delta
        try:
            if len(self.source) > 200_000:
                raise ValueError('草稿超过本地预算。')
            text = self.guard.preview_text(partial_answer_text(self.source, sentences=True, attention_only=self.attention_only))
        except (ValueError, UnicodeError, PrivacyError):
            self.blocked = True
            self.shown = ''
            self.sink('')
            return
        if text != self.shown:
            self.shown = text
            self.sink(text)
