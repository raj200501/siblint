from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from conftest import RepoFactory, edit, git
from siblint.diffio import (
    GitError,
    PatchError,
    apply_patch,
    changed_line_ranges,
    changes_from_git,
    changes_from_patch,
    parse_unified_diff,
    unified_diff,
)

GIT_DIFF = """\
diff --git a/pkg/mod.py b/pkg/mod.py
index 4f0fcba..182d3c8 100644
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -1,5 +1,5 @@
 def parse(buf, n):
-    head = buf[:n]
+    head = buf[:n + 1]
     return head


@@ -10,3 +10,4 @@ def other():
     a = 1
     b = 2
     c = 3
+    d = 4
"""


def test_parse_git_diff() -> None:
    (patch,) = parse_unified_diff(GIT_DIFF)
    assert (patch.old_path, patch.new_path) == ("pkg/mod.py", "pkg/mod.py")
    assert not patch.is_binary
    assert not patch.is_rename
    first, second = patch.hunks
    assert (first.old_start, first.old_count, first.new_start, first.new_count) == (1, 5, 1, 5)
    assert first.lines[1] == b"-    head = buf[:n]"
    assert first.lines[2] == b"+    head = buf[:n + 1]"
    assert (second.old_start, second.old_count, second.new_start, second.new_count) == (
        10,
        3,
        10,
        4,
    )
    assert parse_unified_diff(GIT_DIFF.encode()) == [patch]


def test_parse_plain_diff_with_timestamps() -> None:
    text = (
        "--- old/x.py\t2024-01-01 10:00:00.000000000 +0000\n"
        "+++ new/x.py\t2024-01-02 10:00:00.000000000 +0000\n"
        "@@ -1 +1 @@\n-a = 1\n+a = 2\n"
    )
    (patch,) = parse_unified_diff(text)
    assert (patch.old_path, patch.new_path) == ("old/x.py", "new/x.py")
    assert patch.hunks[0].old_count == 1


def test_parse_added_deleted_renamed_binary() -> None:
    text = (
        "diff --git a/new.py b/new.py\nnew file mode 100644\nindex 0000000..e69de29\n"
        "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x = 1\n"
        "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\nindex e69de29..0000000\n"
        "--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
        "diff --git a/old name.py b/new name.py\nsimilarity index 90%\n"
        "rename from old name.py\nrename to new name.py\n"
        "--- a/old name.py\n+++ b/new name.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
        "diff --git a/logo.png b/logo.png\nindex 1111111..2222222 100644\n"
        "Binary files a/logo.png and b/logo.png differ\n"
    )
    added, deleted, renamed, binary = parse_unified_diff(text)
    assert (added.old_path, added.new_path) == (None, "new.py")
    assert (deleted.old_path, deleted.new_path) == ("gone.py", None)
    assert (renamed.old_path, renamed.new_path) == ("old name.py", "new name.py")
    assert renamed.is_rename
    assert binary.is_binary
    assert binary.new_path == "logo.png"


def test_parse_quoted_path_and_preamble() -> None:
    text = (
        "From 1234 Mon Sep 17 00:00:00 2001\nSubject: [PATCH] fix\n\n---\n x | 2 +-\n\n"
        'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n'
        '--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n'
        "@@ -1 +1 @@\n-a\n+b\n-- \n2.40.0\n"
    )
    (patch,) = parse_unified_diff(text)
    assert patch.new_path == "caf\u00e9.py"


def test_parse_keeps_removed_line_that_looks_like_a_header() -> None:
    text = "--- a/x.sql\n+++ b/x.sql\n@@ -1,2 +1 @@\n--- drop this comment\n select 1;\n"
    (patch,) = parse_unified_diff(text)
    assert patch.hunks[0].lines == (b"--- drop this comment", b" select 1;")


def test_parse_rejects_truncated_hunk() -> None:
    with pytest.raises(PatchError):
        parse_unified_diff("--- a/x\n+++ b/x\n@@ -1,3 +1,3 @@\n a\n-b\n")


def test_apply_forward_and_reverse() -> None:
    before = b"".join(b"line %d\n" % i for i in range(1, 13))
    after = before.replace(b"line 2\n", b"line two\n").replace(b"line 12\n", b"line 12\nline 13\n")
    (patch,) = parse_unified_diff(unified_diff("f.txt", before, after))
    assert apply_patch(before, patch) == after
    assert apply_patch(after, patch, reverse=True) == before
    with pytest.raises(PatchError):
        apply_patch(after, patch)


def test_apply_with_offset_like_patch1() -> None:
    before = b"a\nb\nc\nd\ne\n"
    after = b"a\nb\nC\nd\ne\n"
    (patch,) = parse_unified_diff(unified_diff("f", before, after, context=1))
    shifted = b"new1\nnew2\nnew3\n" + before
    assert apply_patch(shifted, patch) == b"new1\nnew2\nnew3\n" + after


def test_apply_lf_patch_to_crlf_file_keeps_crlf() -> None:
    before = b"a\nb\nc\n"
    after = b"a\nB\nB2\nc\n"
    (patch,) = parse_unified_diff(unified_diff("f", before, after))
    crlf = before.replace(b"\n", b"\r\n")
    assert apply_patch(crlf, patch) == after.replace(b"\n", b"\r\n")


def test_apply_handles_missing_final_newline_both_ways() -> None:
    before = b"a\nb"
    after = b"a\nb\nc\n"
    text = unified_diff("f", before, after)
    assert "\\ No newline at end of file" in text
    (patch,) = parse_unified_diff(text)
    assert patch.hunks[0].old_no_newline
    assert not patch.hunks[0].new_no_newline
    assert apply_patch(before, patch) == after
    assert apply_patch(after, patch, reverse=True) == before


def test_apply_refuses_binary_patch() -> None:
    (patch,) = parse_unified_diff("Binary files a/x.bin and b/x.bin differ\n")
    with pytest.raises(PatchError):
        apply_patch(b"", patch)


def test_changed_line_ranges_conventions() -> None:
    before = b"a\nb\nc\nd\n"
    assert changed_line_ranges(before, b"a\nB\nc\nd\n") == (((2, 2),), ((2, 2),))
    # pure insertion after line 2: empty range on the before side
    assert changed_line_ranges(before, b"a\nb\nX\nY\nc\nd\n") == (((3, 2),), ((3, 4),))
    # pure deletion of line 3: empty range on the after side
    assert changed_line_ranges(before, b"a\nb\nd\n") == (((3, 3),), ((3, 2),))
    assert changed_line_ranges(before, before) == ((), ())
    # a change of line endings alone is not a change
    assert changed_line_ranges(before, before.replace(b"\n", b"\r\n")) == ((), ())
    two = changed_line_ranges(b"1\n2\n3\n4\n5\n6\n", b"1\nx\n3\n4\n5\ny\n")
    assert two == (((2, 2), (6, 6)), ((2, 2), (6, 6)))


def test_unified_diff_shape() -> None:
    text = unified_diff("pkg/a.py", b"x = 1\ny = 2\n", b"x = 1\ny = 3\n")
    assert text.splitlines() == [
        "--- a/pkg/a.py",
        "+++ b/pkg/a.py",
        "@@ -1,2 +1,2 @@",
        " x = 1",
        "-y = 2",
        "+y = 3",
    ]
    assert unified_diff("a.py", b"same\n", b"same\n") == ""
    renamed = unified_diff("new.py", b"a\n", b"b\n", old_path="old.py")
    assert "rename from old.py" in renamed
    assert "+++ b/new.py" in renamed
    with pytest.raises(ValueError, match="context"):
        unified_diff("a.py", b"a\n", b"b\n", context=-1)


def test_unified_diff_is_lossless_for_non_utf8() -> None:
    before = b"name = 'caf\xe9'\nok = 1\n"
    after = b"name = 'caf\xe9'\nok = 2\n"
    text = unified_diff("latin.py", before, after)
    (patch,) = parse_unified_diff(text)
    assert apply_patch(before, patch) == after


# -- loading changes ----------------------------------------------------------

FILES = {
    "a.py": "def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x + 1\n",
    "sub/b.py": "B = 1\n",
    "gone.py": "G = 1\n",
    "logo.bin": "PNG\0\0",
}


def test_changes_from_patch_detects_which_side_is_on_disk(make_repo: RepoFactory) -> None:
    repo = make_repo(FILES)
    edit(repo, "a.py", "def f(x):\n    return x + 1", "def f(x):\n    return x + 2")
    patch = git(repo, "diff")
    (after_side,), skipped = changes_from_patch(repo, patch)
    assert skipped == []
    assert after_side.disk_side == "after"
    git(repo, "checkout", "--", ".")
    (before_side,), _ = changes_from_patch(repo, patch)
    assert before_side.disk_side == "before"
    # the fixed line has an identical twin further down; both runs must agree
    # on which one the patch changed
    for change in (after_side, before_side):
        assert change.path == change.old_path == "a.py"
        assert change.before == FILES["a.py"].encode()
        assert change.after == FILES["a.py"].replace("x + 1", "x + 2", 1).encode()
        assert change.before_ranges == ((2, 2),)
        assert change.after_ranges == ((2, 2),)


def test_changes_from_patch_skips(make_repo: RepoFactory, tmp_path: Path) -> None:
    repo = make_repo(FILES)
    (tmp_path / "outside.py").write_text("X = 1\n")
    patch = (
        "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+N = 1\n"
        "--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-G = 1\n"
        "diff --git a/logo.bin b/logo.bin\nBinary files a/logo.bin and b/logo.bin differ\n"
        "--- a/nowhere.py\n+++ b/nowhere.py\n@@ -1 +1 @@\n-a\n+b\n"
        "--- a/../outside.py\n+++ b/../outside.py\n@@ -1 +1 @@\n-X = 1\n+X = 2\n"
        "--- a/sub/b.py\n+++ b/sub/b.py\n@@ -1 +1 @@\n-B = 99\n+B = 100\n"
    )
    changes, skipped = changes_from_patch(repo, patch)
    assert changes == []
    assert [(s.path, s.reason) for s in skipped] == [
        ("new.py", "added"),
        ("gone.py", "deleted"),
        ("logo.bin", "binary"),
        ("nowhere.py", "missing"),
        ("../outside.py", "unsafe_path"),
        ("sub/b.py", "patch_does_not_apply"),
    ]
    assert (tmp_path / "outside.py").read_text() == "X = 1\n"


def test_changes_from_patch_refuses_symlink_escape(make_repo: RepoFactory, tmp_path: Path) -> None:
    repo = make_repo(FILES)
    (tmp_path / "target.py").write_text("T = 1\n")
    (repo / "link.py").symlink_to(tmp_path / "target.py")
    patch = "--- a/link.py\n+++ b/link.py\n@@ -1 +1 @@\n-T = 1\n+T = 2\n"
    changes, skipped = changes_from_patch(repo, patch)
    assert changes == []
    assert [s.reason for s in skipped] == ["unsafe_path"]


def test_changes_from_git(make_repo: RepoFactory) -> None:
    repo = make_repo(FILES)
    edit(repo, "a.py", "def g(x):\n    return x + 1", "def g(x):\n    return x - 1")
    edit(repo, "sub/b.py", "B = 1", "B = 2")
    git(repo, "add", "sub/b.py")  # staged changes count too
    git(repo, "mv", "gone.py", "moved.py")
    (repo / "untracked.py").write_text("U = 1\n")
    (repo / "added.py").write_text("A = 1\n")
    git(repo, "add", "added.py")
    (repo / "logo.bin").write_bytes(b"PNG\0\1")
    changes, skipped = changes_from_git(repo, "HEAD")
    by_path = {c.path: c for c in changes}
    assert sorted(by_path) == ["a.py", "moved.py", "sub/b.py"]
    # a pure rename is loaded, with nothing changed inside it
    assert by_path["moved.py"].old_path == "gone.py"
    assert by_path["moved.py"].before == by_path["moved.py"].after
    assert by_path["moved.py"].after_ranges == ()
    assert by_path["a.py"].disk_side == "after"
    assert by_path["a.py"].before == FILES["a.py"].encode()
    assert by_path["a.py"].after_ranges == ((6, 6),)
    assert {(s.path, s.reason) for s in skipped} >= {("added.py", "added"), ("logo.bin", "binary")}
    assert "untracked.py" not in {s.path for s in skipped}


def test_changes_from_git_rename_with_edit(make_repo: RepoFactory) -> None:
    body = "".join(f"line_{i} = {i}\n" for i in range(30))
    repo = make_repo({"old_name.py": body})
    git(repo, "mv", "old_name.py", "new_name.py")
    edit(repo, "new_name.py", "line_3 = 3", "line_3 = 33")
    (change,), _ = changes_from_git(repo, "HEAD")
    assert (change.old_path, change.path) == ("old_name.py", "new_name.py")
    assert change.before == body.encode()
    assert change.after_ranges == ((4, 4),)


def test_changes_from_git_in_subdirectory_and_errors(
    make_repo: RepoFactory, tmp_path: Path
) -> None:
    repo = make_repo(FILES)
    edit(repo, "a.py", "x + 1", "x + 3")
    edit(repo, "sub/b.py", "B = 1", "B = 2")
    (change,), _ = changes_from_git(repo / "sub", "HEAD")
    assert change.path == "b.py"
    with pytest.raises(GitError):
        changes_from_git(repo, "no-such-ref")
    with pytest.raises(GitError):
        changes_from_git(repo, "--output=/tmp/x")
    outside = tmp_path / "not_a_repo"
    outside.mkdir()
    with pytest.raises(GitError):
        changes_from_git(outside, "HEAD")


# -- properties ---------------------------------------------------------------

_LINE = st.sampled_from([b"a", b"b", b"c", b"", b"x = 1", b"    y", b"-- z", b"+q", b"\\ w", b"@@"])
_EOL = st.sampled_from([b"\n", b"\r\n"])


@st.composite
def _file(draw: st.DrawFn) -> bytes:
    lines = draw(st.lists(_LINE, max_size=12))
    eol = draw(_EOL)
    data = eol.join(lines)
    if lines and draw(st.booleans()):
        data += eol
    return data


@settings(max_examples=300, deadline=None)
@given(_file(), _file(), st.integers(0, 4))
def test_diff_then_apply_round_trips(before: bytes, after: bytes, context: int) -> None:
    text = unified_diff("f.txt", before, after, context=context)
    if before == after:
        assert text == ""
        return
    (patch,) = parse_unified_diff(text)
    assert apply_patch(before, patch) == after
    assert apply_patch(after, patch, reverse=True) == before


@settings(max_examples=200, deadline=None)
@given(_file(), _file())
def test_changed_ranges_cover_exactly_the_differing_lines(before: bytes, after: bytes) -> None:
    old, new = changed_line_ranges(before, after)
    assert len(old) == len(new)

    def lines(data: bytes) -> list[bytes]:
        out = data.split(b"\n")
        if out[-1] == b"":
            out.pop()
        return [ln.removesuffix(b"\r") for ln in out]

    a, b = lines(before), lines(after)
    # rebuilding `after` from `before` with the paired ranges gives `after`
    rebuilt: list[bytes] = []
    cursor = 0
    for (o1, o2), (n1, n2) in zip(old, new, strict=True):
        assert o1 <= o2 + 1
        assert n1 <= n2 + 1
        rebuilt.extend(a[cursor : o1 - 1])
        rebuilt.extend(b[n1 - 1 : n2])
        cursor = o2
    rebuilt.extend(a[cursor:])
    assert rebuilt == b


@settings(
    max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(_file(), _file())
def test_git_apply_accepts_our_diffs(
    tmp_path_factory: pytest.TempPathFactory, before: bytes, after: bytes
) -> None:
    if before == after or not before or not after:
        return
    root = tmp_path_factory.mktemp("apply")
    (root / "f.txt").write_bytes(before)
    patch = unified_diff("f.txt", before, after).encode("utf-8", "surrogateescape")
    done = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=root, input=patch, capture_output=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr.decode()
    assert (root / "f.txt").read_bytes() == after


def test_text_that_is_not_a_diff_is_an_error(make_repo: RepoFactory) -> None:
    """A page of HTML saved as a patch, or the output of a failed command piped
    in, used to count as a diff without changes: nothing reported, exit 0."""
    repo = make_repo(FILES)
    for text in ("this is not a patch\n", "<html><body>Not Found</body></html>\n", b"\x00\x01\n"):
        with pytest.raises(PatchError, match="no unified diff"):
            changes_from_patch(repo, text)
    # Nothing at all is a diff without changes.
    for nothing in ("", "\n\n", b"", b"  \r\n"):
        assert changes_from_patch(repo, nothing) == ([], [])
