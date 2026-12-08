#!/usr/bin/env python3
"""从 docstring 生成公开 API 参考页（docs/public/api/）。

只收公开面：``fish_async_task.__all__`` 里的名字，外加 ``get_task_status``
返回的状态字典类型。静态解析源码（griffe），不导入包——生成页面与构建
站点都不需要编译 Rust 扩展。

用法::

    python scripts/gen_api_docs.py           # 写入 docs/public/api/
    python scripts/gen_api_docs.py --check   # 只比对；页面过期则以非零状态退出

要改这些页面的内容，改对应的 docstring 再重新生成，不要手改生成的文件。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import griffe

sys.path.insert(0, str(Path(__file__).resolve().parent))

from doc_text import reflow  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "docs" / "public" / "api"
PACKAGE = "fish_async_task"

HEADER = (
    "<!-- 本页由 scripts/gen_api_docs.py 从 docstring 生成，不要手改；"
    "改 docstring 后重新生成 -->\n\n"
)

INDEX_INTRO = "这里查的是公开接口的参数、返回值和会抛出的异常。想了解怎么用，看用户" "指南。"

# 各自占一页的类
CLASS_PAGES = ("TaskManager", "TaskFuture")

# 公开对象所在的页面与标题锚点，用于跨页互链
ANCHORS = {
    "TaskManager": ("task-manager.md", "taskmanager"),
    "TaskFuture": ("task-future.md", "taskfuture"),
    "TaskQueueFullError": ("index.md", "taskqueuefullerror"),
    "TaskStatusDict": ("index.md", "taskstatusdict"),
    "TaskStatus": ("index.md", "taskstatus"),
    "current_task_id": ("index.md", "current_task_id"),
    "is_rust_available": ("index.md", "is_rust_available"),
}


# 只匹配同一行里的 ``code``。不限制换行的话，它会从 Markdown 围栏的开头一直
# 吃到结尾，把代码块的两端各拆掉一个反引号
RST_CODE = re.compile(r"``([^`\n]+)``")


def md(text: Optional[str]) -> str:
    """docstring 的文字原样进 Markdown；RST 风格的双反引号改成单反引号"""
    return RST_CODE.sub(r"`\1`", text or "")


def cell(text: Optional[str]) -> str:
    """表格单元：按拼接规则压成一行，转义竖线"""
    return " ".join(reflow(md(text)).split("\n")).strip().replace("|", "\\|")


def code(text: Optional[str], fallback: str = "") -> str:
    return f"`{text}`" if text else fallback


def link(name: "object") -> str:
    """公开对象链到它的页面，其余名字按代码格式原样显示"""
    name = str(name)  # griffe 把部分注解给成表达式对象，str() 得到源码写法
    target = ANCHORS.get(name)
    if target is None:
        return code(name)
    page, anchor = target
    return f"[`{name}`]({page}#{anchor})"


def indent_block(text: str, indent: str) -> List[str]:
    return [(indent + line) if line else "" for line in text.splitlines()]


def signature(name: str, func: "griffe.Alias") -> str:
    """按源码里的写法拼出调用签名"""
    parts: List[str] = []
    keyword_only_started = False
    has_var_positional = any(p.kind.name == "var_positional" for p in func.parameters)
    for param in func.parameters:
        kind = param.kind.name
        if param.name in ("self", "cls") and kind == "positional_or_keyword":
            continue
        if kind == "keyword_only" and not keyword_only_started:
            keyword_only_started = True
            if not has_var_positional:
                parts.append("*")
        star = "*" if kind == "var_positional" else "**" if kind == "var_keyword" else ""
        rendered = star + param.name
        if param.annotation:
            rendered += f": {param.annotation}"
        if param.default is not None and kind in (
            "positional_only",
            "positional_or_keyword",
            "keyword_only",
        ):
            rendered += f" = {param.default}"
        parts.append(rendered)
    text = f"{name}({', '.join(parts)})"
    if func.returns:
        text += f" -> {func.returns}"
    return text


def table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines + [""]


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def check_docstring(obj: "griffe.Alias") -> None:
    """摘要行与正文的缩进要一致，否则正文会带着多余的缩进进 Markdown

    docstring 的第一行（摘要）不参与去缩进。摘要行比正文浅时，正文整体
    多出的缩进会原样留在生成结果里，被 Markdown 当成代码块渲染。
    """
    assert obj.docstring is not None
    lines = obj.docstring.value.split("\n")
    if lines[0] != "":
        return  # 开引号后面紧跟摘要：正文按最小缩进正常去除
    body = [line for line in lines[2:] if line.strip()]
    if not body:
        return
    summary_indent = indent_of(lines[1]) if lines[1].strip() else None
    body_indent = min(indent_of(line) for line in body)
    if summary_indent is None:
        raise SystemExit(f"{obj.path}: docstring 的摘要行是空的")
    if body_indent > summary_indent:
        raise SystemExit(
            f"{obj.path}: docstring 正文缩进 {body_indent} 格，比摘要行的 {summary_indent} 格深；"
            "两处对齐后重新生成"
        )


LIST_ITEM = re.compile(r"(\s*)([-*+]|\d+\.)\s")


def check_rendered(page: str, lines: Sequence[str]) -> None:
    """生成结果里不该有“因为缩进而变成代码块”的段落

    围栏代码块里的缩进是有意的；提示框（``!!!``）正文的缩进也是。除此之外，
    缩进达到 4 格又不是列表项的行，在 Markdown 里会变成代码块；提示框正文里
    同样多缩进一层也是。
    """
    fence = ""
    box_body: Optional[int] = None  # 提示框正文的缩进；None 表示不在提示框里
    for number, line in enumerate(lines, start=1):
        stripped = line.lstrip(" ")
        if not stripped:
            continue
        if fence:
            if stripped == fence:
                fence = ""
            continue
        if stripped.startswith("```"):
            fence = "````" if stripped.startswith("````") else "```"
            continue
        ind = indent_of(line)
        if stripped.startswith("!!!"):
            box_body = ind + 4
            continue
        if box_body is not None:
            if ind >= box_body:
                if ind >= box_body + 4 and not LIST_ITEM.match(line):
                    raise SystemExit(
                        f"docs/public/api/{page}:{number}: 提示框里这一行缩进太深，会被渲染成代码块："
                        f"{stripped}"
                    )
                continue
            box_body = None
        if ind >= 4 and not LIST_ITEM.match(line):
            raise SystemExit(
                f"docs/public/api/{page}:{number}: 这一行缩进太深，会被渲染成代码块：{stripped}"
            )
        if ind >= 8:
            raise SystemExit(f"docs/public/api/{page}:{number}: 列表嵌套过深，检查缩进：{stripped}")


def render_sections(obj: "griffe.Alias", indent: str = "") -> List[str]:
    """把 docstring 的各个段落渲染成 Markdown"""
    if obj.docstring is None:
        return []
    check_docstring(obj)
    lines: List[str] = []
    for section in obj.docstring.parsed:
        kind = section.kind.name
        if kind == "text":
            lines += indent_block(reflow(md(section.value)), indent) + [""]
        elif kind == "parameters":
            rows = []
            for param in section.value:
                variadic = param.name.startswith("*")
                default = "—" if variadic or param.default is None else code(param.default)
                rows.append(
                    [
                        code(param.name),
                        code(param.annotation, "—"),
                        default,
                        cell(param.description),
                    ]
                )
            lines += table(["参数", "类型", "默认值", "说明"], rows)
        elif kind in ("returns", "yields"):
            # 说明可能带多行列表，不塞进表格
            label = "返回" if kind == "returns" else "产出"
            for item in section.value:
                lines.append(f"{indent}**{label}**：{code(item.annotation, '—')}")
                lines.append("")
                description = reflow(md(item.description)).strip()
                # 带方括号的注解（Optional[...]）griffe 认不出“名字: 说明”的写法，
                # 注解会留在说明的开头；上面已经单独列出，这里去掉
                annotation = str(item.annotation) if item.annotation else ""
                if annotation and description.startswith(annotation + ":"):
                    description = description[len(annotation) + 1 :].lstrip()
                if description:
                    lines += [indent + line for line in description.splitlines()] + [""]
        elif kind == "raises":
            lines.append(f"{indent}**抛出**")
            lines.append("")
            for raised in section.value:
                description = " ".join(reflow(md(raised.description)).split()).strip()
                lines.append(f"{indent}- {link(raised.annotation)}：{description}".rstrip("："))
            lines.append("")
        elif kind == "admonition":
            lines += render_admonition(section.value, indent)
        else:
            raise SystemExit(f"{obj.path}: 未处理的 docstring 段落类型 {kind}")
    return lines


def render_admonition(admonition: "object", indent: str) -> List[str]:
    body = reflow(md(getattr(admonition, "contents", ""))).strip("\n")
    kind = getattr(admonition, "kind", "note")
    if body.lstrip().startswith(">>>"):
        # 交互式片段没人执行得了。示例写成完整的 Python 代码块，文档测试面会跑它
        raise SystemExit("示例请写成完整的 ```python 代码块，不要用 >>> 交互式片段")
    if kind in ("example", "examples"):
        # 示例直接放在正文里，不套提示框
        return indent_block(body, indent) + [""]
    titles = {
        "note": "note",
        "warning": "warning",
        "danger": "danger",
        "tip": "tip",
        "info": "info",
    }
    return [f"{indent}!!! {titles.get(kind, 'note')}"] + indent_block(body, indent + "    ") + [""]


def attribute_rows(cls: "griffe.Alias") -> List[Tuple[str, str, str]]:
    """类的公开属性：(名称, 值或类型, 说明)；没有说明的属性直接报错"""
    rows: List[Tuple[str, str, str]] = []
    for name, member in cls.all_members.items():
        if not member.is_attribute or name.startswith("_"):
            continue
        description = ""
        if member.docstring is not None:
            description = " ".join(
                piece.value for piece in member.docstring.parsed if piece.kind.name == "text"
            ).strip()
        if not description:
            raise SystemExit(f"{cls.path}.{name}: 公开属性缺少说明（在赋值下方写 docstring）")
        value = getattr(member, "value", None) or code(member.annotation, "—")
        rows.append(
            (code(name), value if value.startswith("`") else code(value), cell(description))
        )
    return rows


def render_callable(name: str, obj: "griffe.Alias", level: str = "###") -> List[str]:
    # 签名不是可执行语句，用 text 标记，文档测试面不会去跑它
    lines = [f"{level} `{name}`", "", "```text", signature(name, obj), "```", ""]
    return lines + render_sections(obj)


def render_binding(name: str, obj: "griffe.Alias") -> List[str]:
    """模块级的属性或类型别名：一行赋值加说明"""
    doc = render_sections(obj)
    if not doc:
        raise SystemExit(f"{obj.path}: 公开属性缺少说明（在赋值下方写 docstring）")
    if obj.annotation:
        definition = f"{name}: {obj.annotation}"
    else:
        definition = f"{name} = {obj.value}"  # 类型别名的右值是源码里的表达式
    return [f"### `{name}`", "", "```text", definition, "```", ""] + doc


def render_class(cls: "griffe.Alias") -> Dict[str, str]:
    page, _ = ANCHORS[cls.name]
    out = [HEADER, f"# {cls.name}", ""]
    out += render_sections(cls)
    new = cls.members.get("__new__")
    if new is not None and new.docstring is not None:
        out += ["## 构造", "", "```text", signature(cls.name, new), "```", ""]
        out += render_sections(new)
    attributes = attribute_rows(cls)
    if attributes:
        out += ["## 类属性", ""] + table(["属性", "值", "说明"], attributes)
    methods = [
        (name, member)
        for name, member in cls.all_members.items()
        if member.is_function and not name.startswith("_")
    ]
    if methods:
        out += ["## 方法", ""]
        for name, member in methods:
            out += render_callable(name, member)
    enter = cls.members.get("__enter__")
    if enter is not None and enter.docstring is not None:
        out += ["## 用在 with 语句里", ""] + render_sections(enter)
    return {page: "\n".join(out).rstrip("\n") + "\n"}


def render_module(pkg: "griffe.Alias") -> Dict[str, str]:
    # 静态解析保留源码里的引号
    exported = [str(item).strip("\"'") for item in pkg["__all__"].value.elements]
    out = [HEADER, "# API 参考", ""]
    if pkg.docstring is not None:
        out += render_sections(pkg)
    out += [INDEX_INTRO, "", "## 类", ""]
    for name in CLASS_PAGES:
        page, anchor = ANCHORS[name]
        summary = render_sections(pkg[name])
        first = next((line for line in summary if line.strip()), "")
        out.append(f"- [`{name}`]({page}#{anchor})：{first}")
    out += ["", "## 模块级", ""]
    for name in exported:
        target = pkg[name]
        if target.is_class:
            if name not in CLASS_PAGES:
                out += [f"### `{name}`", ""] + render_sections(target)
        elif target.is_function:
            out += render_callable(name, target)
        else:
            out += render_binding(name, target)
    # 状态字典：get_task_status 的返回类型，公开面之外唯一需要解释的类型
    types = pkg["types"]
    out += ["## 状态字典", ""]
    out += render_binding("TaskStatus", types["TaskStatus"])
    status_dict = types["TaskStatusDict"]
    out += [f"### `TaskStatusDict`", ""] + render_sections(status_dict)
    out += table(["字段", "类型", "说明"], attribute_rows(status_dict))
    return {"index.md": "\n".join(out).rstrip("\n") + "\n"}


# 正文里裸写的标识符：带下划线的名字、驼峰的类名和异常名、全大写的常量和环境变量
BARE_NAME = re.compile(
    r"(?<![\w.`-])("
    r"[A-Za-z]\w*\w(?:_\w+)+"  # submit_task、fish_async_task
    r"|[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+"  # TaskManager、ValueError
    r"|[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+"  # TASK_TIMEOUT、DEFAULT_QUEUE_SIZE
    r"|shutdown"
    r")(?![\w.`(])"
)
INLINE_CODE = re.compile(r"(`[^`]*`)")


def codeify(line: str) -> str:
    """docstring 里为了 help() 的可读性裸写的标识符，到了页面上排成代码字体"""
    stripped = line.lstrip()
    if stripped.startswith("#") or (set(stripped) <= set("| -:\n")):
        return line  # 标题、表格分隔行
    parts = INLINE_CODE.split(line)
    for index, part in enumerate(parts):
        if not part.startswith("`"):
            parts[index] = BARE_NAME.sub(r"`\1`", part)
    return "".join(parts)


def codeify_page(text: str) -> str:
    out: List[str] = []
    fence = ""
    for line in text.split("\n"):
        stripped = line.lstrip(" ")
        if fence:
            out.append(line)
            if stripped == fence:
                fence = ""
        elif stripped.startswith("```"):
            fence = "````" if stripped.startswith("````") else "```"
            out.append(line)
        else:
            out.append(codeify(line))
    return "\n".join(out)


def generate() -> Dict[str, str]:
    pkg = griffe.load(PACKAGE, search_paths=[str(ROOT)], docstring_parser="google")
    pages: Dict[str, str] = {}
    pages.update(render_module(pkg))
    for name in CLASS_PAGES:
        pages.update(render_class(pkg[name]))
    pages = {name: codeify_page(text) for name, text in pages.items()}
    for name, text in pages.items():
        check_rendered(name, text.split("\n"))
    return pages


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="只比对，不写入")
    args = parser.parse_args(argv)
    pages = generate()
    if not args.check:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        for name, text in pages.items():
            (OUT_DIR / name).write_text(text, encoding="utf-8")
        print(f"已生成 {len(pages)} 个页面 -> {OUT_DIR.relative_to(ROOT)}")
        return 0
    stale = [
        name
        for name, text in pages.items()
        if not (OUT_DIR / name).exists() or (OUT_DIR / name).read_text(encoding="utf-8") != text
    ]
    extra = sorted(p.name for p in OUT_DIR.glob("*.md") if p.name not in pages)
    for name in stale:
        print(f"过期: docs/public/api/{name}（运行 python scripts/gen_api_docs.py 重新生成）")
    for name in extra:
        print(f"多余的生成页: docs/public/api/{name}")
    return 1 if stale or extra else 0


if __name__ == "__main__":
    sys.exit(main())
