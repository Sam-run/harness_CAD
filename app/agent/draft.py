"""模型把英文思考草稿写进正文时的识别和拦截。

线上出现过：关了思考（thinking: disabled），Moonshot 网关偶尔仍把思考内容放进 content，
页面收到几万字的英文（"I need respond in Chinese likely. Should build ..."），还被存进了对话历史。
服务端分不清这段文字是思考还是回复，只能按内容判断：开头一小段里没有中文、英文字母很多，就当作草稿。

只拦"后面还有内容"的段落（后面接着工具调用）：最后一段是给用户的回复，即使是英文也要让用户看到。
三处共用 looks_like_draft：页面事件流（TextGate）、落库的历史（history.strip_for_storage）、过程区折叠（process）。
没有在真实模型上复现过这种泄漏，规则来自线上 turn_events 里的两轮样本，只有单元测试。
"""

from __future__ import annotations

import re

HEAD_CHARS = 80  # 只看开头这么多字符
MIN_LETTERS = 40  # 开头里至少这么多英文字母才算草稿，免得把代码、数字当成草稿
_CJK = re.compile("[一-鿿]")


def looks_like_draft(text: str) -> bool:
    """开头 HEAD_CHARS 个字符里没有中文，且英文字母不少于 MIN_LETTERS 个。"""
    head = text[:HEAD_CHARS]
    if _CJK.search(head):
        return False
    return sum(1 for c in head if "a" <= c.lower() <= "z") >= MIN_LETTERS


class TextGate:
    """逐段处理流式正文，决定什么时候把文字发给页面。

    一段文字的开头出现中文，或攒够 HEAD_CHARS 个字符，就能定下来：不是草稿的把攒下的文字一次发出，之后原样放行；
    是草稿的先扣住。这一段结束时，后面还有内容就丢掉，没有就把扣住的文字整段发出。
    中文回复一开头就有中文，几乎不延迟。
    """

    def __init__(self) -> None:
        self._buf: dict[int, str] = {}
        self._state: dict[int, str] = {}  # "pass" 放行，"hold" 扣住，没有记录表示还没定

    def reset(self, index: int) -> None:
        """一段文字开始。同一个下标会在每次模型请求里重复使用，开始时清掉上一次的状态。"""
        self._buf.pop(index, None)
        self._state.pop(index, None)

    def feed(self, index: int, delta: str) -> str:
        """收到一段新增文字，返回现在可以发给页面的部分（可能为空）。"""
        if self._state.get(index) == "pass":
            return delta
        buf = self._buf.get(index, "") + delta
        self._buf[index] = buf
        if self._state.get(index) == "hold":
            return ""
        if not (_CJK.search(buf[:HEAD_CHARS]) or len(buf) >= HEAD_CHARS):
            return ""
        if looks_like_draft(buf):
            self._state[index] = "hold"
            return ""
        self._state[index] = "pass"
        return self._buf.pop(index)

    def end(self, index: int, has_next: bool) -> str:
        """这一段结束，返回还没发出的文字。has_next 表示这一段后面还有别的内容（例如工具调用）。"""
        state = self._state.pop(index, None)
        buf = self._buf.pop(index, "")
        if state == "pass":
            return ""
        if state is None and not looks_like_draft(buf):
            return buf  # 一直没攒够长度的短文字
        return "" if has_next else buf
