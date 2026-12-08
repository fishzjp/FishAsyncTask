"""文档里的硬换行中文段落拼回一行

Markdown 把段内的软换行渲染成一个空格。中文句子在源文件里按宽度硬换行之后，
每个换行处都会多出一个空格（"……取消还没 开始的任务"）。英文靠空格分词，
多一个空格看不出来；中文不行。所以公开文档和 README 的正文一段写在一行里。

docstring 要照顾源码里的可读性，仍然按宽度换行，由生成 API 页面的脚本在
生成时调用这里的 ``reflow`` 拼回去。文档测试面用 ``wrapped_lines`` 检查
手写的页面和 README 有没有又写回硬换行。

拼接规则：中文与中文之间、中文标点前后不加空格；中文与英文、数字之间保留
一个空格，和源文件里的写法一致；英文单词之间保留一个空格。行尾有两个空格
或反斜杠的硬换行原样保留。
"""

from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})")
LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")
# 自己占一行、不与上下文拼接的行：标题、表格、引用、图片与徽章、HTML、提示框、链接定义
ATOMIC = re.compile(
    r"^\s*(?:#|\||>|!\[|\[!\[|<!--|!!!|\[[^\]]*\]:|</?[a-zA-Z][a-zA-Z0-9-]*(?:\s|>|/>))"
)
AUTOLINK_END = re.compile(r"<(?:https?|ftp|mailto):[^<>]*>$")

# 首行满足这些写法的“列表项”其实是正文：例如以 "2.5 秒" 开头的句子
NOT_A_LIST = re.compile(r"^\s*\d+\.\d")

CJK_RANGES = (
    ("\u3400", "\u4dbf"),
    ("\u4e00", "\u9fff"),
    ("\uf900", "\ufaff"),
    ("\u3000", "\u303f"),  # 中文标点
    ("\uff00", "\uffef"),  # 全角标点
)


def _is_cjk_punct(char: str) -> bool:
    return "\u3000" <= char <= "\u303f" or "\uff00" <= char <= "\uffef" or char in "—…·"


def _is_cjk(char: str) -> bool:
    return any(low <= char <= high for low, high in CJK_RANGES)


def _is_word(char: str) -> bool:
    # 反引号算作行内代码的开头或结尾，两侧要不要空格按英文单词的规则走
    return char.isascii() and (char.isalnum() or char in "_`")


def _starts_with_word(text: str) -> bool:
    """这一行是不是以英文单词开头

    引号、方括号跟着里面的第一个字符走：``"failed"`` 算英文，
    ``"跑一个函数"`` 和 ``[取消与超时](…)`` 算中文。
    """
    if text[:1] in "[\"'" and len(text) > 1:
        return _is_word(text[1])
    # 尖括号自动链接：<https://…>
    if (
        text[:6].lower() in ("<http:", "<https", "<mailt", "<ftp:/")
        or text[:7].lower() == "<mailto"
    ):
        return True
    return bool(text) and _is_word(text[0])


def _ends_with_word(text: str) -> bool:
    if text[-1:] in "\"'" and len(text) > 1:
        return _is_word(text[-2])
    if text.endswith(">") and AUTOLINK_END.search(text[-100:]):
        return True
    return _is_word(text[-1])


def glue(left: str, right: str) -> str:
    """两行拼在一起时中间放什么"""
    if not left or not right:
        return ""
    tail, head = left[-1], right[0]
    if _is_cjk_punct(tail) or _is_cjk_punct(head):
        return ""
    if _is_cjk(tail) and _is_cjk(head):
        return ""
    if _is_cjk(tail) or _is_cjk(head):
        return " " if _ends_with_word(left) or _starts_with_word(right) else ""
    if tail in "([{</\\" or head in ")]},.;:!?%":
        return ""
    return " "


def is_hard_break(line: str) -> bool:
    """行尾两个空格或反斜杠：作者要的就是换行"""
    return line.endswith("\\") or line.endswith("  ")


def join_lines(lines: Sequence[str]) -> Tuple[List[str], List[int]]:
    """把一个段落的各行拼起来，返回拼好的行和“被拼掉的行”的下标"""
    merged: List[str] = []
    swallowed: List[int] = []
    for index, raw in enumerate(lines):
        line = raw.rstrip()
        if not line:
            continue
        if merged and not is_hard_break(lines[index - 1]):
            # 续行要去掉自己的缩进再判断要不要空格，否则看到的首字符是空格
            content = line.strip()
            merged[-1] = merged[-1].rstrip() + glue(merged[-1].rstrip(), content) + content
            swallowed.append(index)
        else:
            merged.append(line)
    return merged, swallowed


def reflow(text: str) -> str:
    """把硬换行的正文和列表项各拼成一行；代码块、表格、标题原样保留"""
    return _run(text)[0]


def wrapped_lines(text: str) -> List[int]:
    """返回因硬换行而被拼掉的行在原文里的行号（从 1 起）"""
    return _run(text)[1]


def _run(text: str) -> Tuple[str, List[int]]:
    out: List[str] = []
    block: List[str] = []  # 正在收集的段落或列表项（含首行的缩进）
    block_start = 0  # block 首行在原文里的行号
    fence = ""
    swallowed: List[int] = []

    def flush() -> None:
        if not block:
            return
        merged, gone = join_lines(block)
        out.extend(merged)
        swallowed.extend(block_start + offset for offset in gone)
        block.clear()

    for number, raw in enumerate(text.split("\n"), start=1):
        stripped = raw.strip()
        if fence:
            out.append(raw)
            if stripped == fence:
                fence = ""
            continue
        if not stripped:
            flush()
            out.append("")
            continue
        marker = FENCE.match(raw)
        if marker:
            flush()
            fence = marker.group(2)
            out.append(raw)
            continue
        if ATOMIC.match(raw):
            flush()
            out.append(raw)
            continue
        starts_item = LIST_ITEM.match(raw) and not NOT_A_LIST.match(raw)
        if starts_item or not block:
            flush()
            block, block_start = [raw], number
            continue
        # 续行：列表项或段落的后面一行。缩进比首行深 4 格以上是代码块，不碰
        base_indent = len(block[0]) - len(block[0].lstrip(" "))
        indent = len(raw) - len(raw.lstrip(" "))
        if indent - base_indent >= 4:
            flush()
            out.append(raw)
            continue
        block.append(raw)

    flush()
    return "\n".join(out), swallowed
