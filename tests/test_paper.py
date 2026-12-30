"""``docs/PAPER.md`` shows the tables of the README and names only what exists."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
# Decoded from the bytes on disk, so that a changed line ending is a difference.
PAPER = (DOCS / "PAPER.md").read_bytes().decode("utf-8")
README = (ROOT / "README.md").read_bytes().decode("utf-8")

HEADINGS = (
    "## Abstract",
    "## 1 Problem",
    "## 2 Method",
    "### 2.1 Parsing and language adapters",
    "### 2.2 Edit script and coalescing",
    "### 2.3 Generalization: one pattern from one example",
    "### 2.4 Index and exact matching",
    "### 2.5 Transplant and the re-parse filter",
    "### 2.6 Enumeration parity",
    "### 2.7 Ranking and the fitted confidence model",
    "### 2.8 Noise control",
    "## 3 Evaluation",
    "### 3.1 Corpus",
    "### 3.2 Benchmark A: multi-site fixes",
    "### 3.3 Benchmark B: follow-up fixes",
    "### 3.4 Baselines",
    "### 3.5 Ablations",
    "### 3.6 Calibration",
    "### 3.7 Performance",
    "## 4 Limitations and threats to validity",
    "## 5 Related work",
    "## References",
)
# The tables the evaluation section cannot do without.
REQUIRED_TABLES = {
    "environment",
    "benchmark-a",
    "benchmark-a-threshold",
    "benchmark-b",
    "benchmark-b-threshold",
    "calibration-summary",
    "calibration-reliability",
    "perf-index",
    "perf-check",
}


def marked_blocks(text: str, tag: str) -> dict[str, str]:
    """The text between ``<!-- tag:NAME -->`` and ``<!-- /tag:NAME -->``, by name."""
    pattern = re.compile(
        rf"<!-- {tag}:(?P<name>[a-z0-9-]+) -->\n(?P<body>.*?)<!-- /{tag}:(?P=name) -->",
        re.DOTALL,
    )
    found: dict[str, str] = {}
    for match in pattern.finditer(text):
        assert match["name"] not in found, f"block {match['name']!r} occurs twice"
        found[match["name"]] = match["body"]
    return found


def test_tables_are_copies_of_the_readme_blocks() -> None:
    """Each ``from-readme`` block is, byte for byte, the README block of that name."""
    copies = marked_blocks(PAPER, "from-readme")
    generated = marked_blocks(README, "generated")
    opened = re.findall(r"<!-- from-readme:([a-z0-9-]+) -->", PAPER)
    closed = re.findall(r"<!-- /from-readme:([a-z0-9-]+) -->", PAPER)
    assert opened == closed == list(copies), "a from-readme marker has no partner"
    assert set(copies) >= REQUIRED_TABLES
    for name, body in copies.items():
        assert name in generated, f"README.md has no generated block {name!r}"
        assert body.encode() == generated[name].encode(), (
            f"docs/PAPER.md: copy the block {name!r} again from README.md"
        )


def test_every_table_is_a_copied_block() -> None:
    """No table is typed in by hand: outside the copies there is no table row."""
    outside = PAPER
    for body in marked_blocks(PAPER, "from-readme").values():
        outside = outside.replace(body, "")
    rows = [line for line in outside.splitlines() if line.lstrip().startswith("|")]
    assert rows == []


def test_sections_are_all_there_and_in_order() -> None:
    lines = PAPER.splitlines()
    assert lines[0].startswith("# siblint")
    headings = [line for line in lines if re.match(r"#{1,6} ", line)]
    assert headings[1:] == list(HEADINGS)


def test_relative_links_resolve() -> None:
    links = re.findall(r"\]\(((?!https?://|#)[^)\s]+)\)", PAPER)
    assert links, "the report is expected to link its sources"
    for link in links:
        target = link.split("#", 1)[0]
        assert (DOCS / target).exists(), link
    for path in sorted(set(re.findall(r"`((?:src|docs|bench|examples|tests)/[\w./-]+)`", PAPER))):
        assert (ROOT / path).exists(), path


def test_citations_and_references_agree() -> None:
    body, _, references = PAPER.partition("\n## References\n")
    listed = [int(number) for number in re.findall(r"^(\d+)\. ", references, re.MULTILINE)]
    assert listed == list(range(1, len(listed) + 1))
    cited = {int(number) for number in re.findall(r"\[(\d+)\]", body)}
    assert cited == set(listed)
