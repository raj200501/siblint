from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import siblint
from conftest import RepoFactory, edit, git
from siblint import Candidate, Config
from siblint.api import BASELINE_FILE, write_baseline

PY = {
    "store.py": (
        "def drop(d, k):\n    del d[k]\n\n\n"
        "def evict(cache, key):\n    del cache[key]\n\n\n"
        "def clear(cache):\n    cache.clear()\n"
    ),
    "pkg/other.py": "def forget(seen, name):\n    del seen[name]\n",
}


def _fix_py(repo: Path) -> None:
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")


def test_check_working_tree_against_head(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    cands = siblint.check(repo)
    assert [(c.location.path, c.location.start_line) for c in cands] == [
        ("store.py", 6),
        ("pkg/other.py", 2),
    ]
    first = cands[0]
    assert first.analysis == "pattern"
    assert first.id.startswith("SIB-")
    assert len(first.id) == 16
    assert first.snippet == "del cache[key]"
    assert first.patch is not None
    assert "-    del cache[key]" in first.patch
    assert "+    cache.pop(key, None)" in first.patch
    assert {b.hole: (b.seed, b.site) for b in first.bindings} == {
        "$1": ("d", "cache"),
        "$2": ("k", "key"),
    }
    assert 0.0 < cands[1].confidence <= first.confidence <= 1.0
    assert first.seed.path == "store.py"
    assert first.seed.start_line == 2
    assert first.seed.pattern == "del $1[$2]"


def test_clean_diff_has_no_candidates(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    edit(repo, "store.py", "cache.clear()", "cache.clear()  # same")
    assert siblint.check(repo) == []
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")
    edit(repo, "store.py", "del cache[key]", "cache.pop(key, None)")
    edit(repo, "pkg/other.py", "del seen[name]", "seen.pop(name, None)")
    assert siblint.check(repo) == []


def test_patch_input_applied_or_not(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    patch = git(repo, "diff")
    applied = siblint.check(repo, patch)
    git(repo, "checkout", "--", ".")
    unapplied = siblint.check(repo, patch)
    assert [c.id for c in applied] == [c.id for c in unapplied]
    assert len(applied) == 2
    patch_file = repo.parent / "fix.patch"
    patch_file.write_text(patch)
    assert [c.id for c in siblint.check(repo, patch_file)] == [c.id for c in applied]


def test_ids_are_stable_across_unrelated_edits(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    before = {c.id for c in siblint.check(repo)}
    edit(repo, "store.py", "def clear(cache):", "# a comment\n\n\ndef clear(cache):")
    edit(repo, "pkg/other.py", "def forget", "X = 1\n\n\ndef forget")
    git(repo, "add", "pkg/other.py")
    assert {c.id for c in siblint.check(repo)} == before


CASES = [
    (
        "a.js",
        "async function a() {\n  const r = load(1);\n  return r;\n}\n\n"
        "async function b() {\n  const q = load(2);\n  return q;\n}\n",
        ("const r = load(1);", "const r = await load(1);"),
        "+  const q = await load(2);",
    ),
    (
        "a.ts",
        "export function a(x: Item): number {\n  return x.size - 1;\n}\n\n"
        "export function b(y: Item): number {\n  return y.size - 1;\n}\n",
        ("return x.size - 1;", "return Math.max(0, x.size - 1);"),
        "+  return Math.max(0, y.size - 1);",
    ),
    (
        "a.go",
        "package p\n\nfunc a(x int) int {\n\tif x < 0 {\n\t\treturn 0\n\t}\n\treturn x\n}\n\n"
        "func b(y int) int {\n\tif y < 0 {\n\t\treturn 0\n\t}\n\treturn y\n}\n",
        ("if x < 0 {", "if x <= 0 {"),
        "+\tif y <= 0 {",
    ),
    (
        "a.rs",
        "fn a(v: &Vec<u8>) -> usize {\n    v.len() - 1\n}\n\n"
        "fn b(w: &Vec<u8>) -> usize {\n    w.len() - 1\n}\n",
        ("v.len() - 1", "v.len().saturating_sub(1)"),
        "+    w.len().saturating_sub(1)",
    ),
]


@pytest.mark.parametrize(("name", "content", "change", "expected"), CASES)
def test_each_language_end_to_end(make_repo, name, content, change, expected) -> None:  # type: ignore[no-untyped-def]
    repo = make_repo({name: content})
    edit(repo, name, *change)
    cands = siblint.check(repo)
    assert len(cands) == 1
    assert cands[0].patch is not None
    assert expected in cands[0].patch


def test_suppression_comment_and_baseline(make_repo: RepoFactory) -> None:
    files = dict(PY)
    files["store.py"] = files["store.py"].replace(
        "    del cache[key]", "    del cache[key]  # siblint: ignore"
    )
    repo = make_repo(files)
    _fix_py(repo)
    cands = siblint.check(repo)
    assert [c.location.path for c in cands] == ["pkg/other.py"]
    write_baseline(repo / BASELINE_FILE, cands)
    assert siblint.check(repo) == []
    assert json.loads((repo / BASELINE_FILE).read_text())["ignored"] == [cands[0].id]


def test_suppression_on_previous_line_and_by_id(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    target = next(c for c in siblint.check(repo) if c.location.path == "pkg/other.py")
    edit(repo, "pkg/other.py", "    del seen", f"    # siblint: ignore[{target.id}]\n    del seen")
    git(repo, "add", "pkg/other.py")
    git(repo, "commit", "-q", "-m", "suppress")
    _ = siblint.check(repo)
    assert [c.location.path for c in siblint.check(repo)] == ["store.py"]


def test_thresholds_and_limits(make_repo: RepoFactory) -> None:
    repo = make_repo(PY)
    _fix_py(repo)
    assert len(siblint.check(repo, config=Config(max_candidates=1))) == 1
    assert siblint.check(repo, config=Config(min_confidence=1.01)) == []


def test_report_statistics_and_skips(make_repo: RepoFactory) -> None:
    files = dict(PY)
    files["blob.py"] = "x = 1\n"
    repo = make_repo(files)
    _fix_py(repo)
    (repo / "new_file.py").write_text("y = 2\n")
    (repo / "blob.py").write_bytes(b"x = 1\0\0\n")
    git(repo, "add", "-A")
    report = siblint.run(repo)
    assert report.stats["edits"] == 1.0
    assert report.stats["files"] >= 2.0
    assert {(s.path, s.reason) for s in report.skipped} >= {("new_file.py", "added")}
    assert len(report.candidates) == 2


def test_enumeration_parity(make_repo: RepoFactory) -> None:
    repo = make_repo(
        {
            "codec.py": (
                "def encode(kind, v):\n"
                "    if kind == 'int':\n        return str(v)\n"
                "    elif kind == 'bool':\n        return 'y' if v else 'n'\n"
                "    elif kind == 'str':\n        return v\n"
                "    raise ValueError(kind)\n\n\n"
                "def decode(kind, s):\n"
                "    if kind == 'int':\n        return int(s)\n"
                "    elif kind == 'bool':\n        return s == 'y'\n"
                "    elif kind == 'str':\n        return s\n"
                "    raise ValueError(kind)\n\n\n"
                "SIZES = {'int': 8, 'bool': 1, 'str': 0}\n"
                "COLORS = {'red': 1, 'green': 2}\n"
            )
        }
    )
    edit(
        repo,
        "codec.py",
        "    elif kind == 'str':\n        return v\n",
        "    elif kind == 'str':\n        return v\n"
        "    elif kind == 'float':\n        return repr(v)\n",
    )
    cands = [c for c in siblint.check(repo) if c.analysis == "parity"]
    assert [(c.location.start_line, c.patch) for c in cands] == [(14, None), (23, None)]
    assert all("`float`" in c.message for c in cands)
    assert all(c.id.startswith("SIB-") for c in cands)
    assert siblint.check(repo, config=Config(parity=False)) == [] or all(
        c.analysis == "pattern" for c in siblint.check(repo, config=Config(parity=False))
    )


def test_candidate_id_follows_the_documented_recipe(make_repo: RepoFactory) -> None:
    """docs/SCHEMA.md, "Stable ids": recompute the id from the report alone."""
    files = dict(PY)
    files["store.py"] += "\n\ndef evict_again(cache, key):\n    del cache[key]\n"
    repo = make_repo(files)
    _fix_py(repo)
    cands = siblint.check(repo)
    assert len(cands) == 3
    ordinals: dict[tuple[str, str, str], int] = {}
    for c in sorted(cands, key=lambda c: (c.location.path, c.location.start_byte)):
        collapsed = " ".join(c.snippet.split())
        key = (c.seed.pattern_id, c.location.path, collapsed)
        ordinal = ordinals.get(key, 0)
        ordinals[key] = ordinal + 1
        digest = hashlib.sha256()
        for part in (c.analysis, c.seed.pattern_id, c.location.path, collapsed, str(ordinal)):
            digest.update(part.encode() + b"\0")
        assert c.id == "SIB-" + digest.hexdigest()[:12]
    # two textually identical sites in one file still get distinct ids
    assert len({c.id for c in cands}) == 3


def test_insert_pattern_meets_an_empty_container(make_repo: RepoFactory) -> None:
    """An insertion can match a parent with no children at all, e.g. ``g()``.

    Such a site has no anchor node to report; the parent itself is the site.
    """
    repo = make_repo(
        {
            "calls.py": (
                "def a(log, x):\n    log.send(x)\n\n\n"
                "def b(log, y):\n    log.send(y)\n\n\n"
                "def c(log):\n    log.send()\n"
            )
        }
    )
    edit(repo, "calls.py", "log.send(x)", "log.send(x, flush=True)")
    for config in (Config(), Config(transplant_filter=False)):
        cands = siblint.check(repo, config=config)
        assert ("calls.py", 6) in [(c.location.path, c.location.start_line) for c in cands]
        for cand in cands:
            assert 1 <= cand.location.start_line <= cand.location.end_line <= 10


PRICING = """\
def tax(order):
    return round(order.subtotal * TAX_RATE, 2)


def total(order):
    return round(order.subtotal * (1 + TAX_RATE) + shipping(order), 2)


def discount(order, percent):
    return round(order.subtotal * percent / 100, 2)


def progress(done, planned):
    return round(done / planned, 3)


def points(order):
    return round(order.subtotal / 10)
"""


def _patched(cands: list[Candidate]) -> dict[int, list[str]]:
    """Added lines of every candidate's patch, by the line the candidate starts on."""
    out: dict[int, list[str]] = {}
    for c in cands:
        assert c.patch is not None
        added = [
            line[1:].strip()
            for line in c.patch.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        out.setdefault(c.location.start_line, []).extend(added)
    return out


def test_a_two_part_edit_is_transplanted_whole(make_repo: RepoFactory) -> None:
    """``round(x, 2)`` -> ``money(x)`` renames the callee and drops an argument.

    A site that needs the change needs both halves; a patch that renames the
    callee and keeps the argument, or the reverse, is not the seed's edit.
    """
    repo = make_repo({"pricing.py": PRICING})
    edit(
        repo,
        "pricing.py",
        "round(order.subtotal * TAX_RATE, 2)",
        "money(order.subtotal * TAX_RATE)",
    )
    whole = [c for c in siblint.check(repo) if c.features["partial"] == 0.0]
    # ``round(done / planned, 3)`` and ``round(x)`` are not the code that was fixed.
    assert _patched(whole) == {
        6: ["return money(order.subtotal * (1 + TAX_RATE) + shipping(order))"],
        10: ["return money(order.subtotal * percent / 100)"],
    }


def test_parts_of_an_edit_are_still_searched_but_rank_below_the_whole(
    make_repo: RepoFactory,
) -> None:
    repo = make_repo({"pricing.py": PRICING})
    edit(
        repo,
        "pricing.py",
        "round(order.subtotal * TAX_RATE, 2)",
        "money(order.subtotal * TAX_RATE)",
    )
    cands = siblint.check(repo)
    whole = [c for c in cands if c.features["partial"] == 0.0]
    parts = [c for c in cands if c.features["partial"] == 1.0]
    assert sorted(c.location.start_line for c in whole) == [6, 10]
    assert parts, "the renamed callee alone still matches round(done / planned, 3)"
    # No part is reported where the whole edit applies.
    assert not {c.location.start_line for c in parts} & {6, 10}
    assert max(c.confidence for c in parts) < min(c.confidence for c in whole)
    # Without coalescing every site gets the halves, as separate candidates.
    fine = siblint.check(repo, config=Config(coalesce=False))
    assert all("partial" not in c.features or c.features["partial"] == 0.0 for c in fine)
    assert len([c for c in fine if c.location.start_line == 6]) == 2


NOTIFY = """\
SUBJECTS = {
    Status.PENDING: "We received your order",
    Status.PAID: "Payment confirmed",
    Status.SHIPPED: "Your order is on its way",
    Status.CANCELLED: "Your order was cancelled",
}

BADGE_COLORS = {
    Status.PENDING: "grey",
    Status.PAID: "blue",
    Status.SHIPPED: "green",
    Status.CANCELLED: "red",
}
"""


def test_an_appended_element_gives_one_candidate_per_container(make_repo: RepoFactory) -> None:
    """A new last entry of one mapping is missing from the parallel mapping once, not
    once after each of its entries."""
    repo = make_repo({"notify.py": NOTIFY})
    edit(
        repo,
        "notify.py",
        '    Status.CANCELLED: "Your order was cancelled",\n',
        '    Status.CANCELLED: "Your order was cancelled",\n'
        '    Status.REFUNDED: "Your refund is on its way",\n',
    )
    without_parity = siblint.check(repo, config=Config(parity=False))
    assert [(c.analysis, c.location.start_line) for c in without_parity] == [("pattern", 13)]
    # With the parity analysis on, it speaks for the container: it names the
    # missing key and does not invent a value for it.
    both = siblint.check(repo)
    assert [(c.analysis, c.location.start_line) for c in both] == [("parity", 9)]
    assert both[0].patch is None


def test_the_seeds_own_site_is_not_counted_as_a_match(make_repo: RepoFactory) -> None:
    """``check --patch`` on the tree before the change and ``check`` on the tree
    after it see the same diff.  The seed's own site is in the first tree
    only, and used to be counted there as one more match of the pattern, which
    gave every candidate a lower confidence before the patch was applied.

    The two modes still analyse two different trees, and next to the seed they
    can differ in other ways (docs/DESIGN.md, section 8); this case has none
    of those."""
    seed = "def drop(d, k):\n    del d[k]\n"
    sibling = "def evict(cache, key):\n    del cache[key]\n"
    repo = make_repo({"store.py": seed + "\n\n" + sibling, "pkg/other.py": sibling})
    edit(repo, "store.py", "del d[k]", "d.pop(k, None)")
    after = siblint.run(repo)
    patch = git(repo, "diff", "HEAD")
    git(repo, "checkout", "-q", "--", "store.py")
    before = siblint.run(repo, patch)

    def summary(report: siblint.Report) -> list[tuple[str, str, int, float, float]]:
        return [
            (
                c.id,
                c.location.path,
                c.location.start_line,
                round(c.confidence, 9),
                c.features["log_matches"],
            )
            for c in report.candidates
        ]

    assert len(after.candidates) == 2
    assert summary(before) == summary(after)
    assert before.candidates[0].patch == after.candidates[0].patch


def test_hand_set_weights_score_as_before_the_fit(make_repo: RepoFactory) -> None:
    """``Config(hand_set_weights=True)`` is the benchmark's point of comparison
    for the fitted model: the same candidates and features, scored with the
    coefficients siblint had before any fit, parity candidates unscaled."""
    from siblint.api import HAND_SET_WEIGHTS, score

    statuses = (
        'ACTIVE = "active"\nCLOSED = "closed"\n\n'
        'LABELS = {\n    ACTIVE: "Active",\n    CLOSED: "Closed",\n}\n\n'
        'COLOURS = {\n    ACTIVE: "green",\n    CLOSED: "grey",\n}\n'
    )
    repo = make_repo({**PY, "statuses.py": statuses})
    _fix_py(repo)
    edit(repo, "statuses.py", 'CLOSED = "closed"\n', 'CLOSED = "closed"\nPAUSED = "paused"\n')
    edit(
        repo,
        "statuses.py",
        '    CLOSED: "Closed",\n',
        '    CLOSED: "Closed",\n    PAUSED: "Paused",\n',
    )

    fitted = siblint.run(repo).candidates
    hand_set = siblint.run(repo, config=Config(hand_set_weights=True)).candidates
    assert {c.analysis for c in hand_set} == {"pattern", "parity"}
    assert sorted(c.id for c in hand_set) == sorted(c.id for c in fitted)
    by_id = {c.id: c for c in fitted}
    for cand in hand_set:
        assert cand.features == by_id[cand.id].features
        if cand.analysis == "pattern":
            assert cand.confidence == pytest.approx(score(cand.features, HAND_SET_WEIGHTS))
            assert by_id[cand.id].confidence == pytest.approx(score(cand.features))
        else:
            assert cand.confidence == cand.features["score"]
            assert by_id[cand.id].confidence < cand.confidence
    # The two models disagree, or the comparison would show nothing.
    assert any(
        abs(c.confidence - by_id[c.id].confidence) > 0.01
        for c in hand_set
        if c.analysis == "pattern"
    )


def test_parts_stay_hidden_where_the_whole_matches_code_the_diff_touched(
    make_repo: RepoFactory,
) -> None:
    """The diff rewrote one call and touched a line inside a second one.  The
    whole edit matches the second call, which is not reported because the diff
    was there; its parts must not be reported in its place on the lines of that
    call the diff left alone."""
    repo = make_repo(
        {
            "m.py": (
                "def a(x, y):\n    return foo(x, y)\n\n\n"
                "def b(p, q, y):\n    return foo(\n        p,\n        y,\n    )\n"
            )
        }
    )
    edit(repo, "m.py", "    return foo(x, y)\n", "    return bar(x)\n")
    edit(repo, "m.py", "        p,\n", "        q,\n")
    rewrite = [c for c in siblint.check(repo) if c.seed.before in ("foo", "y")]
    assert [(c.location.start_line, c.snippet) for c in rewrite] == []


def test_a_directory_inside_the_repository_limits_the_check_to_itself(
    make_repo: RepoFactory,
) -> None:
    """What the README says about ``--repo DIR`` for a directory in a work tree:
    only that directory is searched, and paths and ids are relative to it."""
    repo = make_repo(
        {
            "pkg/store.py": (
                "def drop(d, k):\n    del d[k]\n\n\ndef evict(cache, key):\n    del cache[key]\n"
            ),
            "pkg/sub/more.py": "def forget(seen, name):\n    del seen[name]\n",
            "other/x.py": "def purge(items, ident):\n    del items[ident]\n",
        }
    )
    edit(repo, "pkg/store.py", "del d[k]", "d.pop(k, None)")
    whole = siblint.check(repo)
    assert sorted(c.location.path for c in whole) == [
        "other/x.py",
        "pkg/store.py",
        "pkg/sub/more.py",
    ]
    part = siblint.check(repo / "pkg")
    assert sorted(c.location.path for c in part) == ["store.py", "sub/more.py"]
    assert not {c.id for c in part} & {c.id for c in whole}
    # A change outside the directory is not read from there.
    assert siblint.check(repo / "other") == []
    # The paths of a patch are relative to the directory too.
    patch = git(repo / "pkg", "diff", "--relative")
    assert [c.id for c in siblint.check(repo / "pkg", patch)] == [c.id for c in part]


def test_a_path_that_does_not_exist_is_not_taken_for_an_empty_diff(
    make_repo: RepoFactory,
) -> None:
    """``diff`` may be diff text or a path.  A mistyped path is one line of
    text, which used to parse as a diff without changes."""
    repo = make_repo(PY)
    with pytest.raises(siblint.PatchError, match="neither a unified diff nor the path"):
        siblint.check(repo, "no-such-file.patch")
    assert siblint.check(repo, "") == []
