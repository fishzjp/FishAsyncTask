"""文档里的代码必须跑得通

README 与公开文档页（docs/public/）里的 Python 代码块，按页内先后顺序拼成一个
脚本，在子进程里实际执行。文档与代码脱节的事在这个库里反复发生过——队列满抛
什么异常、有没有 cancel_task、任务失败时抛哪一种异常，文档都写错过或过期过。
这里不比对文字，只看结果：代码块跑不通，或者子进程里出现未捕获的回溯，测试
就失败。

约定：
- 一页之内的代码块共享一个进程，自上而下依次执行（读者也是这样读的）
- 不打算执行的代码块，语言标记里写 no-run，并在块内第一行写 ``# no-run: 原因``
- 子进程以隔离模式启动，sys.path 只指向本仓库，避免被别处的安装抢走导入

另一条规矩：正文和列表项一段写在一行里，不按宽度硬换行。Markdown 把段内的
换行渲染成一个空格，中文句子硬换行之后每处换行都多出一个空格。规则与拼接
实现在 scripts/doc_text.py，生成的 API 页面靠它在生成时拼回去。
"""

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

import pytest

import fish_async_task

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import doc_text  # noqa: E402

README = ROOT / "README.md"
CHANGELOG = ROOT / "CHANGELOG.md"
PUBLIC_DOCS = ROOT / "docs" / "public"
RUN_LANGUAGES = {"python", "py"}
SKIP_MARK = "no-run"
PAGE_TIMEOUT = 120

# 子进程导入的必须是测试套件自己用的那一份包：本地树内构建时带 .so 的源码目录，
# CI 上是 maturin develop 装进 site-packages 的那一份。写死仓库根目录会在 CI 上
# 落到没有扩展的源码副本，示例就跑在纯 Python 回退上了
PACKAGE_PARENT = Path(fish_async_task.__file__).resolve().parents[1]

# 库会读取的配置项一律清掉，让每页从默认配置出发；需要设置的页面在自己代码里设
CONFIG_PREFIXES = (
    "TASK_",
    "WORKER_",
    "MAX_TASK",
    "ADAPTIVE_",
    "SHARD_",
    "BATCH_",
    "ENABLE_",
    "PYTHON",
)

HEADER = [
    "import sys",
    "",
    f"sys.path.insert(0, {str(PACKAGE_PARENT)!r})",
    "",
]
# 收尾由测试面追加，不属于文档：关闭文档里没有关掉的实例，让子进程干净退出
EPILOGUE = [
    "",
    "# ---- 测试面追加的收尾 ----",
    "from fish_async_task import TaskManager as _TaskManager",
    "",
    "for _key in list(_TaskManager._instances):",
    "    _TaskManager.destroy_instance(_key)",
]

FENCE = re.compile(r"^(\s*)(`{3,})(.*)$")


class Block(NamedTuple):
    index: int  # 页内第几个被执行的代码块（从 1 起）
    doc_line: int  # 代码块正文在文档里的起始行
    info: str  # 围栏的语言标记
    code: List[str]


class Page(NamedTuple):
    blocks: List[Block]  # 会被执行的代码块
    unexplained: List[int]  # 写了 no-run 却没给原因的代码块所在文档行


def parse(path: Path) -> Page:
    """按围栏切出一页里的 Python 代码块，保持文档顺序"""
    blocks: List[Block] = []
    unexplained: List[int] = []
    fence_len = 0  # 0 表示不在围栏内
    info, body, body_start, first_line = "", [], 0, ""
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        match = FENCE.match(line)
        if not match:
            if fence_len:
                body.append(line)
                if not first_line and line.strip():
                    first_line = line
            continue
        marker, text = match.group(2), match.group(3).strip()
        if fence_len == 0:
            fence_len, info, body, body_start, first_line = len(marker), text, [], number + 1, ""
        elif len(marker) == fence_len and text == "":
            language = info.split()[0] if info else ""
            if SKIP_MARK in info:
                if "no-run:" not in first_line:
                    unexplained.append(body_start)
            elif language in RUN_LANGUAGES:
                blocks.append(Block(len(blocks) + 1, body_start, info, list(body)))
            fence_len = 0
        else:
            body.append(line)  # 更长的围栏或带标记的行：属于外层代码块的内容
            if not first_line and line.strip():
                first_line = line
    return Page(blocks, unexplained)


def compose(blocks: List[Block]) -> Tuple[List[str], Dict[int, int]]:
    """拼出脚本，并给出每个代码块在脚本里的起始行，供失败时定位"""
    script: List[str] = list(HEADER)
    starts: Dict[int, int] = {}
    for block in blocks:
        starts[block.index] = len(script) + 1
        script.append(f"# ---- 代码块 {block.index}（文档第 {block.doc_line} 行起）----")
        script.extend(block.code)
        script.append("")
    script.extend(EPILOGUE)
    return script, starts


def clean_env() -> Dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(CONFIG_PREFIXES)
    }


def run_page(page: Page) -> "subprocess.CompletedProcess[str]":
    script, _ = compose(page.blocks)
    with tempfile.TemporaryDirectory() as tmp:
        script_path = Path(tmp) / "doc_page.py"
        script_path.write_text("\n".join(script) + "\n", encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-X", "faulthandler", str(script_path)],
            cwd=tmp,
            env=clean_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=PAGE_TIMEOUT,
            check=False,
        )


def locate(stderr: str, page: Page) -> str:
    """把回溯里的脚本行号翻译成文档里的代码块与行号"""
    starts = compose(page.blocks)[1]
    notes = []
    for number in re.findall(r'File "[^"]*", line (\d+)', stderr):
        line = int(number)
        hit: Optional[Block] = None
        for block in page.blocks:
            if starts[block.index] <= line < starts[block.index] + len(block.code) + 2:
                hit = block
        if hit is not None:
            note = (
                f"脚本第 {line} 行 = 代码块 {hit.index}，"
                f"文档第 {hit.doc_line + line - starts[hit.index] - 1} 行"
            )
            if note not in notes:
                notes.append(note)
    return "\n".join(notes)


def pages() -> List[Path]:
    found = [README]
    if PUBLIC_DOCS.is_dir():
        found.extend(sorted(path for path in PUBLIC_DOCS.rglob("*.md")))
    return found


@pytest.mark.parametrize("page", pages(), ids=lambda path: str(path.relative_to(ROOT)))
def test_doc_page_examples_run(page: Path) -> None:
    parsed = parse(page)
    if not parsed.blocks:
        pytest.skip("这一页没有可执行的代码块")
    assert not parsed.unexplained, "写了 no-run 的代码块要在第一行写 '# no-run: 原因'"

    result = run_page(parsed)

    # 不能拿 stderr 里有没有 "Traceback" 当信号：任务失败时库会用 exc_info 记一条
    # ERROR 日志，那是预期输出。未捕获的异常只看两处：进程退出码，线程里的异常签名
    where = locate(result.stderr, parsed)
    assert (
        "Exception in thread" not in result.stderr
    ), f"{page.relative_to(ROOT)} 的示例在后台线程里抛了异常\n{result.stderr[-3000:]}"
    assert result.returncode == 0, (
        f"{page.relative_to(ROOT)} 的示例进程以 {result.returncode} 退出\n{where}\n"
        f"--- stderr 末尾 ---\n{result.stderr[-3000:]}\n--- stdout 末尾 ---\n{result.stdout[-2000:]}"
    )


def wrap_checked_pages() -> List[Path]:
    """正文不许硬换行的文件：README、CHANGELOG（嵌进站点）和公开文档页"""
    found = [README, CHANGELOG]
    if PUBLIC_DOCS.is_dir():
        found.extend(sorted(path for path in PUBLIC_DOCS.rglob("*.md")))
    return found


@pytest.mark.parametrize("page", wrap_checked_pages(), ids=lambda path: str(path.relative_to(ROOT)))
def test_prose_is_not_hard_wrapped(page: Path) -> None:
    """段内硬换行会在中文句子里多出空格；一段写在一行里"""
    text = page.read_text(encoding="utf-8")
    wrapped = doc_text.wrapped_lines(text)
    lines = text.splitlines()
    detail = "\n".join(
        f"  第 {number} 行：{lines[number - 1].strip()[:60]}" for number in wrapped[:5]
    )
    assert not wrapped, (
        f"{page.relative_to(ROOT)} 有 {len(wrapped)} 行是上一行的续行。"
        f"把同一段的各行并成一行（中文与英文、代码之间留一个空格）：\n{detail}"
    )


def test_readme_has_substantial_examples() -> None:
    """README 至少演示了几件事，免得代码块被删空后上一条测试形同虚设"""
    blocks = parse(README).blocks
    assert len(blocks) >= 6, f"README 只有 {len(blocks)} 个代码块"
    assert sum(len(block.code) for block in blocks) >= 20


def test_parser_keeps_nested_fences_and_demands_skip_reasons(tmp_path: Path) -> None:
    """解析器自身的守卫：嵌套围栏算内容、非 Python 块不收、no-run 必须写原因"""
    page = tmp_path / "sample.md"
    page.write_text(
        "```python\n"
        "print(1)\n"
        "```\n"
        "```bash\n"
        "pip install x\n"
        "```\n"
        "````python\n"
        "```\n"
        "print(2)\n"
        "```\n"
        "````\n"
        "```python no-run\n"
        "# no-run: 只是示意\n"
        "print(3)\n"
        "```\n"
        "```python no-run\n"
        "print(4)\n"
        "```\n",
        encoding="utf-8",
    )

    parsed = parse(page)

    assert [block.doc_line for block in parsed.blocks] == [2, 8]
    assert parsed.blocks[0].code == ["print(1)"]
    assert parsed.blocks[1].code == ["```", "print(2)", "```"]
    assert parsed.unexplained == [17]
