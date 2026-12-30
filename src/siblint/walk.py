"""Source-file discovery: which files of a repository siblint reads.

:func:`iter_source_files` walks a directory tree and returns the files worth
indexing, together with the files it left out on purpose and why.  The walk

* honours ``.gitignore`` at every level and ``.git/info/exclude`` with git's
  own matching rules (:class:`GitIgnore`) but never runs git, so a checkout, an
  exported tarball and a scratch copy of the same tree give the same answer;
* never follows symbolic links and stays out of ``.git``, ``.siblint`` and
  nested repositories;
* reports, rather than returns, files that cannot hold a sibling site worth
  showing: binaries, oversized files and generated, vendored or minified code
  (:func:`classify_generated`).

Fidelity to git
---------------
The matcher follows what git does (``dir.c`` and ``wildmatch.c``), which is
not always what gitignore(5) says.  Two examples: ``a**/b`` matches ``ab`` and
``ax/y/b``, because git compares the literal head of a pattern separately and
then sees the ``**`` at the start of what is left; and ``[[:space:]]`` does not
match a vertical tab.  Paths and patterns are compared as bytes, so ``?`` and a
bracket expression match one byte, not one character.  The test-suite checks
the walk against ``git ls-files`` on generated trees.

Where the walk deliberately differs from git:

* only the repository's own rules are read; the user's global excludes
  (``core.excludesFile``, ``$XDG_CONFIG_HOME/git/ignore``) are not;
* the index is not read either, so a tracked file that matches an ignore
  pattern is omitted although git keeps tracking it;
* ``core.ignoreCase`` is not read: matching is always case-sensitive;
* any subdirectory with a ``.git`` entry counts as a nested repository, where
  git also requires that entry to be a valid repository.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from operator import attrgetter

from siblint.langs import spec_for_path

__all__ = [
    "HEAD_BYTES",
    "GitIgnore",
    "SkippedFile",
    "SourceFile",
    "WalkOptions",
    "classify_generated",
    "is_binary",
    "iter_source_files",
]

#: How much of a file is read to decide whether it is binary or generated.
HEAD_BYTES = 8192


@dataclass(frozen=True)
class WalkOptions:
    """What :func:`iter_source_files` leaves out."""

    max_file_size: int = 1_000_000  # bytes; larger files are skipped ("too_large")
    include_generated: bool = False  # when False, generated/vendored/minified files are skipped
    #: Extra gitignore-syntax lines, applied as if appended to the root ``.gitignore``.
    extra_excludes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceFile:
    """A file to index."""

    path: str  # repository-relative, POSIX separators
    abspath: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class SkippedFile:
    """A supported file that was left out, and why."""

    path: str
    reason: str  # "too_large", "binary", "generated", "vendored", "minified" or "unreadable"


# -- gitignore patterns ------------------------------------------------------

_SLASH = ord("/")
_BACKSLASH = ord("\\")
_STAR_CHAR = ord("*")
_QUESTION = ord("?")
_LBRACKET = ord("[")
_RBRACKET = ord("]")
_DASH = ord("-")
_COLON = ord(":")
_SPACE = ord(" ")
_GLOB_SPECIAL = b"*?[\\"

_UPPER = range(0x41, 0x5B)
_LOWER = range(0x61, 0x7B)
_DIGIT = range(0x30, 0x3A)
# git's own ASCII-only ctype tables, not the C library's: no locale, and
# "space" has neither vertical tab nor form feed.
_POSIX_CLASSES: dict[bytes, frozenset[int]] = {
    b"alnum": frozenset((*_UPPER, *_LOWER, *_DIGIT)),
    b"alpha": frozenset((*_UPPER, *_LOWER)),
    b"blank": frozenset(b" \t"),
    b"cntrl": frozenset((*range(0x20), 0x7F)),
    b"digit": frozenset(_DIGIT),
    b"graph": frozenset(range(0x21, 0x7F)),
    b"lower": frozenset(_LOWER),
    b"print": frozenset(range(0x20, 0x7F)),
    b"punct": frozenset(b"!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"),
    b"space": frozenset(b" \t\n\r"),
    b"upper": frozenset(_UPPER),
    b"xdigit": frozenset(b"0123456789abcdefABCDEF"),
}

# Pieces of a translated pattern: one fixed byte, or one of the three stars.
_FIXED = 0  # a literal, "?" or a bracket expression
_STAR = 1  # "*": any run of bytes within one path component
_DIRS = 2  # "**/": nothing, or any run of bytes that ends in a slash
_ANY = 3  # "**": any run of bytes
_GREEDY = {_STAR: rb"[^/]*", _DIRS: rb"(?:.*/)?", _ANY: rb".*"}
_LAZY = {_STAR: rb"[^/]*?", _DIRS: rb"(?:.*?/)??", _ANY: rb".*?"}


def _parse_class(pat: bytes, i: int) -> tuple[bytes, int] | None:
    """Translate the bracket expression whose ``[`` is at ``pat[i - 1]``.

    Returns its regex and the index just past the closing ``]``.  The result is
    ``None`` if the expression is unterminated, names an unknown ``[:class:]``
    or cannot match any byte; git then fails the whole pattern.
    """
    n = len(pat)
    negated = i < n and pat[i] in b"!^"
    if negated:
        i += 1
    member = bytearray(256)
    first = i  # a "]" here is a member, not the end
    low = 0  # previous literal, the low end of a range if "-" follows; 0 if none
    while True:
        if i >= n:
            return None
        c = pat[i]
        if c == _RBRACKET and i > first:
            break
        if c == _BACKSLASH:
            i += 1
            if i >= n:
                return None
            low = pat[i]
            member[low] = 1
        elif c == _DASH and low and i + 1 < n and pat[i + 1] != _RBRACKET:
            i += 1
            high = pat[i]
            if high == _BACKSLASH:
                i += 1
                if i >= n:
                    return None
                high = pat[i]
            for byte in range(low, high + 1):
                member[byte] = 1
            low = 0
        elif c == _LBRACKET and pat.startswith(b":", i + 1):
            end = pat.find(b"]", i + 2)
            if end < 0:
                return None
            if end == i + 2 or pat[end - 1] != _COLON:
                # Not "[:name:]" after all: the "[" is an ordinary member.
                low = c
                member[c] = 1
            else:
                named = _POSIX_CLASSES.get(pat[i + 2 : end - 1])
                if named is None:
                    return None
                for byte in named:
                    member[byte] = 1
                low = 0
                i = end
        else:
            low = c
            member[c] = 1
        i += 1
    if negated:
        for byte in range(256):
            member[byte] ^= 1
    member[_SLASH] = 0  # a bracket expression never matches the separator
    runs: list[bytes] = []
    byte = 0
    while byte < 256:
        if not member[byte]:
            byte += 1
            continue
        last = byte
        while last < 255 and member[last + 1]:
            last += 1
        runs.append(b"\\x%02x" % byte if last == byte else b"\\x%02x-\\x%02x" % (byte, last))
        byte = last + 1
    if not runs:
        return None
    return b"[" + b"".join(runs) + b"]", i + 1


def _translate(pat: bytes, anchored: bool) -> bytes | None:
    """Regex source that matches what git's ``wildmatch`` matches for ``pat``.

    An ``anchored`` pattern is matched against a path, where ``*`` and ``?``
    stop at ``/`` and ``**`` may span directories; any other pattern is matched
    against a single name, where ``**`` is an ordinary ``*``.  Returns ``None``
    for a pattern that cannot match anything.
    """
    n = len(pat)
    # git compares everything before the first special byte literally and hands
    # only the rest to wildmatch, which therefore sees a "**" at that position
    # as starting the pattern even when no slash precedes it.
    head = next((i for i, c in enumerate(pat) if c in _GLOB_SPECIAL), n)
    pieces: list[tuple[int, bytes]] = []
    i = 0
    while i < n:
        c = pat[i]
        if c == _STAR_CHAR:
            end = i + 1
            while end < n and pat[end] == _STAR_CHAR:
                end += 1
            kind = _STAR
            if anchored and end - i > 1 and (i == head or pat[i - 1] == _SLASH):
                if end == n or pat.startswith(b"\\/", end):
                    kind = _ANY
                elif pat[end] == _SLASH:
                    kind = _DIRS
                    end += 1
            pieces.append((kind, b""))
            i = end
        elif c == _QUESTION:
            pieces.append((_FIXED, b"[^/]"))
            i += 1
        elif c == _LBRACKET:
            parsed = _parse_class(pat, i + 1)
            if parsed is None:
                return None
            pieces.append((_FIXED, parsed[0]))
            i = parsed[1]
        else:
            if c == _BACKSLASH:
                i += 1
                if i == n:
                    return None  # a trailing backslash quotes nothing
            pieces.append((_FIXED, re.escape(pat[i : i + 1])))
            i += 1

    # A naive translation backtracks exponentially on patterns such as
    # "*a*a*a*b", which git matches in linear time.  The same economy is safe
    # here: once the text that follows a star has been found at its leftmost
    # position, a later position cannot do better as long as the next star can
    # swallow whatever lies in between, so that stretch is committed with an
    # atomic group.  Only "**" followed by "*" is left to backtrack, because a
    # single star cannot cross the directories a later start would skip.
    out: list[bytes] = []
    i = 0
    while i < len(pieces):
        kind, regex = pieces[i]
        i += 1
        if kind == _FIXED:
            out.append(regex)
            continue
        start = i
        while i < len(pieces) and pieces[i][0] == _FIXED:
            i += 1
        tail = b"".join(regex for _, regex in pieces[start:i])
        if i == len(pieces) or (kind != _STAR and pieces[i][0] == _STAR):
            out.append(_GREEDY[kind] + tail)
        else:
            out.append(b"(?>" + _LAZY[kind] + tail + b")")
    return b"".join(out)


def _trim_trailing_spaces(line: bytes) -> bytes:
    """Drop trailing spaces, except those quoted with a backslash."""
    if not line.endswith(b" "):
        return line
    cut = -1  # start of the run of unquoted spaces that ends the line, if any
    i = 0
    while i < len(line):
        c = line[i]
        if c == _SPACE:
            if cut < 0:
                cut = i
        else:
            if c == _BACKSLASH:
                i += 1  # the quoted byte is never a trailing space
            cut = -1
        i += 1
    return line if cut < 0 else line[:cut]


@dataclass(frozen=True)
class _Rule:
    """One usable line of an ignore file."""

    regex: bytes
    negated: bool
    dir_only: bool
    anchored: bool  # matched against the path below the ignore file, not the name


def _parse_rule(line: bytes) -> _Rule | None:
    """Compile one line of an ignore file; ``None`` if it can never match."""
    if not line or line.startswith(b"#"):
        return None
    if line.endswith(b"\r"):
        line = line[:-1]
    line = _trim_trailing_spaces(line.partition(b"\0")[0])  # git reads a C string
    negated = line.startswith(b"!")
    if negated:
        line = line[1:]
    dir_only = line.endswith(b"/")
    if dir_only:
        line = line[:-1]
    anchored = b"/" in line
    if line.startswith(b"/"):
        line = line[1:]
    regex = _translate(line, anchored) if line else None
    return None if regex is None else _Rule(regex, negated, dir_only, anchored)


#: A set of rules compiled into one alternation, most recent rule first, and
#: the verdict of each alternative indexed by its group number.
_Bucket = tuple[re.Pattern[bytes], tuple[int, ...]]


def _compile_bucket(rules: list[tuple[int, _Rule]]) -> _Bucket | None:
    if not rules:
        return None
    # An alternation takes its first branch that matches, so listing the rules
    # last to first makes ``lastindex`` name the rule git would apply.
    rules = rules[::-1]
    regex = re.compile(b"|".join(b"(" + rule.regex + b")" for _, rule in rules), re.DOTALL)
    return regex, (-1, *(2 * line + (not rule.negated) for line, rule in rules))


def _verdict(bucket: _Bucket | None, subject: bytes) -> int:
    if bucket is None:
        return -1
    match = bucket[0].fullmatch(subject)
    return -1 if match is None else bucket[1][match.lastindex or 0]


@lru_cache(maxsize=256)
def _compile_rules(text: bytes) -> tuple[_Bucket | None, ...] | None:
    """Compile the contents of an ignore file; ``None`` if it has no usable rule.

    The rules are split four ways, by what they are matched against (the name
    or the path) and by whether they apply to directories only, so that an
    entry is tested with at most one regex search per bucket whatever the
    number of rules.  Trees often repeat one ``.gitignore`` in many
    directories; the cache compiles each distinct file once.
    """
    if text.startswith(b"\xef\xbb\xbf"):
        text = text[3:]
    buckets: tuple[list[tuple[int, _Rule]], ...] = ([], [], [], [])
    for line, raw in enumerate(text.split(b"\n")):
        rule = _parse_rule(raw)
        if rule is not None:
            buckets[2 * rule.dir_only + rule.anchored].append((line, rule))
    if not any(buckets):
        return None
    return tuple(_compile_bucket(bucket) for bucket in buckets)


class GitIgnore:
    """Ignore rules with git's matching and precedence.

    A matcher is an immutable stack of pattern lists, one per ignore file.
    :meth:`with_patterns` returns a matcher with one more list on top; lists
    must be added outermost first (``.git/info/exclude``, then the root
    ``.gitignore``, then those of the directories below it), because a later
    list overrides an earlier one and, within a list, a later line overrides an
    earlier one.  A list applies only to paths below the directory it was read
    from, so one matcher can hold the lists of unrelated directories.
    """

    __slots__ = ("_lists",)

    def __init__(self) -> None:
        self._lists: tuple[tuple[bytes, tuple[_Bucket | None, ...]], ...] = ()

    def with_patterns(self, base_dir: str, text: str | bytes) -> GitIgnore:
        """A matcher that also applies ``text``, the ignore file of ``base_dir``.

        ``base_dir`` is relative to the root with POSIX separators, ``""`` for
        the root itself; patterns with a slash are anchored there.  ``text`` is
        the content of the file: one pattern per line, with the comment, quoting
        and negation rules of gitignore(5).
        """
        data = os.fsencode(text) if isinstance(text, str) else text
        buckets = _compile_rules(data)
        if buckets is None:
            return self
        base = os.fsencode(base_dir.strip("/"))
        extended = GitIgnore()
        extended._lists = (*self._lists, (base + b"/" if base else base, buckets))
        return extended

    def is_ignored(self, relpath: str, is_dir: bool) -> bool:
        """Whether git would ignore ``relpath``, a root-relative POSIX path.

        Like git, this ignores everything below an ignored directory, whatever
        the rules say about the entries inside it: a negated pattern cannot
        bring back a file whose parent is excluded.
        """
        path = os.fsencode(relpath)
        start = 0
        cut = path.find(b"/")
        while cut >= 0:
            if self._matches(path[:cut], path[start:cut], True):
                return True
            start = cut + 1
            cut = path.find(b"/", start)
        return self._matches(path, path[start:], is_dir)

    def _matches(self, path: bytes, name: bytes, is_dir: bool) -> bool:
        """Verdict of the rules on ``path`` itself, whose last component is ``name``.

        The parents are not examined; the walk has already cleared them.
        """
        for base, (names, paths, dir_names, dir_paths) in reversed(self._lists):
            if not path.startswith(base):
                continue
            rest = path[len(base) :]
            verdict = max(_verdict(names, name), _verdict(paths, rest))
            if is_dir:
                verdict = max(verdict, _verdict(dir_names, name), _verdict(dir_paths, rest))
            if verdict >= 0:
                return verdict % 2 == 1
        return False


# -- generated, vendored and minified files ----------------------------------

_VENDORED_DIRS = frozenset(
    {
        "vendor",
        "vendors",
        "node_modules",
        "bower_components",
        "third_party",
        "third-party",
        "thirdparty",
        "site-packages",
        ".venv",
        "venv",
        ".tox",
        ".eggs",
        "__pycache__",
        "dist",
        "build",
        "out",
        "target",
        ".next",
        ".nuxt",
        "coverage",
    }
)

# Names that only a tool produces.  "*_string.go" (stringer) and "generated.rs"
# are left out on purpose: both are plausible names for hand-written code, and
# real stringer output is caught by its header instead.
_GENERATED_SUFFIXES = (
    ".min.js",
    ".min.mjs",
    ".bundle.js",
    "_pb2.py",
    "_pb2_grpc.py",
    ".pb.go",
    ".pb.gw.go",
    "_generated.go",
    ".gen.go",
    "_gen.go",
    ".generated.ts",
    ".generated.js",
    ".g.ts",
    ".pb.ts",
    "_pb.js",
    "_pb.d.ts",
    ".pb.rs",
)

_HEADER_LINES = 12
_COMMENT_STARTS = (b"#", b"//", b"/*", b"*", b"--", b"<!--")
_GENERATED_MARKERS = (
    b"@generated",
    b"autogenerated",
    b"auto-generated",
    b"automatically generated",
    b"this file is generated",
    b"this file was generated",
)
_GENERATED_BY = re.compile(rb"generated by\W*\w")  # "generated by" and the name of a tool
_HANDS_OFF = (b"do not edit", b"do not modify")

_MINIFIED_LINE = 1000  # a line this long among the first five is not written by hand
_MINIFIED_MIN_BYTES = 2000
_MINIFIED_MEAN_LINE = 300


def _has_generated_header(head: bytes) -> bool:
    """Whether a comment in the first lines of ``head`` declares the file generated.

    Only comment-looking lines count, so that source which merely mentions
    generated code in a string is not taken for generated code itself.
    """
    generated_by = hands_off = False
    for raw in head.split(b"\n", _HEADER_LINES)[:_HEADER_LINES]:
        line = raw.strip().lower()
        if not line.startswith(_COMMENT_STARTS):
            continue
        if any(marker in line for marker in _GENERATED_MARKERS):
            return True
        if b"do not edit" in line and b"code generated" in line:  # the Go convention
            return True
        # "Generated by X" alone also heads files meant to be edited (Django
        # migrations, project scaffolds); it counts only with a warning.
        generated_by = generated_by or _GENERATED_BY.search(line) is not None
        hands_off = hands_off or any(warning in line for warning in _HANDS_OFF)
    return generated_by and hands_off


def _looks_minified(head: bytes) -> bool:
    lines = head.split(b"\n")
    if any(len(line) > _MINIFIED_LINE for line in lines[:5]):
        return True
    if len(head) < _MINIFIED_MIN_BYTES:
        return False
    count = len(lines) if lines[-1] else len(lines) - 1  # no empty line after a final newline
    return len(head) > _MINIFIED_MEAN_LINE * count


def classify_generated(path: str, head: bytes) -> str | None:
    """Why ``path`` is not hand-written source, or ``None`` if it looks like it is.

    ``path`` is repository-relative with POSIX separators and ``head`` the
    first :data:`HEAD_BYTES` of the file.  The answer is ``"vendored"`` (below
    a directory that holds third-party or build output), ``"generated"`` (by
    its name, matched case-insensitively like file extensions are, or by a
    marker in a leading comment) or ``"minified"`` (lines too long to be
    written by hand), tested in that order.
    """
    directory, _, name = path.rpartition("/")
    if directory and not _VENDORED_DIRS.isdisjoint(directory.split("/")):
        return "vendored"
    name = name.lower()
    if (
        name.endswith(_GENERATED_SUFFIXES)
        or name == "bindata.go"
        or (name.startswith("zz_generated") and name.endswith(".go"))
        or _has_generated_header(head)
    ):
        return "generated"
    return "minified" if _looks_minified(head) else None


def is_binary(head: bytes) -> bool:
    """Whether a file starting with ``head`` is binary: it contains a NUL byte."""
    return b"\0" in head


# -- the walk ----------------------------------------------------------------

_DEFAULT_OPTIONS = WalkOptions()
_by_name: Callable[[os.DirEntry[str]], str] = attrgetter("name")
_by_path: Callable[[SourceFile | SkippedFile], str] = attrgetter("path")


def _has_language(path: str) -> bool:
    return spec_for_path(path) is not None


def _read_file(path: str) -> bytes:
    """Contents of the regular file ``path``; empty if it is missing or unreadable."""
    try:
        if not os.path.isfile(path):
            return b""
        with open(path, "rb") as stream:
            return stream.read()
    except OSError:
        return b""


def _read_head(path: str) -> bytes:
    with open(path, "rb") as stream:
        return stream.read(HEAD_BYTES)


def _read_info_exclude(top: str) -> bytes:
    """Contents of the repository's ``info/exclude``; empty if there is none.

    In a linked worktree or a submodule ``.git`` is a file that names the real
    git directory, and a worktree shares ``info/`` with its main repository
    through ``commondir``; both indirections are followed.
    """
    git_dir = os.path.join(top, ".git")
    if not os.path.isdir(git_dir):
        link = _read_file(git_dir)
        if not link.startswith(b"gitdir:"):
            return b""
        git_dir = os.path.join(top, os.fsdecode(link[7:].strip()))
        common = _read_file(os.path.join(git_dir, "commondir")).strip()
        if common:
            git_dir = os.path.join(git_dir, os.fsdecode(common))
    return _read_file(os.path.join(git_dir, "info", "exclude"))


def _examine(
    entry: os.DirEntry[str], path: str, options: WalkOptions
) -> SourceFile | SkippedFile | None:
    """Classify one supported, non-ignored directory entry that is not a directory."""
    try:
        status = entry.stat(follow_symlinks=False)
        if not stat.S_ISREG(status.st_mode):
            return None  # a socket, FIFO or device; reading one could block
        if status.st_size > options.max_file_size:
            return SkippedFile(path, "too_large")
        head = _read_head(entry.path)
    except OSError:
        return SkippedFile(path, "unreadable")
    if is_binary(head):
        return SkippedFile(path, "binary")
    reason = None if options.include_generated else classify_generated(path, head)
    if reason is not None:
        return SkippedFile(path, reason)
    return SourceFile(path, entry.path, status.st_size, status.st_mtime_ns)


def iter_source_files(
    root: str | os.PathLike[str],
    options: WalkOptions = _DEFAULT_OPTIONS,
    supported: Callable[[str], bool] | None = None,
) -> tuple[list[SourceFile], list[SkippedFile]]:
    """Find the source files below ``root``.

    Returns ``(files, skipped)``, both sorted by path.  ``supported`` decides
    from a repository-relative path whether a file is of interest; by default
    it is whether siblint has a grammar for the file's extension.  Unsupported
    and ignored files are left out silently.  A supported file that is too
    large, binary, generated, vendored, minified or unreadable is reported in
    ``skipped`` with that reason, tested in that order; so is a directory that
    cannot be listed.  ``root`` itself must be listable: an ``OSError`` for it
    propagates.

    Ignore files are read from regular files only, so a ``.gitignore`` that is
    a symbolic link is disregarded, as git does.
    """
    if supported is None:
        supported = _has_language
    top = os.path.abspath(os.fspath(root))
    extra = os.fsencode("\n".join(options.extra_excludes))
    files: list[SourceFile] = []
    skipped: list[SkippedFile] = []
    # Directories still to visit: absolute path, path prefix of their entries
    # ("" or "dir/"), and the ignore rules in force above them.
    pending = [(top, "", GitIgnore().with_patterns("", _read_info_exclude(top)))]
    while pending:
        directory, prefix, ignore = pending.pop()
        try:
            with os.scandir(directory) as scan:
                entries = sorted(scan, key=_by_name)
        except OSError:
            if not prefix:
                raise
            skipped.append(SkippedFile(prefix[:-1], "unreadable"))
            continue
        by_name = {entry.name: entry for entry in entries}
        if prefix and ".git" in by_name:
            continue  # a nested repository or submodule: not this repository's code
        rules = b""
        marker = by_name.get(".gitignore")
        if marker is not None and marker.is_file(follow_symlinks=False):
            rules = _read_file(marker.path)
        if not prefix and extra:
            rules += b"\n" + extra
        if rules:
            ignore = ignore.with_patterns(prefix, rules)
        base = os.fsencode(prefix)
        subdirs: list[tuple[str, str, GitIgnore]] = []
        for entry in entries:
            name = entry.name
            if name == ".git":
                continue
            try:
                if entry.is_symlink():
                    continue
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False  # let the stat in _examine report it
            path = prefix + name
            raw_name = os.fsencode(name)
            if is_dir:
                if name != ".siblint" and not ignore._matches(base + raw_name, raw_name, True):
                    subdirs.append((entry.path, path + "/", ignore))
            elif supported(path) and not ignore._matches(base + raw_name, raw_name, False):
                found = _examine(entry, path, options)
                if isinstance(found, SourceFile):
                    files.append(found)
                elif found is not None:
                    skipped.append(found)
        pending.extend(reversed(subdirs))
    files.sort(key=_by_path)
    skipped.sort(key=_by_path)
    return files, skipped
