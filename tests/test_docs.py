"""The Markdown files link to, name and show only what the repository holds.

Five checks run over every tracked Markdown file outside ``bench/fixtures/``:
relative links and their fragments resolve, back-quoted repository paths exist,
fenced code blocks are closed and name a language, their lines fit the page,
and every table row has as many cells as its header.  Nothing here uses the
network: external URLs are left alone.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parent.parent

#: Fence tags that GitHub highlights, plus ``text`` for output that has no language.
LANGUAGES = frozenset(
    {
        "bash",
        "console",
        "diff",
        "go",
        "ini",
        "javascript",
        "json",
        "mermaid",
        "python",
        "rust",
        "sh",
        "text",
        "toml",
        "typescript",
        "yaml",
    }
)

#: Back-quoted paths that no checkout holds, each with the reason it is still right to name it.
RUN_TIME_PATHS = {
    ".siblint/": "the search index that `siblint check` and `siblint index` write; ignored by git",
}

Problem = tuple[int, str]  # line number, what is wrong there


def tracked_files() -> list[str]:
    try:
        listing = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return [name for name in listing.decode().split("\0") if name]


TRACKED = tracked_files()
if not TRACKED:
    pytest.skip("needs a git checkout: the checks run over tracked files", allow_module_level=True)

DOCUMENTS = [
    name for name in TRACKED if name.endswith(".md") and not name.startswith("bench/fixtures/")
]


@dataclass(frozen=True)
class Tree:
    """The tracked files and the directories that hold them."""

    files: frozenset[str]
    dirs: frozenset[str]

    @classmethod
    def of(cls, files: Iterable[str]) -> Tree:
        names = frozenset(files)
        dirs = set()
        for name in names:
            parent = posixpath.dirname(name)
            while parent:
                dirs.add(parent)
                parent = posixpath.dirname(parent)
        return cls(names, frozenset(dirs))

    @property
    def top_dirs(self) -> frozenset[str]:
        return frozenset(name for name in self.dirs if "/" not in name)

    def has(self, path: str) -> bool:
        path = path.rstrip("/")
        return path in ("", ".") or path in self.files or path in self.dirs

    def matches(self, pattern: str) -> bool:
        pattern = pattern.rstrip("/")
        return any(fnmatch.fnmatchcase(name, pattern) for name in (*self.files, *self.dirs))


TREE = Tree.of(TRACKED)

FENCE = re.compile(r"^[ \t>]*(`{3,}|~{3,})(.*)$")
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)((?:(?!\n[ \t]*\n).)+?)(?<!`)\1(?!`)", re.S)
INLINE_LINK = re.compile(r"\]\(\s*(<[^>\n]*>|[^)\s]*)(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)")
REFERENCE = re.compile(r"^ {0,3}\[(?!\^)[^\]\n]+\]:[ \t]*(\S+)", re.M)
HTML_TARGET = re.compile(r"<(?:a|img)\b[^>]*?\b(?:href|src)\s*=\s*[\"']([^\"']*)[\"']", re.I)
HTML_ID = re.compile(r"<[A-Za-z][^>]*?\b(?:id|name)\s*=\s*[\"']([^\"']+)[\"']")
EXTERNAL = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//)")
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$", re.M)
PLACEHOLDER = re.compile(r"<[^>]*>|\{[^}]*\}|\.\.\.")
DELIMITER_ROW = re.compile(r"^\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?$")
TABLE_END = re.compile(r"^(?:>|#{1,6}[ \t]|<!--|[-*+][ \t]|\d+[.)][ \t]|([-*_])(?:[ \t]*\1){2,}$)")
CODE_WIDTH = 88  # GitHub cuts a wider line of a code block off at the edge of the page
JSON_STRING_MEMBER = re.compile(r'^\s*"[^"]+": "(?:[^"\\]|\\.)*",?$')


def line_at(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def split_fences(text: str) -> tuple[str, list[Problem]]:
    """The text with its fenced blocks blanked, and what is wrong with the fences."""
    prose: list[str] = []
    problems: list[Problem] = []
    fence, opened = "", 0
    for number, line in enumerate(text.splitlines(), 1):
        found = FENCE.match(line)
        run, info = (found.group(1), found.group(2).strip()) if found else ("", "")
        if fence:
            if run and run[0] == fence[0] and len(run) >= len(fence) and not info:
                fence = ""
            prose.append("")
        elif run and not (run[0] == "`" and "`" in info):
            fence, opened = run, number
            tag = info.split()[0] if info else ""
            if not tag:
                problems.append((number, "code block opens without a language tag"))
            elif tag.lower() not in LANGUAGES:
                problems.append((number, f"code block tag {tag!r} is not in LANGUAGES"))
            prose.append("")
        else:
            prose.append(line)
    if fence:
        problems.append((opened, "code block is never closed"))
    return "\n".join(prose), problems


def anchor(heading: str) -> str:
    """The fragment GitHub gives a heading, before repeats are numbered."""
    words = []
    for part in re.split(r"(`+[^`]*`+)", heading):
        if part.startswith("`"):
            words.append(part.strip("`"))
            continue
        part = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", part)
        part = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", part)
        part = re.sub(r"<[^>]+>", "", part)
        words.append(re.sub(r"(?<!\w)(_{1,2})(?=\S)(.+?)(?<=\S)\1(?!\w)", r"\2", part))
    text = "".join(words).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(prose: str) -> frozenset[str]:
    """Every fragment that resolves in a document: headings and explicit HTML ids."""
    found = set(HTML_ID.findall(CODE_SPAN.sub("", prose)))
    seen: dict[str, int] = {}
    for heading in HEADING.findall(prose):
        base = anchor(heading)
        repeats = seen.get(base, 0)
        seen[base] = repeats + 1
        found.add(f"{base}-{repeats}" if repeats else base)
    return frozenset(found)


def link_targets(prose: str) -> list[tuple[int, str]]:
    """Line and target of every link, image and reference definition outside code."""
    text = CODE_SPAN.sub(lambda span: re.sub(r"[^\n]", " ", span.group(0)), prose)
    return sorted(
        (line_at(text, found.start(1)), found.group(1).strip("<>"))
        for pattern in (INLINE_LINK, REFERENCE, HTML_TARGET)
        for found in pattern.finditer(text)
    )


def link_problem(
    name: str, target: str, tree: Tree, anchors_of: Callable[[str], frozenset[str]]
) -> str | None:
    if EXTERNAL.match(target):
        return None
    if not target:
        return "link has no target"
    path, _, fragment = target.partition("#")
    path = unquote(path.partition("?")[0])
    if not path:
        dest = name
    elif path.startswith("/"):
        dest = posixpath.normpath(path.lstrip("/"))
    else:
        dest = posixpath.normpath(posixpath.join(posixpath.dirname(name), path))
    if dest.startswith("..") or not tree.has(dest):
        return f"link target {target!r} is not in the repository"
    if fragment and dest.endswith(".md") and unquote(fragment) not in anchors_of(dest):
        return f"link target {target!r}: {dest} has no heading with that anchor"
    return None


def quoted_tokens(prose: str) -> list[tuple[int, str]]:
    """Line and content of every back-quoted span that holds no white space."""
    spans = ((line_at(prose, found.start()), found.group(2)) for found in CODE_SPAN.finditer(prose))
    return [(line, token) for line, token in spans if token and not re.search(r"\s", token)]


def is_run_time_path(token: str) -> bool:
    return any(token.startswith(prefix) for prefix in RUN_TIME_PATHS)


def path_problem(token: str, tree: Tree, folder: str = "") -> str | None:
    """What is wrong with a back-quoted token, if it names a repository path at all.

    A path starts with the name of a top-level directory, or of a directory next
    to the document that quotes it (``folder``), followed by a slash.  A bare
    ``NAME.md`` names a document at the top level or next to that document.  Any
    other top-level file name is a path too, and exists by definition.
    """
    if is_run_time_path(token):
        return None
    path = re.split(r"[:#]", token, maxsplit=1)[0]
    if "/" in path:
        first = path.split("/", 1)[0]
        bases = [base for base in {"", folder} if posixpath.join(base, first) in tree.dirs]
    else:
        bases = ["", folder] if path.endswith(".md") else []
    pattern = PLACEHOLDER.sub("*", path)
    look_up = tree.matches if pattern != path or re.search(r"[*?\[]", path) else tree.has
    if not bases or any(look_up(posixpath.join(base, pattern)) for base in bases):
        return None
    return f"`{token}` is not a path in the repository"


def cells(row: str) -> int:
    row = row.strip()
    row = row[1:] if row.startswith("|") else row
    row = row[:-1] if row.endswith("|") and not row.endswith("\\|") else row
    return len(re.split(r"(?<!\\)\|", row))


def table_problems(prose: str) -> list[Problem]:
    """Rows whose cell count differs from their header's; pipes in code spans count."""
    problems: list[Problem] = []
    lines = [line.strip() for line in prose.split("\n")]
    width = 0  # cells in the header of the table the current line belongs to
    for index, line in enumerate(lines):
        if width and (not line or TABLE_END.match(line)):
            width = 0
        if width:
            if cells(line) != width:
                problems.append((index + 1, f"table row has {cells(line)} cells, header {width}"))
        elif index and "|" in line and "|" in lines[index - 1] and DELIMITER_ROW.match(line):
            width = cells(lines[index - 1])
            if cells(line) != width:
                found = f"header has {width} cells, the row under it {cells(line)}"
                problems.append((index, f"table does not render: {found}"))
    return problems


def wide_code_lines(text: str) -> list[Problem]:
    """The lines of fenced blocks that are wider than the page.

    Two kinds of line are let through: the source of a mermaid diagram, which is
    drawn and not shown, and a JSON member whose value is one string, which has
    no place where it could be broken.
    """
    problems: list[Problem] = []
    fence, tag = "", ""
    for number, line in enumerate(text.splitlines(), 1):
        found = FENCE.match(line)
        run, info = (found.group(1), found.group(2).strip()) if found else ("", "")
        if fence:
            if run and run[0] == fence[0] and len(run) >= len(fence) and not info:
                fence = ""
            elif len(line) > CODE_WIDTH and not (
                tag == "mermaid" or (tag == "json" and JSON_STRING_MEMBER.match(line))
            ):
                problems.append((number, f"code block line is {len(line)} characters wide"))
        elif run and not (run[0] == "`" and "`" in info):
            fence, tag = run, (info.split()[0].lower() if info else "")
    return problems


@cache
def prose_of(name: str) -> tuple[str, tuple[Problem, ...]]:
    prose, problems = split_fences((ROOT / name).read_text(encoding="utf-8"))
    return prose, tuple(problems)


@cache
def anchors_of(name: str) -> frozenset[str]:
    return anchors(prose_of(name)[0])


def report(name: str, problems: Iterable[Problem]) -> None:
    found = [f"{name}:{line}: {message}" for line, message in sorted(problems)]
    if found:
        pytest.fail("\n".join(found), pytrace=False)


@pytest.mark.parametrize("name", DOCUMENTS)
def test_links_resolve(name: str) -> None:
    """Relative links and images point at tracked files, fragments at headings."""
    checked = (
        (line, link_problem(name, target, TREE, anchors_of))
        for line, target in link_targets(prose_of(name)[0])
    )
    report(name, [(line, problem) for line, problem in checked if problem])


@pytest.mark.parametrize("name", DOCUMENTS)
def test_quoted_paths_exist(name: str) -> None:
    """A back-quoted repository path is a tracked file or directory, or a glob of some."""
    folder = posixpath.dirname(name)
    checked = (
        (line, path_problem(token, TREE, folder))
        for line, token in quoted_tokens(prose_of(name)[0])
    )
    report(name, [(line, problem) for line, problem in checked if problem])


@pytest.mark.parametrize("name", DOCUMENTS)
def test_code_blocks_are_closed_and_tagged(name: str) -> None:
    report(name, prose_of(name)[1])


@pytest.mark.parametrize("name", DOCUMENTS)
def test_table_rows_match_their_header(name: str) -> None:
    report(name, table_problems(prose_of(name)[0]))


@pytest.mark.parametrize("name", DOCUMENTS)
def test_code_blocks_fit_the_page(name: str) -> None:
    """In the GitHub view a code block does not wrap; what is wider is cut off."""
    report(name, wide_code_lines((ROOT / name).read_text(encoding="utf-8")))


def test_run_time_paths_are_still_named() -> None:
    """An entry of RUN_TIME_PATHS that no document uses any more should go."""
    named = {token for name in DOCUMENTS for _, token in quoted_tokens(prose_of(name)[0])}
    for prefix in RUN_TIME_PATHS:
        assert any(token.startswith(prefix) for token in named), prefix
        assert not TREE.has(prefix), f"{prefix} is tracked now"


def test_anchors_follow_the_github_rules() -> None:
    prose = "\n".join(
        [
            "# Exit codes",
            "## `siblint check`: what it reports",
            "## Schema 1.0 (stable)",
            "### Fit & sweep",
            "### snake_case and kebab-case",
            "## The [design notes](docs/DESIGN.md) ##",
            "## Exit codes",
            "## Exit codes",
            '<a id="pinned"></a>',
            "#not-a-heading",
        ]
    )
    assert anchors(prose) == {
        "exit-codes",
        "siblint-check-what-it-reports",
        "schema-10-stable",
        "fit--sweep",
        "snake_case-and-kebab-case",
        "the-design-notes",
        "exit-codes-1",
        "exit-codes-2",
        "pinned",
    }


def test_each_check_names_the_line_of_the_error() -> None:
    tree = Tree.of(["README.md", "docs/GUIDE.md", "docs/img/flow.svg", "src/pkg/mod.py"])
    guide = "\n".join(
        [
            "# Guide",  # 1
            "See [the code](../src/pkg/mod.py), [setup](#set-up) and [home](../README.md#guide).",
            "![flow](img/flow.svg) and [gone](img/gone.svg), not `[code](nowhere.md)`.",  # 3
            '<img src="img/missing.png" alt="missing">',  # 4
            "`src/pkg/mod.py:12`, `src/pkg/*.py`, `src/<name>/mod.py`, `README.md`, `a/b.py`.",
            "`src/pkg/old.py`, `docs/*.rst`, `img/gone.svg` and `OLD.md` are gone.",  # 6
            "`img/flow.svg`, `GUIDE.md`, `.siblint/index.sqlite` and `v1.0/notes` are fine.",
            "| a | b |",  # 8
            "|---|---|",
            "| 1 | 2 |",
            "| 1 | `x|y` | 3 |",  # 11
            "| 1 | x\\|y |",
            "trailing prose",  # 13
            "",
            "```python",  # 15
            "[not a link](nowhere.md) `src/pkg/none.py` | a | b |",
            "```",
            "```",  # 18
            "plain",
            "```",
            "~~~sh",  # 21
        ]
    )
    prose, fences = split_fences(guide)
    headings = {"docs/GUIDE.md": anchors(prose), "README.md": anchors("# siblint")}
    links = [
        (line, problem)
        for line, target in link_targets(prose)
        if (problem := link_problem("docs/GUIDE.md", target, tree, headings.__getitem__))
    ]
    assert [line for line, _ in links] == [2, 2, 3, 4]
    assert "'#set-up'" in links[0][1]
    assert "'../README.md#guide'" in links[1][1]
    assert "'img/gone.svg'" in links[2][1]
    paths = [token for _, token in quoted_tokens(prose) if path_problem(token, tree, "docs")]
    assert paths == ["src/pkg/old.py", "docs/*.rst", "img/gone.svg", "OLD.md"]
    assert {line for line, token in quoted_tokens(prose) if token in paths} == {6}
    assert [line for line, _ in table_problems(prose)] == [11, 13]
    assert fences == [
        (18, "code block opens without a language tag"),
        (21, "code block is never closed"),
    ]


def test_wide_code_lines_are_found_and_the_two_exemptions_hold() -> None:
    wide = "x" * (CODE_WIDTH + 1)
    text = "\n".join(
        [
            wide,  # 1: prose wraps
            "```text",
            "x" * CODE_WIDTH,
            wide,  # 4
            "```",
            "```mermaid",
            wide,
            "```",
            "```json",
            f'  "message": "{wide}",',
            f'  "list": ["{wide}"]',  # 11
            "```",
        ]
    )
    assert [line for line, _ in wide_code_lines(text)] == [4, 11]
