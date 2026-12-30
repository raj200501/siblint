"""Diff input and output.

The analysis needs, for every file a change touches, the complete *before* and *after*
contents and the line ranges that differ.  This module produces them from either of two
inputs:

* a patch checked against the working tree (:func:`changes_from_patch`), where the tree may
  hold either side of the patch, and
* the working tree compared with a git revision (:func:`changes_from_git`).

It also holds the parts those are built from, which are useful on their own: a parser for
git and plain ``diff -u`` output, a patch applier, a line differ and a unified-diff writer
whose output both ``git apply`` and :func:`apply_patch` accept.

Everything works on bytes.  Only paths are decoded (UTF-8 with ``surrogateescape``, so any
file name survives a round trip); file contents never are, so files in legacy encodings pass
through untouched.  A line ends at ``\\n``; a ``\\r`` in front of it belongs to the line and
is ignored when lines are compared, which is what lets an LF patch apply to a CRLF checkout.

Reason codes used for :class:`~siblint.model.Skipped` entries: ``binary``, ``added``,
``deleted``, ``unsafe_path``, ``missing``, ``unreadable`` and ``patch_does_not_apply`` in
patch mode; ``binary``, ``added``, ``deleted``, ``type_changed``, ``unmerged``, ``submodule``,
``symlink``, ``unreadable`` and ``unsupported_status`` in git mode.
"""

from __future__ import annotations

import ntpath
import os
import posixpath
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from difflib import SequenceMatcher

from siblint.model import Skipped

__all__ = [
    "FileChange",
    "FilePatch",
    "GitError",
    "Hunk",
    "LineRanges",
    "PatchError",
    "apply_patch",
    "changed_line_ranges",
    "changes_from_git",
    "changes_from_patch",
    "parse_unified_diff",
    "unified_diff",
]

#: Changed line ranges of one side: ``(first, last)`` pairs, 1-based and inclusive.  A range
#: with ``first == last + 1`` is empty and marks the gap after line ``last``.
LineRanges = tuple[tuple[int, int], ...]

# Half-open ``(old_lo, old_hi, new_lo, new_hi)`` line index spans that differ.
_Block = tuple[int, int, int, int]

#: git's own rule of thumb: a NUL within the first 8000 bytes means the file is not text.
_BINARY_SNIFF_BYTES = 8000

_DEV_NULL = b"/dev/null"
_NO_NEWLINE = b"\\ No newline at end of file"

_HUNK_HEADER = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINARY_FILES = re.compile(rb"Binary files (.+) and (.+) differ$")
_TRAILING_STAMP = re.compile(rb"\s+(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?(?: [+-]\d{4})?)$")
_ZONED_STAMP = re.compile(
    rb"(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d)(?:\.\d+)? ([+-])(\d\d)(\d\d)$"
)

# Extended header lines of a ``diff --git`` section that carry nothing this module needs.
_GIT_HEADERS = (
    b"old mode ",
    b"new mode ",
    b"similarity index ",
    b"dissimilarity index ",
    b"index ",
)

# Prefix pairs git puts in front of the two paths: the default one, and the ones chosen by
# ``diff.mnemonicPrefix`` (index, work tree, commit, object).
_MNEMONIC_PREFIXES = frozenset({(b"i/", b"w/"), (b"c/", b"w/"), (b"c/", b"i/"), (b"o/", b"w/")})

# C-style escapes of git's path quoting, as byte value of the letter -> byte it stands for.
_ESCAPES = {
    ord("a"): 0x07,
    ord("b"): 0x08,
    ord("t"): 0x09,
    ord("n"): 0x0A,
    ord("v"): 0x0B,
    ord("f"): 0x0C,
    ord("r"): 0x0D,
    ord('"'): 0x22,
    ord("\\"): 0x5C,
}
_ESCAPE_LETTERS = {value: chr(letter) for letter, value in _ESCAPES.items()}

# GIT_* variables that say where git and its configuration live.  Every other GIT_* variable
# is withheld from the git processes started here; see :func:`_git_environment`.
_GIT_ENV_KEPT = frozenset(
    {
        "GIT_EXEC_PATH",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_COUNT",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    }
)
_GIT_ENV_KEPT_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")

_GIT_STATUS_REASONS = {
    "A": "added",
    "D": "deleted",
    "T": "type_changed",
    "U": "unmerged",
}

_KEEP, _DROP, _ADD = 0, 1, 2


class PatchError(Exception):
    """A patch is malformed, or one of its hunks cannot be placed in the file."""


class GitError(Exception):
    """git could not be run or failed; the message is what it wrote to stderr."""


@dataclass(frozen=True)
class Hunk:
    """One ``@@`` block of a unified diff."""

    old_start: int  # as in the header: 1-based; with old_count == 0, the line it follows
    old_count: int
    new_start: int
    new_count: int
    lines: tuple[bytes, ...]  # body lines without terminators, each starting " ", "-" or "+"
    old_no_newline: bool = False  # the last old-side line is the unterminated end of the file
    new_no_newline: bool = False  # likewise for the new side


@dataclass(frozen=True)
class FilePatch:
    """All hunks a diff has for one file."""

    old_path: str | None  # None for /dev/null: the file is added
    new_path: str | None  # None for /dev/null: the file is deleted
    hunks: tuple[Hunk, ...]
    is_binary: bool = False
    is_rename: bool = False


@dataclass(frozen=True)
class FileChange:
    """Both sides of one modified file."""

    path: str  # file in the working tree, relative to the repository root, POSIX separators
    old_path: str  # path on the before side; differs from ``path`` for renames
    before: bytes
    after: bytes
    before_ranges: LineRanges  # see LineRanges; pairs up with after_ranges by position
    after_ranges: LineRanges
    disk_side: str  # "before" or "after": which side the file on disk currently holds


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_unified_diff(data: bytes | str) -> list[FilePatch]:
    """Parse git-format or plain ``diff -u`` output into one :class:`FilePatch` per file.

    Whatever is not part of a file's patch is skipped: the commit message and diffstat of
    ``git format-patch`` and ``git show``, ``Index:`` lines, mail signatures.  A hunk body is
    read by the line counts of its ``@@`` header, not by looking for the next header, so a
    removed line that reads ``-- x``, and therefore appears as ``--- x``, is not mistaken
    for the start of another file.

    A patch that went through a CRLF conversion is recognised by the ``\\r`` at the end of
    its ``@@`` lines, where neither git nor GNU diff ever writes one, and loses that one
    ``\\r`` from every line of the hunk; GNU patch uses the same rule.  A ``\\r`` that is
    part of the patched file's content stays.

    Paths lose their ``a/`` and ``b/`` prefixes when both sides carry them.  Raises
    :class:`PatchError` for a hunk whose body does not fit its header.
    """
    if isinstance(data, str):
        try:
            raw = data.encode("utf-8", "surrogateescape")
        except UnicodeEncodeError as err:
            raise PatchError(f"patch text cannot be encoded: {err}") from err
    else:
        raw = data
    lines = raw.split(b"\n")
    if not lines[-1]:
        lines.pop()
    patches: list[FilePatch] = []
    i = 0
    while i < len(lines):
        line = _strip_cr(lines[i])
        if line.startswith(b"diff --git "):
            i = _parse_git_section(lines, i, patches)
        elif line.startswith(b"--- ") and i + 1 < len(lines) and lines[i + 1].startswith(b"+++ "):
            i = _parse_plain_section(lines, i, patches)
        else:
            binary = _BINARY_FILES.match(line)
            if binary is not None:
                old, new = _strip_prefixes(binary[1], binary[2], mnemonic=False)
                patches.append(_file_patch(old, new, [], binary=True))
            i += 1
    return patches


def _parse_git_section(lines: list[bytes], i: int, out: list[FilePatch]) -> int:
    """Parse the section opened by the ``diff --git`` line at ``i``; return the next index."""
    old: bytes | None
    new: bytes | None
    old, new = _git_header_names(_strip_cr(lines[i])[len(b"diff --git ") :])
    i += 1
    total = len(lines)
    source: bytes | None = None  # where a rename or copy comes from
    target: bytes | None = None
    renamed = binary = False
    while i < total:
        line = _strip_cr(lines[i])
        words = line.split(b" ", 2)
        if len(words) == 3 and words[0] in (b"rename", b"copy") and words[1] in (b"from", b"old"):
            source = _bare_name(words[2])
            renamed = renamed or words[0] == b"rename"
        elif len(words) == 3 and words[0] in (b"rename", b"copy") and words[1] in (b"to", b"new"):
            target = _bare_name(words[2])
        elif line.startswith(b"new file mode "):
            old = None
        elif line.startswith(b"deleted file mode "):
            new = None
        elif not line.startswith(_GIT_HEADERS):
            break
        i += 1
    if i < total:
        line = _strip_cr(lines[i])
        if line == b"GIT binary patch" or _BINARY_FILES.match(line) is not None:
            # The base85 payload of a binary patch is skipped by the caller like any other
            # text that is not a header.
            binary = True
            i += 1
    hunks: list[Hunk] = []
    # A binary section has no text hunks; a ``---``/``+++`` pair after it opens the next
    # (plain) section and must not be read as part of this one.
    if (
        not binary
        and i + 1 < total
        and lines[i].startswith(b"--- ")
        and lines[i + 1].startswith(b"+++ ")
    ):
        old = _marker_name(_strip_cr(lines[i])[4:])[0]
        new = _marker_name(_strip_cr(lines[i + 1])[4:])[0]
        old = None if old == _DEV_NULL else old
        new = None if new == _DEV_NULL else new
        hunks, i = _parse_hunks(lines, i + 2)
    old, new = _strip_prefixes(old, new, mnemonic=True)
    if source is not None and target is not None:
        # Rename and copy lines are never prefixed or ambiguous, so they win.
        old, new = source, target
    out.append(_file_patch(old, new, hunks, binary=binary, renamed=renamed))
    return i


def _parse_plain_section(lines: list[bytes], i: int, out: list[FilePatch]) -> int:
    """Parse a ``---``/``+++`` pair without a git header; return the next index.

    Without a hunk after it the pair is prose that happens to look like file markers; it is
    then left to the caller as ordinary text.
    """
    old, old_stamp = _marker_name(_strip_cr(lines[i])[4:])
    new, new_stamp = _marker_name(_strip_cr(lines[i + 1])[4:])
    hunks, end = _parse_hunks(lines, i + 2)
    if not hunks:
        return i + 1
    # ``diff -N`` names a missing file like an existing one and dates it at the epoch.
    old_side = None if old == _DEV_NULL or _is_epoch(old_stamp) else old
    new_side = None if new == _DEV_NULL or _is_epoch(new_stamp) else new
    old_side, new_side = _strip_prefixes(old_side, new_side, mnemonic=False)
    out.append(_file_patch(old_side, new_side, hunks))
    return end


def _parse_hunks(lines: list[bytes], i: int) -> tuple[list[Hunk], int]:
    """Read consecutive hunks starting at ``i``; return them and the index after the last."""
    hunks: list[Hunk] = []
    total = len(lines)
    while i < total:
        header = _HUNK_HEADER.match(lines[i])
        if header is None:
            break
        crlf = lines[i].endswith(b"\r")
        old_count = 1 if header[2] is None else int(header[2])
        new_count = 1 if header[4] is None else int(header[4])
        old_left, new_left = old_count, new_count
        old_open = new_open = False
        body: list[bytes] = []
        marked = -1  # len(body) when the last "\ No newline" marker was read
        i += 1
        while True:
            line = lines[i] if i < total else None
            if line is not None and crlf:
                line = _strip_cr(line)
            if line is not None and line.startswith(b"\\ ") and body and marked != len(body):
                # "\ No newline at end of file" qualifies the line right before it; after
                # a context line that is the last line of both files.
                marked = len(body)
                tag = body[-1][:1]
                old_open = old_open or tag != b"+"
                new_open = new_open or tag != b"-"
                i += 1
                continue
            if old_left == 0 and new_left == 0:
                break
            if line is None:
                raise PatchError(f"line {i}: the patch ends in the middle of a hunk")
            if line in (b"", b"\r"):
                # An empty context line whose leading space was stripped on the way here.
                line = b" " + line
            tag = line[:1]
            on_old = tag in (b" ", b"-")
            on_new = tag in (b" ", b"+")
            if (
                not (on_old or on_new)
                or (on_old and (old_left == 0 or old_open))
                or (on_new and (new_left == 0 or new_open))
            ):
                raise PatchError(f"line {i + 1}: hunk body does not fit its @@ header")
            old_left -= on_old
            new_left -= on_new
            body.append(line)
            i += 1
        hunks.append(
            Hunk(
                old_start=int(header[1]),
                old_count=old_count,
                new_start=int(header[3]),
                new_count=new_count,
                lines=tuple(body),
                old_no_newline=old_open,
                new_no_newline=new_open,
            )
        )
    return hunks, i


def _file_patch(
    old: bytes | None,
    new: bytes | None,
    hunks: list[Hunk],
    *,
    binary: bool = False,
    renamed: bool = False,
) -> FilePatch:
    return FilePatch(
        old_path=None if old is None else _text(old),
        new_path=None if new is None else _text(new),
        hunks=tuple(hunks),
        is_binary=binary,
        is_rename=renamed,
    )


def _git_header_names(rest: bytes) -> tuple[bytes, bytes]:
    """The two paths of a ``diff --git`` line, still carrying their prefixes.

    Unquoted paths may contain spaces, which makes the line ambiguous.  As in git, the split
    in the middle is trusted when both halves name the same file; that covers every section
    that has no other source for its paths (mode changes, binary files, empty files).  The
    last resort, the first space, is only reached by renames, whose paths are taken from
    their ``rename`` lines instead.
    """
    if rest.startswith(b'"'):
        first = _unquote(rest, 0)
        if first is not None:
            tail = rest[first[1] :].lstrip(b" ")
            second = _unquote(tail, 0) if tail.startswith(b'"') else None
            return first[0], tail if second is None else second[0]
    elif rest.endswith(b'"'):
        opening = rest.find(b' "')
        second = _unquote(rest, opening + 1) if opening >= 0 else None
        if second is not None and second[1] == len(rest):
            return rest[:opening], second[0]
    middle, odd = divmod(len(rest) - 1, 2)
    if not odd and rest[middle : middle + 1] == b" ":
        halves = rest[:middle], rest[middle + 1 :]
        bare_old, bare_new = _strip_prefixes(*halves, mnemonic=True)
        if bare_old == bare_new:
            return halves
    head, _, tail = rest.partition(b" ")
    return head, tail or head


def _marker_name(rest: bytes) -> tuple[bytes, bytes]:
    """Split the text after ``--- `` or ``+++ `` into the path and the timestamp, if any."""
    if rest.startswith(b'"'):
        quoted = _unquote(rest, 0)
        if quoted is not None:
            return quoted[0], rest[quoted[1] :].strip()
    name, tab, stamp = rest.partition(b"\t")
    if tab:
        return name, stamp.strip()
    spaced = _TRAILING_STAMP.search(rest)
    if spaced is not None:
        return rest[: spaced.start()], spaced[1]
    return rest, b""


def _bare_name(raw: bytes) -> bytes:
    """Path of a ``rename from`` style line, which git quotes but never prefixes."""
    quoted = _unquote(raw, 0) if raw.startswith(b'"') else None
    return raw if quoted is None else quoted[0]


def _strip_prefixes(
    old: bytes | None, new: bytes | None, *, mnemonic: bool
) -> tuple[bytes | None, bytes | None]:
    """Drop the ``a/`` and ``b/`` that git puts in front of the two paths.

    Both sides must carry their prefix, so ``--no-prefix`` diffs of files that live in a
    directory called ``a`` are left alone; a side that is ``/dev/null`` has no say.  With
    ``mnemonic`` the pairs of ``diff.mnemonicPrefix`` are recognised as well, but only when
    the rest of both paths is identical, which no pair of real directories would produce in
    a section that is not a rename.
    """
    if old is None or new is None:
        if old is not None and old.startswith(b"a/"):
            return old[2:], None
        if new is not None and new.startswith(b"b/"):
            return None, new[2:]
        return old, new
    if old.startswith(b"a/") and new.startswith(b"b/"):
        return old[2:], new[2:]
    if mnemonic and (old[:2], new[:2]) in _MNEMONIC_PREFIXES and old[2:] == new[2:]:
        return old[2:], new[2:]
    return old, new


def _unquote(data: bytes, start: int) -> tuple[bytes, int] | None:
    """Decode the C-style quoted string that opens at ``data[start]``.

    Returns the decoded bytes and the index just past the closing quote, or ``None`` if the
    quoting is malformed; callers then take the text literally.
    """
    out = bytearray()
    i = start + 1
    end = len(data)
    while i < end:
        byte = data[i]
        if byte == 0x22:
            return bytes(out), i + 1
        i += 1
        if byte != 0x5C:
            out.append(byte)
            continue
        if i == end:
            break
        byte = data[i]
        if byte in _ESCAPES:
            out.append(_ESCAPES[byte])
            i += 1
        elif 0x30 <= byte <= 0x37:
            stop = i
            value = 0
            while stop < min(i + 3, end) and 0x30 <= data[stop] <= 0x37:
                value = value * 8 + data[stop] - 0x30
                stop += 1
            out.append(value & 0xFF)
            i = stop
        else:
            return None
    return None


def _is_epoch(stamp: bytes) -> bool:
    """True if ``stamp`` is the Unix epoch, which ``diff -N`` prints for a missing file."""
    match = _ZONED_STAMP.fullmatch(stamp)
    if match is None:
        return False
    year, month, day, hour, minute, second = (int(match[group]) for group in range(1, 7))
    offset = timedelta(hours=int(match[8]), minutes=int(match[9]))
    try:
        zone = timezone(-offset if match[7] == b"-" else offset)
        moment = datetime(year, month, day, hour, minute, second, tzinfo=zone)
    except ValueError:
        return False
    return moment == datetime(1970, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Edit:
    """A hunk turned the way it is applied: ``old`` is what the file must hold."""

    start: int  # header position of the side being replaced
    ops: tuple[tuple[int, bytes], ...]  # (_KEEP | _DROP | _ADD, line text)
    old: tuple[bytes, ...]  # text of the kept and dropped lines, in order
    old_keys: list[bytes]  # the same without a trailing "\r", for comparison
    old_open: bool  # the last old line is the unterminated end of the file
    new_open: bool
    anchor_start: bool  # must sit at the very beginning of the file
    anchor_end: bool  # must reach the very end of the file


class _Image:
    """A file split into lines, in which hunks are located."""

    __slots__ = ("_positions", "keys", "lines", "open_end")

    def __init__(self, data: bytes) -> None:
        self.lines, self.open_end = _split_lines(data)
        self.keys = [_strip_cr(line) for line in self.lines]
        self._positions: dict[bytes, list[int]] | None = None

    def positions(self, key: bytes) -> list[int]:
        """Indices of the lines equal to ``key``, ascending.  Built on first use."""
        if self._positions is None:
            table: dict[bytes, list[int]] = {}
            for index, line in enumerate(self.keys):
                table.setdefault(line, []).append(index)
            self._positions = table
        return self._positions.get(key, [])

    def mostly_crlf(self) -> bool:
        """True if more than half of the terminated lines end in CRLF."""
        terminated = len(self.lines) - self.open_end
        crlf = sum(1 for line in self.lines[:terminated] if line.endswith(b"\r"))
        return 2 * crlf > terminated


def apply_patch(original: bytes, patch: FilePatch, *, reverse: bool = False) -> bytes:
    """Apply the hunks of ``patch`` to ``original``; with ``reverse``, take them out again.

    Context and removed lines must all match (no fuzz), with these allowances:

    * A trailing ``\\r`` is ignored when lines are compared, so an LF patch applies to a
      CRLF file and the other way round.  Lines the patch leaves alone keep the file's own
      line endings.  Added lines are written exactly as the patch has them when the patch
      agrees with the file byte for byte, which keeps a patch made from this very file
      lossless even if the file mixes line endings; when the two only agree up to ``\\r``,
      the patch's line endings mean nothing and added lines get the ending most lines of
      the file have.
    * A hunk that does not match where its header says is placed at the nearest position
      where it does, later positions first among equally near ones, like ``patch(1)``.
      Hunks keep their order and may not overlap.

    Two things are deliberately strict, as in ``git apply``, because they are the only
    evidence that tells an applied patch from one that is not: whether the last line of the
    file has a terminator is part of what must match, and a hunk that has context but none
    after its last change (or none before its first change, when its header places it on
    line 1) only fits at the end (or beginning) of the file.

    Raises :class:`PatchError` if a hunk cannot be placed or the patch is binary.
    """
    return _apply(original, patch, reverse)[0]


def _apply(original: bytes, patch: FilePatch, reverse: bool) -> tuple[bytes, int]:
    """:func:`apply_patch`, also returning how far the hunks had to move, in lines."""
    if patch.is_binary:
        raise PatchError("binary patches cannot be applied")
    image = _Image(original)
    lines = image.lines
    placed: list[tuple[int, _Edit]] = []
    floor = drift = moved = 0
    for number, hunk in enumerate(patch.hunks, 1):
        edit = _orient(hunk, reverse)
        stated = max(edit.start - 1, 0) if edit.old else edit.start
        position = _locate(edit, stated + drift, floor, image)
        if position is None:
            header = f"@@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@"
            direction = " in reverse" if reverse else ""
            raise PatchError(f"hunk #{number} ({header}) does not apply{direction}")
        moved += abs(position - stated - drift)
        drift = position - stated
        floor = position + len(edit.old)
        placed.append((position, edit))

    exact = all(
        lines[position + offset] == text
        for position, edit in placed
        for offset, text in enumerate(edit.old)
    )
    crlf = not exact and image.mostly_crlf()
    out: list[bytes] = []
    cursor = 0
    open_end = image.open_end
    tail_added = False
    for position, edit in placed:
        if position > cursor:
            out.extend(lines[cursor:position])
            tail_added = False
        cursor = position
        for op, text in edit.ops:
            if op == _ADD:
                out.append(text if exact else _strip_cr(text) + (b"\r" if crlf else b""))
                tail_added = True
            else:
                if op == _KEEP:
                    out.append(lines[cursor])
                    tail_added = False
                cursor += 1
        if cursor == len(lines):
            # The hunk reaches the end of the file, so it decides how the file ends.
            open_end = edit.new_open
    if cursor < len(lines):
        out.extend(lines[cursor:])
        tail_added = False
    if open_end and tail_added and not exact:
        out[-1] = _strip_cr(out[-1])
    result = b"\n".join(out)
    if out and not open_end:
        result += b"\n"
    return result, moved


def _orient(hunk: Hunk, reverse: bool) -> _Edit:
    drop, add = (b"+", b"-") if reverse else (b"-", b"+")
    ops: list[tuple[int, bytes]] = []
    for line in hunk.lines:
        tag = line[:1]
        if tag == b" ":
            ops.append((_KEEP, line[1:]))
        elif tag == drop:
            ops.append((_DROP, line[1:]))
        elif tag == add:
            ops.append((_ADD, line[1:]))
        else:
            raise PatchError(f"malformed hunk line {line!r}")
    old = tuple(text for op, text in ops if op != _ADD)
    start = hunk.new_start if reverse else hunk.old_start
    has_context = any(op == _KEEP for op, _ in ops)
    return _Edit(
        start=start,
        ops=tuple(ops),
        old=old,
        old_keys=[_strip_cr(text) for text in old],
        old_open=hunk.new_no_newline if reverse else hunk.old_no_newline,
        new_open=hunk.old_no_newline if reverse else hunk.new_no_newline,
        anchor_start=has_context and ops[0][0] != _KEEP and start <= 1,
        anchor_end=has_context and ops[-1][0] != _KEEP,
    )


def _locate(edit: _Edit, guess: int, floor: int, image: _Image) -> int | None:
    """Line index at which ``edit`` applies: ``guess`` or the nearest fit at or after ``floor``.

    An edit that removes nothing has no text to search for; it applies at ``guess`` or not
    at all.
    """
    if guess >= floor and _fits(edit, guess, image):
        return guess
    if not edit.old_keys:
        return None
    candidates = [index for index in image.positions(edit.old_keys[0]) if index >= floor]
    candidates.sort(key=lambda index: (abs(index - guess), index < guess))
    for index in candidates:
        if index != guess and _fits(edit, index, image):
            return index
    return None


def _fits(edit: _Edit, position: int, image: _Image) -> bool:
    end = position + len(edit.old_keys)
    total = len(image.keys)
    if end > total:
        return False
    at_end = end == total
    if edit.old_open != (at_end and image.open_end):
        # Either the patch expects the unterminated last line and this is not it, or the
        # file ends without a terminator where the patch expects one.
        return False
    if (edit.new_open or edit.anchor_end) and not at_end:
        return False
    if edit.anchor_start and position != 0:
        return False
    return image.keys[position:end] == edit.old_keys


# ---------------------------------------------------------------------------
# Diffing
# ---------------------------------------------------------------------------


def changed_line_ranges(before: bytes, after: bytes) -> tuple[LineRanges, LineRanges]:
    """Line ranges that differ between ``before`` and ``after``, for each side.

    The two tuples pair up by position and are in ascending order.  Ranges are 1-based and
    inclusive; the side of a pure insertion or deletion that has no lines gets the empty
    range ``(n + 1, n)``, where ``n`` is the line the text was inserted after.

    Lines are compared without a trailing ``\\r``, and a missing terminator on the last line
    is not a difference, so a file whose line endings were converted reports no ranges.
    """
    blocks = _changed_blocks(_comparison_lines(before), _comparison_lines(after))
    return (
        tuple((old_lo + 1, old_hi) for old_lo, old_hi, _, _ in blocks),
        tuple((new_lo + 1, new_hi) for _, _, new_lo, new_hi in blocks),
    )


def unified_diff(
    path: str,
    before: bytes,
    after: bytes,
    *,
    context: int = 3,
    old_path: str | None = None,
) -> str:
    """Render the change from ``before`` to ``after`` as a git-style unified diff.

    The result starts with ``--- a/<old_path or path>`` and ``+++ b/<path>`` and is accepted
    by ``git apply`` and :func:`apply_patch` (``git apply`` wants ``--unidiff-zero`` for
    ``context=0``).  When ``old_path`` names a different file the diff is a rename, and the
    ``diff --git`` and ``rename`` lines git needs to carry it out come first.  Returns ``""``
    when the contents are equal.

    Lines are compared exactly, so a change of line ending or of the final terminator shows
    up as a changed line and applying the diff reproduces ``after`` byte for byte.  Text is
    decoded as UTF-8 with ``surrogateescape``; encode the result the same way to get the
    original bytes back.
    """
    if context < 0:
        raise ValueError("context must not be negative")
    if before == after:
        return ""
    old = _terminated_lines(before)
    new = _terminated_lines(after)
    source = path if old_path is None else old_path
    head: list[str] = []
    if source != path:
        head.append(f"diff --git {_quote('a/' + source)} {_quote('b/' + path)}")
        head.append(f"rename from {_quote(source)}")
        head.append(f"rename to {_quote(path)}")
    for marker, name in (("---", "a/" + source), ("+++", "b/" + path)):
        label = _quote(name)
        # Like git: the tab keeps a path with spaces apart from what may follow it.
        head.append(f"{marker} {label}\t" if " " in label else f"{marker} {label}")
    out = [line.encode("utf-8", "surrogateescape") for line in head]

    groups: list[list[_Block]] = []
    for block in _changed_blocks(old, new):
        if groups and block[0] - groups[-1][-1][1] <= 2 * context:
            groups[-1].append(block)
        else:
            groups.append([block])
    for group in groups:
        first, last = group[0], group[-1]
        old_lo = max(first[0] - context, 0)
        old_hi = min(last[1] + context, len(old))
        new_lo = first[2] - (first[0] - old_lo)
        new_hi = last[3] + (old_hi - last[1])
        out.append(b"@@ -%s +%s @@" % (_span(old_lo, old_hi), _span(new_lo, new_hi)))
        cursor = old_lo
        for old_from, old_to, new_from, new_to in group:
            out.extend(_body(b" ", old[cursor:old_from]))
            out.extend(_body(b"-", old[old_from:old_to]))
            out.extend(_body(b"+", new[new_from:new_to]))
            cursor = old_to
        out.extend(_body(b" ", old[cursor:old_hi]))
    return _text(b"\n".join(out) + b"\n")


def _changed_blocks(old: Sequence[bytes], new: Sequence[bytes]) -> list[_Block]:
    # The common prefix and suffix never reach the matcher, which is quadratic in the worst
    # case: a one-line change in a large file costs a scan, not an alignment.
    head = 0
    old_end, new_end = len(old), len(new)
    shorter = min(old_end, new_end)
    while head < shorter and old[head] == new[head]:
        head += 1
    while old_end > head and new_end > head and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    matcher = SequenceMatcher(None, old[head:old_end], new[head:new_end], autojunk=False)
    return [
        (old_lo + head, old_hi + head, new_lo + head, new_hi + head)
        for tag, old_lo, old_hi, new_lo, new_hi in matcher.get_opcodes()
        if tag != "equal"
    ]


def _span(lo: int, hi: int) -> bytes:
    """A half-open line index span as the ``start,count`` of a hunk header."""
    count = hi - lo
    if count == 0:
        return b"%d,0" % lo
    if count == 1:
        return b"%d" % (lo + 1)
    return b"%d,%d" % (lo + 1, count)


def _body(tag: bytes, lines: Sequence[bytes]) -> list[bytes]:
    out: list[bytes] = []
    for line in lines:
        if line.endswith(b"\n"):
            out.append(tag + line[:-1])
        else:
            out.append(tag + line)
            out.append(_NO_NEWLINE)
    return out


def _quote(name: str) -> str:
    """``name`` as git writes it in a header: C-quoted if it has special characters."""
    if not any(ch in '"\\' or ch < " " or ch == "\x7f" for ch in name):
        return name
    parts: list[str] = []
    for ch in name:
        code = ord(ch)
        if code in _ESCAPE_LETTERS:
            parts.append("\\" + _ESCAPE_LETTERS[code])
        elif code < 0x20 or code == 0x7F:
            parts.append(f"\\{code:03o}")
        else:
            parts.append(ch)
    return '"' + "".join(parts) + '"'


# ---------------------------------------------------------------------------
# Loading changes
# ---------------------------------------------------------------------------


def changes_from_patch(
    repo_root: str | os.PathLike[str], patch: bytes | str
) -> tuple[list[FileChange], list[Skipped]]:
    """Load both sides of every file ``patch`` modifies, using the files under ``repo_root``.

    The working tree may hold either side.  Each file's patch is tried forwards (the tree
    is the before side) and, unless that fits without moving a hunk, backwards (the patch
    is already applied); the direction whose hunks had to move least wins, forwards on a
    tie.  Looking at both matters for duplicated code: when a patch fixes one of two
    identical blocks and is already applied, its hunk still "applies" forwards, to the
    untouched twin, and only the comparison shows that the tree is really the after side.

    Files the patch adds or deletes, binary files, and files whose patch fits in neither
    direction are reported as skipped.  Paths in a patch are untrusted: absolute paths,
    paths with ``..`` components and paths that resolve outside ``repo_root`` through a
    symbolic link are skipped as ``unsafe_path`` without being opened.

    Each file section is handled on its own, against the tree.  Raises :class:`PatchError`
    if the patch itself is malformed, and if it has text but no file section: an empty
    patch is a diff without changes, a page of HTML or an error message is not a diff.
    """
    root = os.fspath(repo_root)
    changes: list[FileChange] = []
    skipped: list[Skipped] = []
    file_patches = parse_unified_diff(patch)
    if not file_patches and patch.strip():
        raise PatchError(f"no unified diff in the patch ({len(patch)} characters of other text)")
    for file_patch in file_patches:
        outcome = _change_from_file_patch(root, file_patch)
        if isinstance(outcome, Skipped):
            skipped.append(outcome)
        else:
            changes.append(outcome)
    return changes, skipped


def _change_from_file_patch(root: str, patch: FilePatch) -> FileChange | Skipped:
    label = patch.new_path or patch.old_path or ""
    if patch.is_binary:
        return Skipped(label, "binary")
    if patch.old_path is None:
        return Skipped(label, "added")
    if patch.new_path is None:
        return Skipped(label, "deleted")
    for name in (patch.new_path, patch.old_path):
        problem = _unsafe_path(root, name)
        if problem:
            return Skipped(name, "unsafe_path", problem)
    old_path = posixpath.normpath(patch.old_path)
    for path in (posixpath.normpath(patch.new_path), old_path):
        location = _on_disk(root, path)
        if os.path.isfile(location):
            break
    else:
        return Skipped(label, "missing")
    try:
        disk = _read(location)
    except OSError as err:
        return Skipped(path, "unreadable", str(err))

    attempts: list[tuple[int, bool, bytes]] = []
    failure = ""
    for reverse in (False, True):
        try:
            result, moved = _apply(disk, patch, reverse)
        except PatchError as err:
            failure = failure or str(err)
            continue
        attempts.append((moved, reverse, result))
        if moved == 0:
            break
    if not attempts:
        return Skipped(path, "patch_does_not_apply", failure)
    _, reverse, result = min(attempts, key=lambda attempt: attempt[:2])
    if not patch.hunks:
        # Nothing to apply: a rename or mode change.  The name on disk tells the side.
        reverse = path != old_path
    before, after = (result, disk) if reverse else (disk, result)
    before_ranges, after_ranges = changed_line_ranges(before, after)
    return FileChange(
        path=path,
        old_path=old_path,
        before=before,
        after=after,
        before_ranges=before_ranges,
        after_ranges=after_ranges,
        disk_side="after" if reverse else "before",
    )


def changes_from_git(
    repo_root: str | os.PathLike[str], base: str
) -> tuple[list[FileChange], list[Skipped]]:
    """Load both sides of every tracked file that differs between ``base`` and the tree.

    ``base`` is any commit-ish.  Staged and unstaged modifications both count; untracked
    files do not.  The before side is the blob at ``base`` (found under the old name for a
    rename), the after side is the file on disk, so ``disk_side`` is always ``"after"``.
    Added, deleted, type-changed and unmerged entries, submodules, symbolic links and binary
    files (a NUL in the first 8000 bytes of either side, as in git) are reported as skipped.

    ``repo_root`` may be a directory inside the work tree: only changes below it are loaded
    and paths are relative to it.

    git runs without a shell, with ``GIT_OPTIONAL_LOCKS=0`` so that it never writes to the
    repository, with C-locale messages, and without the ``GIT_*`` variables that could
    point it at a different repository or index, which is what a hook's environment holds.
    Raises :class:`GitError` carrying git's stderr when git fails, for instance because
    ``repo_root`` is not in a repository or ``base`` does not name a commit.
    """
    root = os.fspath(repo_root)
    if not base or base.startswith("-"):
        raise GitError(f"not a revision: {base!r}")
    # Outside a repository ``git diff`` quietly turns into ``git diff --no-index``, so the
    # work tree is checked for first.
    if _git(root, "rev-parse", "--is-inside-work-tree").strip() != b"true":
        raise GitError(f"not inside a git work tree: {root}")
    listing = _git(root, "diff", "--name-status", "-z", "-M", "--relative", base, "--")
    fields = listing.split(b"\0")
    changes: list[FileChange] = []
    skipped: list[Skipped] = []
    i = 0
    while i < len(fields) - 1:
        status = _text(fields[i])
        width = 3 if status[:1] in ("R", "C") else 2
        if not status or i + width > len(fields) - 1:
            raise GitError(f"unexpected output from git diff --name-status: {fields[i]!r}")
        old_path = _text(fields[i + 1])
        path = _text(fields[i + width - 1])
        i += width
        outcome = _change_from_git_entry(root, base, status, old_path, path)
        if isinstance(outcome, Skipped):
            skipped.append(outcome)
        else:
            changes.append(outcome)
    return changes, skipped


def _change_from_git_entry(
    root: str, base: str, status: str, old_path: str, path: str
) -> FileChange | Skipped:
    code = status[:1]
    if code in _GIT_STATUS_REASONS:
        return Skipped(path, _GIT_STATUS_REASONS[code])
    if code not in ("M", "R", "C"):
        return Skipped(path, "unsupported_status", status)
    location = _on_disk(root, path)
    if os.path.islink(location):
        return Skipped(path, "symlink")
    if os.path.isdir(location):
        return Skipped(path, "submodule")
    try:
        after = _read(location)
    except OSError as err:
        return Skipped(path, "unreadable", str(err))
    if _is_binary(after):
        return Skipped(path, "binary")
    before = _git(root, "show", f"{base}:./{old_path}")
    if _is_binary(before):
        return Skipped(path, "binary")
    before_ranges, after_ranges = changed_line_ranges(before, after)
    return FileChange(
        path=path,
        old_path=old_path,
        before=before,
        after=after,
        before_ranges=before_ranges,
        after_ranges=after_ranges,
        disk_side="after",
    )


def _git(root: str, *args: str) -> bytes:
    """Run ``git -C root args`` and return its stdout; raise :class:`GitError` on failure."""
    try:
        done = subprocess.run(
            ["git", "-C", root, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_git_environment(),
            check=False,
        )
    except OSError as err:
        raise GitError(f"cannot run git: {err}") from err
    if done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip()
        raise GitError(message or f"git {args[0]} exited with status {done.returncode}")
    return done.stdout


def _git_environment() -> dict[str, str]:
    """The caller's environment minus what would make git's answer depend on it.

    Variables such as ``GIT_DIR`` and ``GIT_INDEX_FILE`` are set while a hook runs and would
    redirect ``git -C`` to the hook's repository and index; others change what git prints.
    Those that only say where git and its configuration live are kept, because a setup may
    need them for git to work at all (``safe.directory`` passed through ``GIT_CONFIG_COUNT``).
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("GIT_")
        or name in _GIT_ENV_KEPT
        or name.startswith(_GIT_ENV_KEPT_PREFIXES)
    }
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["LC_ALL"] = "C"
    return env


def _unsafe_path(root: str, path: str) -> str:
    """Why ``path`` must not be opened below ``root``, or ``""`` if it may.

    The lexical checks apply POSIX and Windows rules on every platform: a patch is foreign
    input, and one that is harmless here should not turn harmful when the same repository is
    checked on another system.
    """
    if not path or "\0" in path:
        return "empty or malformed path"
    if path.startswith(("/", "\\")) or ntpath.splitdrive(path)[0]:
        return "absolute path"
    if ".." in re.split(r"[/\\]", path):
        return "path has a '..' component"
    real_root = os.path.realpath(root)
    real = os.path.realpath(_on_disk(root, path))
    try:
        inside = os.path.commonpath([real_root, real]) == real_root
    except ValueError:
        inside = False
    return "" if inside else "path leaves the repository through a symbolic link"


def _on_disk(root: str, path: str) -> str:
    return os.path.join(root, *path.split("/"))


def _read(location: str) -> bytes:
    with open(location, "rb") as handle:
        return handle.read()


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:_BINARY_SNIFF_BYTES]


# ---------------------------------------------------------------------------
# Lines and text
# ---------------------------------------------------------------------------


def _split_lines(data: bytes) -> tuple[list[bytes], bool]:
    """Lines of ``data`` without their ``\\n``, and whether the last one lacks it."""
    lines = data.split(b"\n")
    last = lines.pop()
    if last:
        lines.append(last)
    return lines, bool(last)


def _comparison_lines(data: bytes) -> list[bytes]:
    """Lines as :func:`changed_line_ranges` compares them: no terminator, no ``\\r``."""
    return [_strip_cr(line) for line in _split_lines(data)[0]]


def _terminated_lines(data: bytes) -> list[bytes]:
    """Lines with their ``\\n`` kept, so that joining them gives ``data`` back."""
    lines, open_end = _split_lines(data)
    terminated = [line + b"\n" for line in lines]
    if open_end:
        terminated[-1] = lines[-1]
    return terminated


def _strip_cr(line: bytes) -> bytes:
    return line[:-1] if line.endswith(b"\r") else line


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")
