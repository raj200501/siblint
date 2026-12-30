"""Benchmark miner for siblint.

siblint looks for *sibling sites*: places that carry the same defective pattern
as a diff but were not touched by it.  This script mines the evidence used to
evaluate it from the history of permissively licensed open-source projects:

Benchmark A (multi-site fixes)
    One fix commit that applies the same generalized edit at 2..12 distinct
    sites.  Any one site can serve as the seed and the others as the siblings
    a tool should find.

Benchmark B (follow-up fixes)
    A fix commit C1 and a later fix commit C2 (within 365 days) that applies
    the same generalized edit to code that already existed, untouched, when C1
    was made.  C1 is the seed; the site C2 repaired is the sibling C1 missed.

The miner is deliberately independent of siblint's matcher: it never imports
siblint or tree-sitter and works on ``git`` output and a small regex lexer
only, so that the benchmark cannot inherit the blind spots of the tool it
measures.  Two edits are "the same" when their *generalized edit signatures*
are equal: the token-level delta of a change block in which every name or
literal that also occurs in the surrounding kept code is replaced by a
numbered placeholder.

Pipeline (``clone`` -> ``mine`` -> ``stats`` -> ``freeze``; ``audit`` prints the
seeded sample of frozen cases that ``bench/AUDIT.md`` reviews by hand):

``clone``
    shallow, single-branch clones under ``bench/.cache/repos``.
``mine``
    commit filter -> ``git show -U3`` -> change blocks -> block filters ->
    tokens -> signature -> cases; raw, auditable JSON lines go to
    ``bench/.cache/mined/<project>.{A,B}.jsonl`` next to ``<project>.stats.json``.
``stats``
    per-project and total counts, including every drop reason.
``freeze``
    seeded sample of the mined cases written as self-contained fixtures:
    ``bench/fixtures/cases/{A,B}/<id>.json``, content-addressed file snapshots
    in ``bench/fixtures/blobs``, upstream licenses in
    ``bench/fixtures/THIRD_PARTY`` and ``bench/manifest.json``.  Re-running it
    on the same clones and mined output is byte-for-byte idempotent.

Subject-matter exclusion.  The corpus is restricted to ordinary correctness and
behaviour fixes.  Commits about security topics (vulnerabilities, CVEs,
exploits, sanitization or escaping for safety, cryptography, authentication and
credential handling, malware) are never mined, read into or stored, and no
biology or chemistry project is part of the project list.  This is enforced
mechanically, before any diff is requested from git: a commit is discarded when
its message matches ``EXCLUDED_TOPIC_RE`` or when any path it touches matches
``EXCLUDED_PATH_RE``; snapshot distractor files obey the same path filter.
Both expressions are intentionally broader than strictly necessary: a false
exclusion only costs a benchmark case.

Known limits, by design rather than by accident: the lexer is a best-effort
regex lexer applied to diff fragments (blocks that begin inside a multi-line
string or comment are dropped instead of being mis-tokenized); placeholders are
untyped; and "same signature" is a syntactic notion, so a share of the mined
cases are coincidental look-alikes that only a human audit can remove.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

BENCH_DIR = Path(__file__).resolve().parent
CACHE_DIR = BENCH_DIR / ".cache"
REPOS_DIR = CACHE_DIR / "repos"
MINED_DIR = CACHE_DIR / "mined"
FIXTURES_DIR = BENCH_DIR / "fixtures"
MANIFEST_PATH = BENCH_DIR / "manifest.json"

SEED = 20261230
SINCE = "2021-06-01"
MAX_COMMITS = 8000  # non-merge commits scanned per project, newest first
MAX_FILES_PER_COMMIT = 12  # supported files
MAX_BLOCKS_PER_COMMIT = 40
MAX_BLOCK_LINES = 8  # per side
MIN_SITES, MAX_SITES = 2, 12  # Benchmark A group size
MAX_RENAME_BLOCKS = 6  # an identifier changed in more blocks is a mechanical rename
FOLLOWUP_WINDOW_SECONDS = 365 * 86400
MAX_SIGNATURE_COMMITS = 4  # Benchmark B: a signature must be this rare in a project
CASES_A_PER_PROJECT = 12
CASES_B_PER_PROJECT = 6
SNAPSHOT_MAX_FILES = 24
SNAPSHOT_MAX_BYTES = 120_000  # per-case size that distractor files may fill up
DISTRACTOR_MAX_BYTES = 60_000  # a single distractor file
REQUIRED_MAX_BYTES = 100_000  # touched files alone; larger cases are dropped
FIXTURE_BUDGET_BYTES = 16 * 1024 * 1024
#: Per-case snapshot sizes tried in order until the fixture tree fits the budget.
SNAPSHOT_CAP_SCHEDULE = (120_000, 100_000, 80_000, 60_000, 40_000, 20_000, 0)

EXCLUSION_NOTE = (
    "Commits whose message or touched paths mention security topics (vulnerabilities, "
    "CVEs, exploits, sanitization, cryptography, authentication, credentials, malware) "
    "are filtered out before their diff is read, and no biology or chemistry project is "
    "mined."
)


# --------------------------------------------------------------------------
# Projects
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Project:
    """One upstream project."""

    name: str  # short name used in case ids and cache paths
    slug: str  # GitHub "owner/repo"
    group: str  # language group the project was chosen for
    expected_license: str  # SPDX expression we expect; verified against the clone

    @property
    def url(self) -> str:
        return f"https://github.com/{self.slug}"


PROJECTS: tuple[Project, ...] = (
    Project("pytest", "pytest-dev/pytest", "python", "MIT"),
    Project("scrapy", "scrapy/scrapy", "python", "BSD-3-Clause"),
    Project("rich", "Textualize/rich", "python", "MIT"),
    Project("networkx", "networkx/networkx", "python", "BSD-3-Clause"),
    Project("flask", "pallets/flask", "python", "BSD-3-Clause"),
    Project("httpx", "encode/httpx", "python", "BSD-3-Clause"),
    Project("celery", "celery/celery", "python", "BSD-3-Clause"),
    Project("prettier", "prettier/prettier", "javascript", "MIT"),
    Project("eslint", "eslint/eslint", "javascript", "MIT"),
    Project("vuecore", "vuejs/core", "javascript", "MIT"),
    Project("vite", "vitejs/vite", "javascript", "MIT"),
    Project("chartjs", "chartjs/Chart.js", "javascript", "MIT"),
    Project("datefns", "date-fns/date-fns", "javascript", "MIT"),
    Project("prometheus", "prometheus/prometheus", "go", "Apache-2.0"),
    Project("hugo", "gohugoio/hugo", "go", "Apache-2.0"),
    Project("rclone", "rclone/rclone", "go", "MIT"),
    Project("etcd", "etcd-io/etcd", "go", "Apache-2.0"),
    Project("gin", "gin-gonic/gin", "go", "MIT"),
    Project("cobra", "spf13/cobra", "go", "Apache-2.0"),
    Project("tokio", "tokio-rs/tokio", "rust", "MIT"),
    Project("clap", "clap-rs/clap", "rust", "MIT OR Apache-2.0"),
    Project("nushell", "nushell/nushell", "rust", "MIT"),
    Project("cargo", "rust-lang/cargo", "rust", "MIT OR Apache-2.0"),
    Project("ripgrep", "BurntSushi/ripgrep", "rust", "MIT OR Unlicense"),
)
PROJECT_BY_NAME = {p.name: p for p in PROJECTS}


# --------------------------------------------------------------------------
# Git plumbing
# --------------------------------------------------------------------------


class GitError(RuntimeError):
    """A git command exited with a non-zero status."""


def _git_env(repo: Path) -> dict[str, str]:
    env = dict(os.environ)
    # Fence repository discovery: a missing or broken clone must never make
    # git fall through to an enclosing repository.
    env["GIT_CEILING_DIRECTORIES"] = str(repo.resolve().parent)
    env["LC_ALL"] = "C"
    return env


def _git_command(repo: Path, args: Sequence[str]) -> list[str]:
    return [
        "git",
        "-C",
        str(repo),
        "--literal-pathspecs",
        "-c",
        "core.quotePath=false",
        "-c",
        "color.ui=false",
        "-c",
        "diff.algorithm=myers",
        "-c",
        "diff.noprefix=false",
        "-c",
        "diff.mnemonicPrefix=false",
        *args,
    ]


def git(repo: Path, args: Sequence[str], *, stdin: bytes | None = None) -> bytes:
    """Run a read-only git command inside ``repo`` and return its raw stdout."""
    proc = subprocess.run(
        _git_command(repo, args), input=stdin, capture_output=True, env=_git_env(repo), check=False
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args[:2])} failed in {repo.name}: {detail}")
    return proc.stdout


class BlobReader:
    """Reads file contents through one long-lived ``git cat-file --batch``."""

    def __init__(self, repo: Path) -> None:
        self._proc = subprocess.Popen(
            _git_command(repo, ["cat-file", "--batch"]),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_env(repo),
        )

    def read(self, rev: str, path: str) -> bytes | None:
        """Contents of ``path`` at ``rev``; ``None`` if it is not a blob there."""
        if "\n" in path or self._proc.stdin is None or self._proc.stdout is None:
            return None
        self._proc.stdin.write(f"{rev}:{path}\n".encode())
        self._proc.stdin.flush()
        header = self._proc.stdout.readline().split()
        if len(header) != 3 or not header[2].isdigit():  # "<name> missing"
            return None
        data = self._proc.stdout.read(int(header[2]))
        self._proc.stdout.read(1)
        return data if header[1] == b"blob" else None

    def read_text(self, rev: str, path: str) -> str | None:
        """Like :meth:`read`, decoded; ``None`` for missing or non-UTF-8 files."""
        data = self.read(rev, path)
        if data is None:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def close(self) -> None:
        if self._proc.stdin is not None:
            self._proc.stdin.close()
        self._proc.wait()
        if self._proc.stdout is not None:
            self._proc.stdout.close()

    def __enter__(self) -> BlobReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def clone_is_usable(repo: Path) -> bool:
    """True if ``repo`` holds a clone with a resolvable HEAD."""
    if not (repo / ".git").exists():
        return False
    try:
        return len(git(repo, ["rev-parse", "--verify", "HEAD"]).strip()) == 40
    except (GitError, OSError):
        return False


def clone_project(project: Project, repos_dir: Path, since: str) -> tuple[bool, str]:
    """Shallow-clone one project, retrying once; returns (ok, message)."""
    dest = repos_dir / project.name
    if clone_is_usable(dest):
        return True, "already cloned"
    cmd = [
        "git",
        "clone",
        "--quiet",
        "--single-branch",
        "--no-tags",
        f"--shallow-since={since}",
        project.url,
        str(dest),
    ]
    detail = ""
    for _attempt in range(2):
        if dest.exists():
            shutil.rmtree(dest)
        proc = subprocess.run(cmd, capture_output=True, check=False)
        if proc.returncode == 0 and clone_is_usable(dest):
            return True, "cloned"
        tail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:]
        detail = tail[0] if tail else f"exit status {proc.returncode}"
    if dest.exists():
        shutil.rmtree(dest)
    return False, f"clone failed twice: {detail}"


def head_info(repo: Path) -> tuple[str, str]:
    """(default branch, HEAD sha) of a clone."""
    branch = git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).decode().strip()
    head = git(repo, ["rev-parse", "HEAD"]).decode().strip()
    return branch, head


# --------------------------------------------------------------------------
# Commit and path filters
# --------------------------------------------------------------------------

FIX_RE = re.compile(
    r"\b(?:fix|fixes|fixed|fixing|bug|bugfix|regression|incorrect|incorrectly|wrong|wrongly"
    r"|crash|crashes|panic|broken|off-by-one|mishandle"
    r"|handle\s+(?:\S+\s+){1,6}?correctly|should\s+(?:not\s+)?be)\b",
    re.IGNORECASE,
)

# Security vocabulary.  The first group is the minimum the benchmark design
# asks for; the second widens it to authentication, credential, transport
# security and memory-safety wording so that borderline commits stay out too.
_SECURITY_TERMS = (
    r"cve-|vulnerab|security|exploit|xss|csrf|injection|sanitiz|escap(?:e|ing) html|crypto"
    r"|cipher|encrypt|decrypt|password|credential|secret"
    r"|auth(?:entication|orization)? bypass|malware|overflow attack|dos attack|redos"
)
_SECURITY_EXTRA_TERMS = (
    r"\bauth\b|authenticat|authoriz|oauth|\bsso\b|\bjwt\b|\bsaml\b|\blogin\b|passwd"
    r"|passphrase|private key|api[ _-]?key|access[ _-]?token|bearer|\btls\b|\bssl\b|\bssh\b"
    r"|certificate|\bx\.?509\b|\bhmac\b|\b(?:md5|sha-?1|sha-?256|sha-?512|bcrypt|scrypt"
    r"|argon2|pbkdf2|rsa|ecdsa|ed25519|aes|gpg|pgp)\b|privilege|sandbox"
    r"|(?:path|directory|dir) traversal|denial[ -]of[ -]service|\brce\b"
    r"|remote code execution|arbitrary (?:code|command|file)|use[ -]after[ -]free"
    r"|buffer overflow|memory safety|unsound|ghsa-|\bcwe-|advisory|attack|malicious"
    r"|untrusted|harden|spoof|phishing|tamper|bypass|prototype pollution|open redirect"
    r"|\bssrf\b|\bxxe\b|cross[ -]site|cross[ -]origin|same[ -]origin|\bcors\b|\bcsp\b"
    r"|cookie|redact|html[ -]?escap|shell[ -]?(?:escap|quot)"
    r"|sensitive (?:data|info|header|field|value)|fs\.(?:allow|deny|strict)|virus"
    r"|backdoor|trojan|ransom|keylog|rootkit|obfuscat"
)
_LIFE_SCIENCE_TERMS = (
    r"bioinformatic|genom|protein|molecul|chemi(?:cal|stry)|pathogen|toxin|\bdna\b|\brna\b"
    r"|enzyme|pharma|bacteri|biolog|\bdrug\b"
)
#: A commit whose subject or body matches is outside the corpus (see module docstring).
EXCLUDED_TOPIC_RE = re.compile(
    f"{_SECURITY_TERMS}|{_SECURITY_EXTRA_TERMS}|{_LIFE_SCIENCE_TERMS}", re.IGNORECASE
)

#: Commits that mention a fix but are housekeeping.  Terms are stems anchored
#: at a word start, so "lint" covers "linting" but not "eslint".
NOISE_RE = re.compile(
    r"\b(?:bump|upgrade deps|dependabot|renovate|typo|spelling|lint|clippy|fmt|(?:re)?format"
    r"|prettier --write|rename|refactor|cleanup|docs?(?:\([^)\n]*\))?:|changelog|release"
    r"|version)",
    re.IGNORECASE,
)
_NOISE_SUBJECT_RE = re.compile(r"\s*(?:revert|merge)\b", re.IGNORECASE)

#: A commit touching a path that matches is outside the corpus.
EXCLUDED_PATH_RE = re.compile(
    r"crypto|cipher|security|auth|password|secret|vuln"
    r"|credential|passwd|login|sanitiz|certificate|cookie|sandbox|keyring|keychain|csrf|xss"
    r"|privilege|bioinformat|genom|protein|molecul|chemi"
    r"|(?<![a-z])(?:tls|ssl|ssh|jwt|pki|acl|sso|gpg|pgp|cors|csp|certs?|hmac|md5|sha1|sha256"
    r"|saml|signing)(?![a-z])",
    re.IGNORECASE,
)


def commit_filter_reason(subject: str, body: str) -> str | None:
    """Why a commit message is rejected, or ``None`` if it passes.

    The topic exclusion is checked first so that the statistics show how many
    commits were set aside for subject matter rather than for being noise.
    """
    message = f"{subject}\n{body}"
    if EXCLUDED_TOPIC_RE.search(message):
        return "excluded-topic"
    if not FIX_RE.search(message):
        return "not-a-fix"
    if _NOISE_SUBJECT_RE.match(subject) or NOISE_RE.search(message):
        return "noise"
    return None


def path_is_excluded(path: str) -> bool:
    """True if ``path`` falls under the subject-matter exclusion."""
    return EXCLUDED_PATH_RE.search(path) is not None


# --------------------------------------------------------------------------
# Paths and languages
# --------------------------------------------------------------------------

LANGUAGE_BY_EXTENSION = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
}

_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|testing|__tests__|spec|specs)/"
    r"|_test\.go$|\.(?:test|spec)\.(?:[jt]sx?|[mc]js)$"
    r"|(?:^|/)test_[^/]*\.py$|_test\.py$|(?:^|/)tests\.rs$"
)
_GENERATED_PATH_RE = re.compile(
    r"(?:^|/)(?:vendor|node_modules|third_party|dist|build|generated)/"
    r"|\.min\.js$|_pb2(?:_grpc)?\.py$|\.pb(?:\.gw)?\.go$|(?:^|/)zz_generated[^/]*$"
    r"|[._]gen\.go$"
)
_GENERATED_MARKER_RE = re.compile(r"generated|do not edit", re.IGNORECASE)


def language_for_path(path: str) -> str | None:
    """Language of a supported source file, by extension; ``None`` otherwise."""
    dot = path.rfind(".")
    if dot < 0 or path.startswith('"'):
        return None
    return LANGUAGE_BY_EXTENSION.get(path[dot:])


def is_test_path(path: str) -> bool:
    return _TEST_PATH_RE.search(path) is not None


def is_generated_path(path: str) -> bool:
    """True for vendored or generated files, judged by path alone."""
    return _GENERATED_PATH_RE.search(path) is not None


def has_generated_marker(text: str) -> bool:
    """True if the first ten lines of a file announce that it is generated."""
    head = "\n".join(text.split("\n", 10)[:10])
    return _GENERATED_MARKER_RE.search(head) is not None


# --------------------------------------------------------------------------
# Lexer
# --------------------------------------------------------------------------

IDENT = "IDENT"
NUMBER = "NUMBER"
STRING = "STRING"
OP = "OP"  # operators, punctuation, keywords and language constants
COMMENT = "COMMENT"  # produced by the scanner, never part of a token sequence
HOLE = "HOLE"  # placeholder class inside a signature


class Token(NamedTuple):
    kind: str
    text: str


@dataclass(frozen=True)
class _Lexer:
    master: re.Pattern[str]
    keywords: frozenset[str]
    regex_literals: bool = False  # JavaScript-style /re/ literals
    nested_comments: bool = False  # Rust block comments nest


_NUMBER_CORE = (
    r"0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+"
    r"|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d[\d_]*)?"
)
_NUMBER_LEADING_DOT = r"|\.\d[\d_]*(?:[eE][+-]?\d[\d_]*)?"
_C_COMMENT = r"//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)"
# Quoted strings that end at their closing quote, at the end of the line or at
# the end of the fragment, whichever comes first (fragments may cut a string).
_DQ_LINE = r'"(?:\\[\s\S]|[^"\\\n]+)*+(?:"|(?=\n)|\Z)'
_SQ_LINE = r"'(?:\\[\s\S]|[^'\\\n]+)*+(?:'|(?=\n)|\Z)"


def _compile_lexer(
    *, ws: str, comment: str, string: str, ident: str, ops: str, rust: bool = False
) -> re.Pattern[str]:
    number = _NUMBER_CORE + ("" if rust else _NUMBER_LEADING_DOT)
    op = "|".join(re.escape(o) for o in sorted(ops.split(), key=len, reverse=True))
    lifetime = r"|(?P<lifetime>'[^\W\d]\w*)" if rust else ""
    return re.compile(
        f"(?P<ws>{ws})|(?P<comment>{comment})|(?P<string>{string}){lifetime}"
        f"|(?P<number>(?:{number})(?:[A-Za-z_]\\w*)?)|(?P<ident>{ident})"
        f"|(?P<op>{op}|[\\s\\S])"
    )


_PYTHON = _Lexer(
    master=_compile_lexer(
        ws=r"(?:\s|\\\n)+",
        comment=r"\#[^\n]*",
        string=(
            r"(?:[rRbBuUfF]{1,2})?"
            r'(?:"""(?:\\[\s\S]|[^\\])*?(?:"""|\Z)'
            r"|'''(?:\\[\s\S]|[^\\])*?(?:'''|\Z)"
            f"|{_DQ_LINE}|{_SQ_LINE})"
        ),
        ident=r"[^\W\d]\w*",
        ops="**= //= >>= <<= ... != == <= >= -> := += -= *= /= %= &= |= ^= @= ** // << >>",
    ),
    keywords=frozenset(
        [
            "False",
            "None",
            "True",
            "and",
            "as",
            "assert",
            "async",
            "await",
            "break",
            "class",
            "continue",
            "def",
            "del",
            "elif",
            "else",
            "except",
            "finally",
            "for",
            "from",
            "global",
            "if",
            "import",
            "in",
            "is",
            "lambda",
            "nonlocal",
            "not",
            "or",
            "pass",
            "raise",
            "return",
            "try",
            "while",
            "with",
            "yield",
        ]
    ),
)

_JAVASCRIPT = _Lexer(
    master=_compile_lexer(
        ws=r"\s+",
        comment=_C_COMMENT,
        string=f"{_DQ_LINE}|{_SQ_LINE}|`(?:\\\\[\\s\\S]|[^`\\\\]+)*+(?:`|\\Z)",
        ident=r"\#?(?:[^\W\d]|\$)[\w$]*",
        ops=(
            ">>>= ... === !== **= <<= >>= >>> &&= ||= ??= => == != <= >= && || ?? ?. ++ -- "
            "+= -= *= /= %= &= |= ^= ** << >>"
        ),
    ),
    keywords=frozenset(
        [
            "abstract",
            "as",
            "async",
            "await",
            "break",
            "case",
            "catch",
            "class",
            "const",
            "continue",
            "debugger",
            "declare",
            "default",
            "delete",
            "do",
            "else",
            "enum",
            "export",
            "extends",
            "false",
            "finally",
            "for",
            "function",
            "if",
            "implements",
            "import",
            "in",
            "infer",
            "instanceof",
            "interface",
            "keyof",
            "let",
            "new",
            "null",
            "of",
            "package",
            "private",
            "protected",
            "public",
            "readonly",
            "return",
            "satisfies",
            "static",
            "super",
            "switch",
            "this",
            "throw",
            "true",
            "try",
            "typeof",
            "undefined",
            "var",
            "void",
            "while",
            "with",
            "yield",
        ]
    ),
    regex_literals=True,
)

_GO = _Lexer(
    master=_compile_lexer(
        ws=r"\s+",
        comment=_C_COMMENT,
        string=f"{_DQ_LINE}|`[^`]*(?:`|\\Z)|{_SQ_LINE}",
        ident=r"[^\W\d]\w*",
        ops="<<= >>= &^= ... && || <- ++ -- == != <= >= := += -= *= /= %= &= |= ^= << >> &^",
    ),
    keywords=frozenset(
        [
            "break",
            "case",
            "chan",
            "const",
            "continue",
            "default",
            "defer",
            "else",
            "fallthrough",
            "for",
            "func",
            "go",
            "goto",
            "if",
            "import",
            "interface",
            "map",
            "package",
            "range",
            "return",
            "select",
            "struct",
            "switch",
            "type",
            "var",
            "nil",
            "true",
            "false",
            "iota",
        ]
    ),
)

_RUST = _Lexer(
    master=_compile_lexer(
        ws=r"\s+",
        comment=_C_COMMENT,
        string=(
            r'b?r(?P<hashes>\#*)"[\s\S]*?(?:"(?P=hashes)|\Z)'
            r'|b?"(?:\\[\s\S]|[^"\\]+)*+(?:"|\Z)'
            r"|b?'(?:\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F_]{1,8}\}|[\s\S])|[^'\\\n])'"
        ),
        ident=r"(?:r\#)?[^\W\d]\w*",
        ops="<<= >>= ... ..= :: -> => == != <= >= && || += -= *= /= %= ^= &= |= << >> ..",
        rust=True,
    ),
    keywords=frozenset(
        [
            "as",
            "async",
            "await",
            "break",
            "const",
            "continue",
            "crate",
            "dyn",
            "else",
            "enum",
            "extern",
            "false",
            "fn",
            "for",
            "if",
            "impl",
            "in",
            "let",
            "loop",
            "match",
            "mod",
            "move",
            "mut",
            "pub",
            "ref",
            "return",
            "self",
            "Self",
            "static",
            "struct",
            "super",
            "trait",
            "true",
            "type",
            "unsafe",
            "use",
            "where",
            "while",
        ]
    ),
    nested_comments=True,
)

_LEXERS = {
    "python": _PYTHON,
    "javascript": _JAVASCRIPT,
    "typescript": _JAVASCRIPT,
    "go": _GO,
    "rust": _RUST,
}
_GROUP_KIND = {
    "comment": COMMENT,
    "string": STRING,
    "lifetime": IDENT,
    "number": NUMBER,
    "ident": IDENT,
    "op": OP,
}

_JS_REGEX_RE = re.compile(r"/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[A-Za-z]*")
# Words after which a "/" starts a regular expression rather than a division.
_JS_REGEX_PRECEDERS = frozenset(
    [
        "return",
        "typeof",
        "instanceof",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "case",
        "do",
        "else",
        "yield",
        "await",
    ]
)
_NESTED_COMMENT_RE = re.compile(r"/\*|\*/")


def _regex_allowed(prev_kind: str, prev_text: str) -> bool:
    if not prev_kind:
        return True
    if prev_kind == OP:
        return prev_text not in (")", "]", "}", "++", "--")
    return prev_kind == IDENT and prev_text in _JS_REGEX_PRECEDERS


def _nested_comment_end(text: str, start: int) -> int:
    depth = 0
    for m in _NESTED_COMMENT_RE.finditer(text, start):
        depth += 1 if m.group() == "/*" else -1
        if depth == 0:
            return m.end()
    return len(text)


def scan(text: str, language: str) -> list[tuple[str, int, int]]:
    """Lex ``text`` into ``(kind, start, end)`` spans, comments included.

    Every character belongs to whitespace or to exactly one span, so the
    scanner never fails; anything it does not recognise becomes a one-character
    ``OP``.  Keywords are still ``IDENT`` here; :func:`tokenize` reclassifies them.
    """
    lexer = _LEXERS[language]
    match = lexer.master.match
    out: list[tuple[str, int, int]] = []
    pos = 0
    n = len(text)
    prev_kind = ""
    prev_text = ""
    if lexer.regex_literals and text.startswith("#!"):
        pos = text.find("\n")
        pos = n if pos < 0 else pos
        out.append((COMMENT, 0, pos))
    while pos < n:
        m = match(text, pos)
        if m is None:  # unreachable: the last alternative matches any character
            break
        group = m.lastgroup or "op"
        end = m.end()
        if group == "ws":
            pos = end
            continue
        kind = _GROUP_KIND[group]
        if kind == OP and lexer.regex_literals and text[pos] == "/":
            if _regex_allowed(prev_kind, prev_text):
                literal = _JS_REGEX_RE.match(text, pos)
                if literal is not None:
                    kind, end = STRING, literal.end()
        elif kind == COMMENT:
            if lexer.nested_comments and text.startswith("/*", pos):
                end = _nested_comment_end(text, pos)
            out.append((COMMENT, pos, end))
            pos = end
            continue
        out.append((kind, pos, end))
        prev_kind, prev_text = kind, text[pos:end]
        pos = end
    return out


def tokenize(text: str, language: str) -> list[Token]:
    """Token sequence of a source fragment, without comments.

    Identifiers that are keywords of ``language`` are tagged ``OP`` so that they
    always stay concrete in a signature.
    """
    keywords = _LEXERS[language].keywords
    tokens: list[Token] = []
    for kind, start, end in scan(text, language):
        if kind == COMMENT:
            continue
        word = text[start:end]
        if kind == IDENT and word in keywords:
            kind = OP
        tokens.append(Token(kind, word))
    return tokens


Span = tuple[int, int]  # 1-based inclusive line range


def protected_spans(text: str, language: str) -> tuple[list[Span], list[Span]]:
    """Line ranges of a whole file that a fragment lexer must not look into.

    Returns ``(multiline, imports)``: the spans of string and comment tokens
    that cover more than one line, and the spans of import-like statements
    (``import``/``from``, ``use``, ``export ... from``), including their
    continuation lines.
    """
    spans = scan(text, language)
    multiline: list[Span] = []
    # Significant tokens as (kind, text, first line, last line, starts its line).
    tokens: list[tuple[str, str, int, int, bool]] = []
    line = 1
    cursor = 0
    last_line = 0
    for kind, start, end in spans:
        line += text.count("\n", cursor, start)
        extra = text.count("\n", start, end)
        if extra and kind in (STRING, COMMENT):
            multiline.append((line, line + extra))
        if kind != COMMENT:
            tokens.append((kind, text[start:end], line, line + extra, line != last_line))
            last_line = line + extra
        line += extra
        cursor = end
    return multiline, _import_spans(tokens, language)


def _import_spans(tokens: Sequence[tuple[str, str, int, int, bool]], language: str) -> list[Span]:
    out: list[Span] = []
    n = len(tokens)
    i = 0
    while i < n:
        kind, word, first, _last, starts_line = tokens[i]
        if kind != IDENT or not starts_line:
            i += 1
            continue
        j = i
        if language == "rust" and word == "pub":
            # ``pub use`` / ``pub(crate) use``: skip the visibility.
            j += 1
            if j < n and tokens[j][1] == "(":
                while j < n and tokens[j][1] != ")":
                    j += 1
                j += 1
            if j >= n or tokens[j][2] != first:
                i += 1
                continue
            word = tokens[j][1]
        end = -1
        if language == "python" and word in ("import", "from"):
            end = _statement_end(tokens, j, stop_at_line_end=True)
        elif language == "rust" and word == "use":
            end = _statement_end(tokens, j, terminator=";")
        elif language == "go" and word == "import":
            end = _statement_end(tokens, j, stop_at_line_end=True)
        elif language in ("javascript", "typescript") and word in ("import", "export"):
            nxt = tokens[j + 1][1] if j + 1 < n else ""
            is_reexport = word == "export" and nxt in ("{", "*")
            if (word == "import" and nxt not in ("(", ".")) or is_reexport:
                end = _statement_end(tokens, j, terminator=";", stop_at_string=True)
                if is_reexport and not any(t[1] == "from" for t in tokens[j : end + 1]):
                    end = -1
        if end < 0:
            i += 1
            continue
        out.append((first, tokens[end][3]))
        i = end + 1
    return out


def _statement_end(
    tokens: Sequence[tuple[str, str, int, int, bool]],
    start: int,
    *,
    terminator: str = "",
    stop_at_line_end: bool = False,
    stop_at_string: bool = False,
) -> int:
    """Index of the last token of the statement that begins at ``start``."""
    depth = 0
    n = len(tokens)
    i = start
    while i < n:
        kind, word, _first, last, _starts = tokens[i]
        if kind == OP:
            if word in ("(", "[", "{"):
                depth += 1
            elif word in (")", "]", "}"):
                depth -= 1
            elif word == terminator and depth <= 0:
                return i
        if depth <= 0:
            if stop_at_string and kind == STRING:
                return i
            if stop_at_line_end and (i + 1 >= n or tokens[i + 1][2] > last):
                return i
        i += 1
    return n - 1


def starts_inside(spans: Sequence[Span], line: int) -> bool:
    """True if ``line`` continues a span that began on an earlier line."""
    return any(first < line <= last for first, last in spans)


def covered_by(spans: Sequence[Span], start: int, count: int) -> bool:
    """True if the lines ``[start, start + count)`` all lie inside ``spans``.

    An empty range (a pure insertion before line ``start``) counts as covered
    when the insertion point is strictly inside a span.
    """
    if count == 0:
        return starts_inside(spans, start)
    return all(
        any(first <= line <= last for first, last in spans) for line in range(start, start + count)
    )


# --------------------------------------------------------------------------
# Diff parsing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Block:
    """A maximal run of consecutive ``-``/``+`` lines of one hunk.

    ``old_start`` is the 1-based line of the first removed line in the parent
    file; for a pure insertion it is the line after which the text is inserted
    plus one and ``old_count`` is 0.  ``new_start``/``new_count`` mirror this on
    the new side.  Replacing ``old_count`` lines at ``old_start`` of the parent
    by ``added`` reproduces the block.
    """

    path: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    removed: tuple[str, ...]
    added: tuple[str, ...]
    before: tuple[str, ...]  # up to 3 context lines above, from the hunk
    after: tuple[str, ...]  # up to 3 context lines below, from the hunk
    removed_no_eol: bool = False  # last removed line had no trailing newline
    added_no_eol: bool = False  # last added line has no trailing newline


@dataclass(frozen=True)
class FileDiff:
    """All change blocks of one file in one commit."""

    path: str
    status: str  # "modified", "added", "deleted" or "binary"
    blocks: tuple[Block, ...]


_HUNK_RE = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_CONTEXT_LINES = 3


def _path_from_header(header: str) -> str | None:
    """Path from ``diff --git a/<p> b/<p>`` (both sides equal without renames)."""
    prefix = "diff --git "
    if not header.startswith(prefix):
        return None
    rest = header[len(prefix) :]
    size = (len(rest) - 5) // 2
    if size <= 0:
        return None
    path = rest[2 : 2 + size]
    return path if rest == f"a/{path} b/{path}" else None


def _blocks_from_hunk(
    path: str, old_no: int, new_no: int, body: Sequence[tuple[str, str]]
) -> list[Block]:
    blocks: list[Block] = []
    n = len(body)
    i = 0
    while i < n:
        tag = body[i][0]
        if tag == " ":
            old_no += 1
            new_no += 1
            i += 1
            continue
        if tag == "\\":  # "\ No newline at end of file" after a context line
            i += 1
            continue
        start = i
        removed: list[str] = []
        added: list[str] = []
        removed_no_eol = added_no_eol = False
        last = ""
        while i < n and body[i][0] != " ":
            tag, text = body[i]
            if tag == "-":
                removed.append(text)
                last = tag
            elif tag == "+":
                added.append(text)
                last = tag
            elif last == "-":
                removed_no_eol = True
            elif last == "+":
                added_no_eol = True
            i += 1
        before: list[str] = []
        k = start - 1
        while k >= 0 and body[k][0] == " " and len(before) < _CONTEXT_LINES:
            before.append(body[k][1])
            k -= 1
        before.reverse()
        after: list[str] = []
        k = i
        while k < n and body[k][0] in (" ", "\\") and len(after) < _CONTEXT_LINES:
            if body[k][0] == " ":
                after.append(body[k][1])
            k += 1
        blocks.append(
            Block(
                path=path,
                old_start=old_no,
                old_count=len(removed),
                new_start=new_no,
                new_count=len(added),
                removed=tuple(removed),
                added=tuple(added),
                before=tuple(before),
                after=tuple(after),
                removed_no_eol=removed_no_eol,
                added_no_eol=added_no_eol,
            )
        )
        old_no += len(removed)
        new_no += len(added)
    return blocks


def parse_file_diff(section: str) -> FileDiff | None:
    """Parse one ``diff --git`` section of unified ``git show``/``git diff`` output.

    Hunk bodies are consumed by the line counts of their headers, never by
    sniffing prefixes, so removed lines that happen to start with ``-- `` or
    ``++ `` cannot be mistaken for file headers.  Returns ``None`` when the path
    cannot be recovered (git quoted it).
    """
    lines = section.split("\n")
    path = _path_from_header(lines[0])
    if path is None:
        return None
    status = "modified"
    blocks: list[Block] = []
    n = len(lines)
    i = 1
    while i < n:
        line = lines[i]
        i += 1
        m = _HUNK_RE.match(line)
        if m is None:
            if line.startswith("new file mode"):
                status = "added"
            elif line.startswith("deleted file mode"):
                status = "deleted"
            elif line.startswith(("Binary files ", "GIT binary patch")):
                status = "binary"
            continue
        old_len = 1 if m[2] is None else int(m[2])
        new_len = 1 if m[4] is None else int(m[4])
        # With a zero count the header names the line *before* the change.
        old_no = int(m[1]) + (0 if old_len else 1)
        new_no = int(m[3]) + (0 if new_len else 1)
        body: list[tuple[str, str]] = []
        while i < n and (old_len > 0 or new_len > 0):
            tag = lines[i][:1]
            if tag == "-":
                old_len -= 1
            elif tag == "+":
                new_len -= 1
            elif tag != "\\":
                tag = " "
                old_len -= 1
                new_len -= 1
            body.append((tag, lines[i][1:]))
            i += 1
        if i < n and lines[i].startswith("\\"):
            body.append(("\\", lines[i][1:]))
            i += 1
        blocks.extend(_blocks_from_hunk(path, old_no, new_no, body))
    return FileDiff(path, status, tuple(blocks))


_SECTION_SPLIT_RE = re.compile(rb"^(?=diff --git )", re.MULTILINE)


def parse_diff(raw: bytes) -> tuple[list[FileDiff], int]:
    """Parse a whole patch; returns the file diffs and the number of sections skipped.

    Sections that are not valid UTF-8 or whose path git had to quote are
    skipped: their lines could not be compared byte-for-byte later on.
    """
    diffs: list[FileDiff] = []
    skipped = 0
    for section in _SECTION_SPLIT_RE.split(raw):
        if not section.startswith(b"diff --git "):
            continue
        try:
            parsed = parse_file_diff(section.decode("utf-8"))
        except UnicodeDecodeError:
            parsed = None
        if parsed is None:
            skipped += 1
        else:
            diffs.append(parsed)
    return diffs, skipped


# --------------------------------------------------------------------------
# Block filters
# --------------------------------------------------------------------------

_IMPORT_LINE_RES = {
    "python": re.compile(r"\s*(?:import\s+\S|from\s+\S+\s+import\b)"),
    "javascript": re.compile(
        r"\s*(?:import\b(?!\s*\()|export\s+(?:\*|\{[^}]*\})\s*from\b"
        r"|(?:const|let|var)\s+[^=]+=\s*require\s*\(|require\s*\()"
    ),
    "go": re.compile(r"\s*(?:import\b|package\s+\w+|(?:[\w.]+\s+)?\"[^\"]*\"\s*$)"),
    "rust": re.compile(r"\s*(?:(?:pub(?:\([^)]*\))?\s+)?(?:use\s|mod\s+\w+\s*;)|extern\s+crate\b)"),
}
_IMPORT_LINE_RES["typescript"] = _IMPORT_LINE_RES["javascript"]


def is_import_only(removed: Sequence[str], added: Sequence[str], language: str) -> bool:
    """True if every non-blank changed line is an import/use/require/package line."""
    pattern = _IMPORT_LINE_RES[language]
    lines = [line for line in (*removed, *added) if line.strip()]
    return bool(lines) and all(pattern.match(line) for line in lines)


# --------------------------------------------------------------------------
# Token delta, signature, category
# --------------------------------------------------------------------------

SigToken = tuple[str, str]  # (class, text); class HOLE for placeholders
Signature = tuple[tuple[SigToken, ...], tuple[SigToken, ...]]

CATEGORIES = (
    "update-identifier",
    "update-literal",
    "update-operator",
    "insert",
    "delete",
    "replace",
)


def token_delta(
    old: Sequence[Token], new: Sequence[Token]
) -> tuple[list[Token], list[Token], list[Token]]:
    """Split two token sequences into (deleted, inserted, kept), each in order."""
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    deleted: list[Token] = []
    inserted: list[Token] = []
    kept: list[Token] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            kept.extend(old[i1:i2])
        else:
            deleted.extend(old[i1:i2])
            inserted.extend(new[j1:j2])
    return deleted, inserted, kept


def edit_signature(
    deleted: Sequence[Token], inserted: Sequence[Token], kept: Iterable[Token]
) -> Signature:
    """Generalize a token delta.

    A name or literal is *kept-named* when its text also occurs in ``kept`` or on
    both sides of the delta; such tokens are bound by the surrounding code, so
    they become placeholders ``$1, $2, ...`` numbered by first occurrence over
    ``deleted`` then ``inserted``.  Everything else stays concrete.
    """
    kept_names = {t.text for t in kept if t.kind != OP}
    shared = {t.text for t in deleted if t.kind != OP} & {t.text for t in inserted if t.kind != OP}
    holes: dict[str, str] = {}

    def normalize(tokens: Sequence[Token]) -> tuple[SigToken, ...]:
        out: list[SigToken] = []
        for token in tokens:
            if token.kind != OP and (token.text in kept_names or token.text in shared):
                if token.text not in holes:
                    holes[token.text] = f"${len(holes) + 1}"
                out.append((HOLE, holes[token.text]))
            else:
                out.append((token.kind, token.text))
        return tuple(out)

    left = normalize(deleted)
    return left, normalize(inserted)


def render_signature(signature: Signature) -> str:
    """Human-readable form of a signature: ``deleted tokens  =>  inserted tokens``."""

    def side(tokens: Sequence[SigToken]) -> str:
        return " ".join(text.replace("\n", "\\n") for _, text in tokens) or "<nothing>"

    return f"{side(signature[0])}  =>  {side(signature[1])}"


def has_concrete_token(signature: Signature) -> bool:
    return any(kind != HOLE for kind, _ in (*signature[0], *signature[1]))


def is_specific(signature: Signature) -> bool:
    """A signature specific enough to link two commits (Benchmark B)."""
    concrete = [kind for kind, _ in (*signature[0], *signature[1]) if kind != HOLE]
    return any(kind != OP for kind in concrete) or len(concrete) >= 4


def categorize(deleted: Sequence[Token], inserted: Sequence[Token]) -> str:
    """Coarse category of a token delta; the rules are tried in order."""
    if len(deleted) == 1 and len(inserted) == 1:
        if deleted[0].kind == IDENT and inserted[0].kind == IDENT:
            return "update-identifier"
        if deleted[0].kind in (NUMBER, STRING) and inserted[0].kind in (NUMBER, STRING):
            return "update-literal"
    if (
        len(deleted) <= 2
        and len(inserted) <= 2
        and all(t.kind == OP for t in (*deleted, *inserted))
    ):
        return "update-operator"
    if not deleted:
        return "insert"
    if not inserted:
        return "delete"
    return "replace"


# --------------------------------------------------------------------------
# Mining
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Commit:
    sha: str
    parents: tuple[str, ...]
    timestamp: int  # committer time, seconds since the epoch
    date: str  # committer date, ISO 8601
    subject: str
    body: str


@dataclass(frozen=True)
class MinedBlock:
    """A change block that survived the block filters, with its analysis."""

    block: Block
    language: str
    deleted: tuple[Token, ...]
    inserted: tuple[Token, ...]
    signature: Signature
    category: str
    is_test: bool


@dataclass
class MinedCommit:
    commit: Commit
    supported_files: tuple[str, ...]
    blocks: list[MinedBlock] = field(default_factory=list)
    #: Old-side ranges of *every* change block per file, filtered or not.
    touched: dict[str, list[tuple[int, int]]] = field(default_factory=dict)

    @property
    def parent(self) -> str:
        return self.commit.parents[0]


_LOG_FORMAT = "%H%x1f%P%x1f%ct%x1f%cI%x1f%s%x1f%b%x1e"


def read_log(repo: Path, max_commits: int) -> list[Commit]:
    """The newest ``max_commits`` non-merge commits reachable from HEAD."""
    raw = git(repo, ["log", "--no-merges", f"-n{max_commits}", f"--format={_LOG_FORMAT}", "HEAD"])
    commits: list[Commit] = []
    for record in raw.decode("utf-8", "replace").split("\x1e"):
        fields = record.lstrip("\n").split("\x1f")
        if len(fields) != 6:
            continue
        sha, parents, timestamp, date, subject, body = fields
        commits.append(
            Commit(sha, tuple(parents.split()), int(timestamp), date, subject, body.strip())
        )
    return commits


def changed_paths(repo: Path, shas: Sequence[str]) -> dict[str, list[str]]:
    """Paths touched by each commit (renames shown as delete plus add)."""
    if not shas:
        return {}
    raw = git(
        repo,
        ["diff-tree", "--stdin", "-r", "--no-renames", "--name-only", "--format=%x1e%H"],
        stdin=("\n".join(shas) + "\n").encode(),
    )
    result: dict[str, list[str]] = {}
    for record in raw.decode("utf-8", "replace").split("\x1e"):
        lines = record.split("\n")
        if lines[0]:
            result[lines[0]] = [line for line in lines[1:] if line]
    return result


def show_commit(repo: Path, sha: str, files: Sequence[str]) -> bytes:
    """Unified diff (3 context lines, no rename detection) of ``files`` in ``sha``."""
    return git(
        repo,
        [
            "show",
            "--format=",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-U3",
            sha,
            "--",
            *files,
        ],
    )


def analyze_file(
    diff: FileDiff, parent_text: Callable[[], str | None], drops: Counter[str]
) -> list[MinedBlock]:
    """Apply the block filters to one file and analyse the surviving blocks.

    ``parent_text`` is only called when a block survives the filters that need
    nothing but the diff, so untouched parents are never read.
    """
    language = language_for_path(diff.path)
    if language is None:
        return []
    if diff.status != "modified":
        drops["file-added-or-deleted"] += len(diff.blocks)
        return []
    if is_generated_path(diff.path):
        drops["generated-path"] += len(diff.blocks)
        return []
    pending: list[tuple[Block, list[Token], list[Token]]] = []
    for block in diff.blocks:
        if len(block.removed) > MAX_BLOCK_LINES or len(block.added) > MAX_BLOCK_LINES:
            drops["block-too-large"] += 1
        elif is_import_only(block.removed, block.added, language):
            drops["import-only"] += 1
        else:
            old = tokenize("\n".join(block.removed), language)
            new = tokenize("\n".join(block.added), language)
            if old == new:
                drops["no-token-change"] += 1
            else:
                pending.append((block, old, new))
    if not pending:
        return []
    text = parent_text()
    if text is None:
        drops["parent-unreadable"] += len(pending)
        return []
    if has_generated_marker(text):
        drops["generated-marker"] += len(pending)
        return []
    parent_lines = text.split("\n")
    multiline, imports = protected_spans(text, language)
    is_test = is_test_path(diff.path)
    mined: list[MinedBlock] = []
    for block, old, new in pending:
        lo = block.old_start - 1
        if tuple(parent_lines[lo : lo + block.old_count]) != block.removed:
            drops["position-mismatch"] += 1
        elif starts_inside(multiline, block.old_start):
            drops["inside-multiline-token"] += 1
        elif covered_by(imports, block.old_start, block.old_count):
            drops["import-only"] += 1
        else:
            deleted, inserted, kept = token_delta(old, new)
            kept.extend(tokenize("\n".join(block.before), language))
            kept.extend(tokenize("\n".join(block.after), language))
            mined.append(
                MinedBlock(
                    block=block,
                    language=language,
                    deleted=tuple(deleted),
                    inserted=tuple(inserted),
                    signature=edit_signature(deleted, inserted, kept),
                    category=categorize(deleted, inserted),
                    is_test=is_test,
                )
            )
    return mined


def site_json(mined: MinedBlock) -> dict[str, Any]:
    block = mined.block
    return {
        "path": block.path,
        "old_start": block.old_start,
        "old_count": block.old_count,
        "new_start": block.new_start,
        "new_count": block.new_count,
        "removed": list(block.removed),
        "added": list(block.added),
        "context_before": list(block.before),
        "context_after": list(block.after),
        "added_no_eol": block.added_no_eol,
        "category": mined.category,
        "is_test": mined.is_test,
    }


def textually_identical(blocks: Sequence[MinedBlock]) -> bool:
    """True if all blocks remove and add the same lines up to leading whitespace."""

    def key(mined: MinedBlock) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return (
            tuple(line.lstrip() for line in mined.block.removed),
            tuple(line.lstrip() for line in mined.block.added),
        )

    first = key(blocks[0])
    return all(key(b) == first for b in blocks[1:])


def majority_category(blocks: Sequence[MinedBlock]) -> str:
    return Counter(b.category for b in blocks).most_common(1)[0][0]


def multi_site_groups(
    mined: MinedCommit, drops: Counter[str]
) -> list[tuple[str, Signature, list[MinedBlock]]]:
    """Benchmark A: groups of 2..12 blocks of one commit that share a signature."""
    groups: dict[tuple[str, Signature], list[MinedBlock]] = {}
    deleted_names: Counter[str] = Counter()
    inserted_names: Counter[str] = Counter()
    for block in mined.blocks:
        groups.setdefault((block.language, block.signature), []).append(block)
        deleted_names.update({t.text for t in block.deleted if t.kind == IDENT})
        inserted_names.update({t.text for t in block.inserted if t.kind == IDENT})
    result: list[tuple[str, Signature, list[MinedBlock]]] = []
    for (language, signature), members in groups.items():
        if len(members) < MIN_SITES:
            continue
        if len(members) > MAX_SITES:
            drops["group-too-large"] += 1
        elif not has_concrete_token(signature):
            drops["only-placeholders"] += 1
        elif (
            majority_category(members) == "update-identifier"
            and max(
                max(deleted_names[b.deleted[0].text], inserted_names[b.inserted[0].text])
                for b in members
                if b.category == "update-identifier"
            )
            > MAX_RENAME_BLOCKS
        ):
            drops["mechanical-rename"] += 1
        else:
            members.sort(key=lambda b: (b.block.path, b.block.old_start))
            result.append((language, signature, members))
    result.sort(key=lambda group: (group[2][0].block.path, group[2][0].block.old_start))
    return result


def ranges_interfere(a_start: int, a_count: int, b_start: int, b_count: int) -> bool:
    """True if two old-side ranges overlap; an insertion point also interferes
    with a range it borders."""
    if a_count and b_count:
        return a_start < b_start + b_count and b_start < a_start + a_count
    if not a_count and not b_count:
        return a_start == b_start
    if not a_count:
        return b_start <= a_start <= b_start + b_count
    return a_start <= b_start <= a_start + a_count


def find_sublists(haystack: Sequence[str], needle: Sequence[str]) -> list[int]:
    """0-based start indexes of every occurrence of ``needle`` in ``haystack``."""
    if not needle:
        return []
    first = needle[0]
    size = len(needle)
    limit = len(haystack) - size
    hits: list[int] = []
    for i, line in enumerate(haystack):
        if i > limit:
            break
        if line == first and list(haystack[i : i + size]) == list(needle):
            hits.append(i)
    return hits


def locate_prefix_code(
    file_lines: Sequence[str],
    block: Block,
    taken: Sequence[tuple[int, int]],
) -> tuple[int, int] | str:
    """Find where the pre-fix code of ``block`` sits in an older file version.

    ``file_lines`` is the file as of the first commit's parent and ``taken`` the
    old-side ranges that commit changed there.  The removed lines of ``block``
    (for a pure insertion: the two context lines on either side) must occur as
    a contiguous run, compared with surrounding whitespace stripped, at a place
    the first commit left alone.  Several candidates are narrowed with the full
    hunk context; if that does not single one out the site is ambiguous.

    Returns ``(old_start, old_count)`` in the older file's coordinates, or the
    name of the reason no position qualifies.
    """
    stripped = [line.strip() for line in file_lines]
    if block.removed:
        needle = [line.strip() for line in block.removed]
        offset = 0
    else:
        above = block.before[-2:]
        below = block.after[:2]
        if len(above) + len(below) < 3:
            return "insertion-context-too-short"
        needle = [line.strip() for line in (*above, *below)]
        offset = len(above)
    count = block.old_count
    hits = find_sublists(stripped, needle)
    if not hits:
        return "pre-fix-code-absent"
    free = [
        hit
        for hit in hits
        if not any(ranges_interfere(s, c, hit + offset + 1, count) for s, c in taken)
    ]
    if not free:
        return "site-touched-by-first-commit"
    if len(free) > 1:
        wide = [line.strip() for line in (*block.before, *block.removed, *block.after)]
        shift = len(block.before) - offset
        narrowed = [hit - shift for hit in find_sublists(stripped, wide) if hit - shift in free]
        if len(narrowed) != 1:
            return "ambiguous-target"
        free = narrowed
    return free[0] + offset + 1, count


class _FileCache:
    """Small cache of file versions split into lines."""

    def __init__(self, reader: BlobReader, limit: int = 512) -> None:
        self._reader = reader
        self._limit = limit
        self._lines: dict[tuple[str, str], list[str] | None] = {}

    def lines(self, rev: str, path: str) -> list[str] | None:
        key = (rev, path)
        if key not in self._lines:
            if len(self._lines) >= self._limit:
                self._lines.pop(next(iter(self._lines)))
            text = self._reader.read_text(rev, path)
            self._lines[key] = None if text is None else text.split("\n")
        return self._lines[key]


def followup_cases(
    project: Project, mined: Sequence[MinedCommit], files: _FileCache, drops: Counter[str]
) -> list[dict[str, Any]]:
    """Benchmark B: pair each block with the most recent earlier commit that
    made the same specific edit elsewhere while this block's code already existed."""
    index: dict[tuple[str, Signature], list[tuple[int, int]]] = {}
    for ci, commit in enumerate(mined):
        for bi, block in enumerate(commit.blocks):
            index.setdefault((block.language, block.signature), []).append((ci, bi))
    found: dict[tuple[str, str, int, int, str], dict[str, Any]] = {}
    for (language, signature), occurrences in index.items():
        commit_ids = sorted({ci for ci, _ in occurrences})
        if len(commit_ids) < 2:
            continue
        if not is_specific(signature):
            drops["signature-not-specific"] += 1
            continue
        if len(commit_ids) > MAX_SIGNATURE_COMMITS:
            drops["signature-too-common"] += 1
            continue
        rendered = render_signature(signature)
        for ci2, bi2 in occurrences:
            second = mined[ci2]
            b2 = second.blocks[bi2]
            for ci1 in commit_ids:  # ascending scan order: most recent first
                if ci1 <= ci2:
                    continue
                first = mined[ci1]
                gap = second.commit.timestamp - first.commit.timestamp
                if gap < 0 or gap > FOLLOWUP_WINDOW_SECONDS:
                    drops["outside-window"] += 1
                    continue
                seeds = [first.blocks[bi] for ci, bi in occurrences if ci == ci1]
                if all(seed.is_test for seed in seeds):
                    drops["seed-only-in-tests"] += 1
                    continue
                lines = files.lines(first.parent, b2.block.path)
                if lines is None:
                    drops["target-file-absent"] += 1
                    continue
                taken = first.touched.get(b2.block.path, [])
                located = locate_prefix_code(lines, b2.block, taken)
                if isinstance(located, str):
                    drops[located] += 1
                    continue
                start, count = located
                key = (first.commit.sha, b2.block.path, start, count, rendered)
                previous = found.get(key)
                if previous is not None:
                    drops["duplicate-target"] += 1
                    if previous["dates"]["followup"] <= second.commit.date:
                        break
                members = [*seeds, b2]
                found[key] = {
                    "benchmark": "B",
                    "project": project.name,
                    "url": project.url,
                    "language": language,
                    "first_commit": first.commit.sha,
                    "first_parent": first.parent,
                    "followup_commit": second.commit.sha,
                    "followup_parent": second.parent,
                    "days_between": gap // 86400,
                    "subjects": {"first": first.commit.subject, "followup": second.commit.subject},
                    "dates": {"first": first.commit.date, "followup": second.commit.date},
                    "category": b2.category,
                    "signature": rendered,
                    "textually_identical": textually_identical(members),
                    "first_touched_files": list(first.supported_files),
                    "seed_sites": [site_json(seed) for seed in seeds],
                    "target": {
                        "path": b2.block.path,
                        "old_start": start,
                        "old_count": count,
                        "removed": lines[start - 1 : start - 1 + count],
                        "added": list(b2.block.added),
                        "is_test": b2.is_test,
                    },
                    "followup_site": site_json(b2),
                }
                break
    cases = sorted(
        found.values(),
        key=lambda c: (
            c["first_commit"],
            c["followup_commit"],
            c["target"]["path"],
            c["target"]["old_start"],
        ),
    )
    serial: Counter[tuple[str, str]] = Counter()
    for case in cases:
        pair = (case["first_commit"], case["followup_commit"])
        serial[pair] += 1
        case["id"] = f"B-{project.name}-{pair[0][:10]}-{pair[1][:10]}-{serial[pair]}"
    return cases


def mine_project(
    name: str, repos_dir: Path, out_dir: Path, max_commits: int = MAX_COMMITS
) -> dict[str, Any]:
    """Mine one project; writes its JSON lines and stats and returns the stats."""
    project = PROJECT_BY_NAME[name]
    repo = repos_dir / name
    commit_drops: Counter[str] = Counter()
    block_drops: Counter[str] = Counter()
    drops_a: Counter[str] = Counter()
    drops_b: Counter[str] = Counter()

    log = read_log(repo, max_commits)
    survivors: list[Commit] = []
    for commit in log:
        if len(commit.parents) != 1:
            commit_drops["parent-unavailable"] += 1
            continue
        reason = commit_filter_reason(commit.subject, commit.body)
        if reason is None:
            survivors.append(commit)
        else:
            commit_drops[reason] += 1
    paths = changed_paths(repo, [c.sha for c in survivors])
    passing: list[tuple[Commit, list[str]]] = []
    for commit in survivors:
        touched = paths.get(commit.sha, [])
        if any(path_is_excluded(path) for path in touched):
            commit_drops["excluded-path"] += 1
        else:
            passing.append((commit, touched))

    mined: list[MinedCommit] = []
    blocks_total = 0
    with BlobReader(repo) as reader:
        for commit, touched in passing:
            supported = [path for path in touched if language_for_path(path) is not None]
            if not supported:
                commit_drops["no-supported-files"] += 1
                continue
            if len(supported) > MAX_FILES_PER_COMMIT:
                commit_drops["too-many-files"] += 1
                continue
            diffs, skipped = parse_diff(show_commit(repo, commit.sha, supported))
            block_drops["undecodable-file"] += skipped
            n_blocks = sum(len(d.blocks) for d in diffs)
            if n_blocks > MAX_BLOCKS_PER_COMMIT:
                commit_drops["too-many-blocks"] += 1
                continue
            blocks_total += n_blocks
            entry = MinedCommit(commit, tuple(supported))
            parent = commit.parents[0]
            for diff in diffs:
                entry.touched[diff.path] = [(b.old_start, b.old_count) for b in diff.blocks]
                entry.blocks.extend(
                    analyze_file(
                        diff,
                        lambda path=diff.path, rev=parent: reader.read_text(rev, path),  # type: ignore[misc]
                        block_drops,
                    )
                )
            mined.append(entry)

        cases_a: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in mined:
            serial = 0
            for language, signature, members in multi_site_groups(entry, drops_a):
                sites = [site_json(m) for m in members]
                rendered = render_signature(signature)
                fingerprint = json.dumps(
                    [language, rendered, [[s["path"], s["removed"], s["added"]] for s in sites]]
                )
                if fingerprint in seen:  # the same patch landed twice (cherry-pick)
                    drops_a["duplicate-patch"] += 1
                    continue
                seen.add(fingerprint)
                serial += 1
                cases_a.append(
                    {
                        "id": f"A-{name}-{entry.commit.sha[:10]}-{serial}",
                        "benchmark": "A",
                        "project": name,
                        "url": project.url,
                        "language": language,
                        "commit": entry.commit.sha,
                        "parent": entry.parent,
                        "subject": entry.commit.subject,
                        "date": entry.commit.date,
                        "category": majority_category(members),
                        "signature": rendered,
                        "textually_identical": textually_identical(members),
                        "touched_files": list(entry.supported_files),
                        "sites": sites,
                    }
                )
        cases_b = followup_cases(project, mined, _FileCache(reader), drops_b)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(out_dir / f"{name}.A.jsonl", cases_a)
    write_jsonl(out_dir / f"{name}.B.jsonl", cases_b)
    stats: dict[str, Any] = {
        "project": name,
        "max_commits": max_commits,
        "commits_scanned": len(log),
        "commits_matching_filter": len(passing),
        "commits_mined": len(mined),
        "scan_newest": log[0].sha if log else "",
        "scan_oldest": log[-1].sha if log else "",
        "scan_newest_date": log[0].date if log else "",
        "scan_oldest_date": log[-1].date if log else "",
        "commit_drops": dict(sorted(commit_drops.items())),
        "blocks_total": blocks_total,
        "blocks_kept": sum(len(m.blocks) for m in mined),
        "block_drops": dict(sorted(block_drops.items())),
        "cases_A": len(cases_a),
        "cases_B": len(cases_b),
        "categories_A": dict(sorted(Counter(c["category"] for c in cases_a).items())),
        "categories_B": dict(sorted(Counter(c["category"] for c in cases_b).items())),
        "drops_A": dict(sorted(drops_a.items())),
        "drops_B": dict(sorted(drops_b.items())),
    }
    write_json(out_dir / f"{name}.stats.json", stats)
    return stats


# --------------------------------------------------------------------------
# JSON helpers
# --------------------------------------------------------------------------


def dump_json(value: Any) -> str:
    """Canonical JSON text: sorted keys, one-space indent, trailing newline."""
    return json.dumps(value, sort_keys=True, indent=1) + "\n"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_json(value), encoding="utf-8")


def write_jsonl(path: Path, records: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                records.append(json.loads(line))
    return records


# --------------------------------------------------------------------------
# Patches
# --------------------------------------------------------------------------


class PatchError(ValueError):
    """A block or patch does not apply to the given content."""


def split_lines(text: str) -> list[str]:
    """Split on ``\\n`` only, keeping terminators; the last line may lack one."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def apply_block(
    content: str,
    old_start: int,
    old_count: int,
    removed: Sequence[str],
    added: Sequence[str],
    added_no_eol: bool = False,
) -> str:
    """Replace exactly one change block in ``content``.

    ``removed`` must match the ``old_count`` lines at ``old_start``.  When the
    block reaches the end of the file, ``added_no_eol`` decides whether the new
    last line is newline-terminated; elsewhere the file keeps its ending.
    """
    parts = content.split("\n")
    has_eol = parts[-1] == ""
    lines = parts[:-1] if has_eol else parts
    lo = old_start - 1
    hi = lo + old_count
    if lo < 0 or hi > len(lines) or old_count != len(removed) or lines[lo:hi] != list(removed):
        raise PatchError(f"removed lines do not match at line {old_start}")
    result = [*lines[:lo], *added, *lines[hi:]]
    if not result:
        return ""
    if hi == len(lines):
        has_eol = not (added and added_no_eol)
    return "\n".join(result) + ("\n" if has_eol else "")


def build_patch(path: str, before: str, after: str) -> str:
    """Unified diff (3 context lines) that turns ``before`` into ``after``."""
    out: list[str] = []
    diff = difflib.unified_diff(
        split_lines(before), split_lines(after), fromfile=f"a/{path}", tofile=f"b/{path}", n=3
    )
    for line in diff:
        out.append(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n")
    return "".join(out)


def apply_patch(before: str, patch: str) -> str:
    """Apply a unified diff strictly: every context and removed line must match
    at exactly the position its hunk header states."""
    source = split_lines(before)
    out: list[str] = []
    cursor = 0
    lines = patch.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    n = len(lines)
    i = 0
    while i < n and not lines[i].startswith("@@"):
        i += 1
    while i < n:
        m = _HUNK_RE.match(lines[i])
        if m is None:
            raise PatchError(f"expected a hunk header, got {lines[i]!r}")
        i += 1
        old_len = 1 if m[2] is None else int(m[2])
        new_len = 1 if m[4] is None else int(m[4])
        start = int(m[1]) - (1 if old_len else 0)
        if start < cursor or start > len(source):
            raise PatchError("hunks overlap or lie outside the file")
        out.extend(source[cursor:start])
        cursor = start
        while old_len > 0 or new_len > 0:
            if i >= n:
                raise PatchError("truncated hunk")
            tag, text = lines[i][:1], lines[i][1:]
            i += 1
            eol = "\n"
            if i < n and lines[i].startswith("\\"):
                eol = ""
                i += 1
            if tag == "+":
                new_len -= 1
                out.append(text + eol)
                continue
            if tag == "-":
                old_len -= 1
            elif tag == " ":
                old_len -= 1
                new_len -= 1
            else:
                raise PatchError(f"unexpected hunk line {lines[i - 1]!r}")
            if cursor >= len(source) or source[cursor] != text + eol:
                raise PatchError(f"hunk does not match at line {cursor + 1}")
            if tag == " ":
                out.append(source[cursor])
            cursor += 1
    out.extend(source[cursor:])
    return "".join(out)


def site_patch(path: str, before: str, site: dict[str, Any]) -> str:
    """Patch that applies only ``site`` to the parent version of its file.

    The patch is re-applied with :func:`apply_patch` before it is returned, so
    a fixture never carries a patch that does not reproduce its block.
    """
    after = apply_block(
        before,
        site["old_start"],
        site["old_count"],
        site["removed"],
        site["added"],
        bool(site.get("added_no_eol", False)),
    )
    patch = build_patch(path, before, after)
    if apply_patch(before, patch) != after:
        raise PatchError("patch does not round-trip")
    return patch


# --------------------------------------------------------------------------
# Licenses
# --------------------------------------------------------------------------

_LICENSE_NAME_RE = re.compile(r"(?:licen[sc]e|copying|unlicense)(?:[-._].*)?$", re.IGNORECASE)
_NOTICE_NAME_RE = re.compile(r"notice(?:[-._].*)?$", re.IGNORECASE)
# Notices about bundled or linked dependencies do not license the project's
# own source, which is all the fixtures excerpt.
_DEPENDENCY_NOTICE_RE = re.compile(r"third[-_ ]?party|3rd[-_ ]?party", re.IGNORECASE)
_PERMISSIVE_LICENSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("MIT", ("permission is hereby granted, free of charge, to any person obtaining a copy",)),
    ("Apache-2.0", ("apache license", "version 2.0", "terms and conditions for use")),
    ("BSD-3-Clause", ("redistribution and use in source and binary forms", "neither the name")),
    ("BSD-2-Clause", ("redistribution and use in source and binary forms",)),
    ("ISC", ("permission to use, copy, modify, and/or distribute this software for any",)),
    ("Unlicense", ("this is free and unencumbered software released into the public domain",)),
)
_RESTRICTIVE_MARKERS = (
    "gnu general public license",
    "gnu lesser general public license",
    "gnu affero",
    "mozilla public license",
    "eclipse public license",
    "creative commons",
    "sharealike",
    "business source license",
    "server side public license",
    "commons clause",
    "noncommercial",
    "non-commercial",
)
_SPDX_ORDER = ("MIT", "Apache-2.0", "BSD-3-Clause", "BSD-2-Clause", "ISC", "Unlicense")


def classify_license(text: str) -> tuple[str | None, str | None]:
    """Classify one license file as ``(spdx, problem)``.

    ``spdx`` is set for a recognised permissive license, ``problem`` names a
    restrictive marker found in the text; both are ``None`` for texts that are
    neither (a pointer to other files, for instance).
    """
    normal = " ".join(text.lower().replace("\u201c", '"').replace("\u201d", '"').split())
    # The Unlicense grants use "for any purpose, commercial or non-commercial";
    # that phrase is a permission, not a restriction.
    checked = normal.replace("commercial or non-commercial", "")
    for marker in _RESTRICTIVE_MARKERS:
        if marker in checked:
            return None, f"license text mentions '{marker}'"
    for spdx, phrases in _PERMISSIVE_LICENSES:
        if all(phrase in normal for phrase in phrases):
            return spdx, None
    return None, None


def verify_license(
    files: Sequence[tuple[str, str]],
) -> tuple[str | None, str]:
    """SPDX expression for a project's root license files, or why it is rejected.

    Every recognised file must be permissive; several of them are read as a
    choice (``MIT OR Apache-2.0``), which is what dual-licensed projects mean.
    """
    found: list[str] = []
    for name, text in files:
        if _DEPENDENCY_NOTICE_RE.search(name):
            continue
        spdx, problem = classify_license(text)
        if problem is not None:
            return None, f"{name}: {problem}"
        if spdx is not None and spdx not in found:
            found.append(spdx)
    if not found:
        return None, "no recognisable permissive license file at the repository root"
    found.sort(key=_SPDX_ORDER.index)
    return " OR ".join(found), ""


def root_license_files(repo: Path, reader: BlobReader) -> tuple[list[tuple[str, bytes]], ...]:
    """(license files, notice files) at the root of HEAD, as (name, bytes)."""
    licenses: list[tuple[str, bytes]] = []
    notices: list[tuple[str, bytes]] = []
    for entry in list_tree(repo, "HEAD", ""):
        target = None
        if _LICENSE_NAME_RE.match(entry.path):
            target = licenses
        elif _NOTICE_NAME_RE.match(entry.path):
            target = notices
        if target is not None:
            data = reader.read("HEAD", entry.path)
            if data is not None:
                target.append((entry.path, data))
    return licenses, notices


# --------------------------------------------------------------------------
# Freezing
# --------------------------------------------------------------------------


class TreeEntry(NamedTuple):
    path: str
    size: int


def list_tree(repo: Path, rev: str, directory: str) -> list[TreeEntry]:
    """Regular files directly inside ``directory`` (``""`` for the root) at ``rev``."""
    args = ["ls-tree", "-l", "-z", rev]
    if directory:
        args += ["--", directory + "/"]
    try:
        raw = git(repo, args)
    except GitError:
        return []
    entries: list[TreeEntry] = []
    for record in raw.decode("utf-8", "replace").split("\0"):
        meta, _, path = record.partition("\t")
        fields = meta.split()
        if len(fields) == 4 and fields[1] == "blob" and fields[0] in ("100644", "100755"):
            entries.append(TreeEntry(path, int(fields[3])))
    return entries


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class DropCase(Exception):
    """A mined case cannot be frozen; the message is the counted reason."""


@dataclass
class _Snapshot:
    """Files of one case at its base revision."""

    rev: str
    required: dict[str, bytes]  # path -> content, always part of the case
    distractors: list[tuple[str, bytes]]  # sorted candidates, cheapest filter applied


@dataclass
class _Frozen:
    """A case ready to be written, minus the per-budget choice of distractors."""

    case: dict[str, Any]
    snapshot: _Snapshot
    commits: tuple[str, ...]


class _Freezer:
    """Builds fixture cases for one project from its clone."""

    def __init__(self, project: Project, repo: Path, license_id: str) -> None:
        self.project = project
        self.repo = repo
        self.license_id = license_id
        self.reader = BlobReader(repo)
        self.drops: Counter[str] = Counter()
        self._trees: dict[tuple[str, str], list[TreeEntry]] = {}

    def close(self) -> None:
        self.reader.close()

    def _required_files(self, rev: str, paths: Iterable[str]) -> dict[str, bytes]:
        required: dict[str, bytes] = {}
        for path in sorted(set(paths)):
            data = self.reader.read(rev, path)
            if data is None:  # the commit created the file: nothing to snapshot
                continue
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise DropCase("non-utf8-file") from None
            required[path] = data
        if sum(len(data) for data in required.values()) > REQUIRED_MAX_BYTES:
            raise DropCase("required-files-too-large")
        return required

    def _distractors(self, rev: str, required: dict[str, bytes]) -> list[tuple[str, bytes]]:
        """Other supported, non-generated files of the directories of ``required``."""
        candidates: list[tuple[str, bytes]] = []
        for directory in sorted({path.rpartition("/")[0] for path in required}):
            key = (rev, directory)
            if key not in self._trees:
                self._trees[key] = list_tree(self.repo, rev, directory)
            for entry in self._trees[key]:
                if (
                    entry.path in required
                    or entry.size > DISTRACTOR_MAX_BYTES
                    or language_for_path(entry.path) is None
                    or is_generated_path(entry.path)
                    or path_is_excluded(entry.path)
                ):
                    continue
                text = self.reader.read_text(rev, entry.path)
                if text is not None and not has_generated_marker(text):
                    candidates.append((entry.path, text.encode("utf-8")))
        candidates.sort()
        return candidates

    def _text(self, required: dict[str, bytes], path: str) -> str:
        if path not in required:
            raise DropCase("site-file-absent")
        return required[path].decode("utf-8")

    def freeze_a(self, record: dict[str, Any]) -> _Frozen:
        rev = record["parent"]
        required = self._required_files(rev, record["touched_files"])
        sites: list[dict[str, Any]] = []
        for site in record["sites"]:
            try:
                patch = site_patch(site["path"], self._text(required, site["path"]), site)
            except PatchError:
                raise DropCase("site-mismatch") from None
            sites.append(
                {
                    "path": site["path"],
                    "old_start": site["old_start"],
                    "old_count": site["old_count"],
                    "new_start": site["new_start"],
                    "new_count": site["new_count"],
                    "removed": site["removed"],
                    "added": site["added"],
                    "is_test": site["is_test"],
                    "patch": patch,
                }
            )
        case = {
            "id": record["id"],
            "benchmark": "A",
            "project": self.project.name,
            "url": self.project.url,
            "license": self.license_id,
            "language": record["language"],
            "commit": record["commit"],
            "parent": rev,
            "subject": record["subject"],
            "date": record["date"],
            "category": record["category"],
            "signature": record["signature"],
            "textually_identical": record["textually_identical"],
            "sites": sites,
        }
        snapshot = _Snapshot(rev, required, self._distractors(rev, required))
        return _Frozen(case, snapshot, (record["commit"], rev))

    def freeze_b(self, record: dict[str, Any]) -> _Frozen:
        rev = record["first_parent"]
        target = record["target"]
        touched = record["first_touched_files"]
        required = self._required_files(rev, [*touched, target["path"]])
        lo = target["old_start"] - 1
        lines = self._text(required, target["path"]).split("\n")
        if lines[lo : lo + target["old_count"]] != target["removed"]:
            raise DropCase("target-mismatch")
        for site in record["seed_sites"]:
            try:
                site_patch(site["path"], self._text(required, site["path"]), site)
            except PatchError:
                raise DropCase("site-mismatch") from None
        seed_files = [path for path in touched if not is_test_path(path)]
        seed_patch = b""
        if seed_files:
            seed_patch = git(
                self.repo,
                [
                    "diff",
                    "--no-renames",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--src-prefix=a/",
                    "--dst-prefix=b/",
                    "-U3",
                    rev,
                    record["first_commit"],
                    "--",
                    *seed_files,
                ],
            )
        if not seed_patch:
            raise DropCase("empty-seed-patch")
        try:
            seed_text = seed_patch.decode("utf-8")
        except UnicodeDecodeError:
            raise DropCase("non-utf8-file") from None
        site_keys = (
            "path",
            "old_start",
            "old_count",
            "new_start",
            "new_count",
            "removed",
            "added",
            "is_test",
        )
        case = {
            "id": record["id"],
            "benchmark": "B",
            "project": self.project.name,
            "url": self.project.url,
            "license": self.license_id,
            "language": record["language"],
            "first_commit": record["first_commit"],
            "first_parent": rev,
            "followup_commit": record["followup_commit"],
            "followup_parent": record["followup_parent"],
            "days_between": record["days_between"],
            "subjects": record["subjects"],
            "dates": record["dates"],
            "category": record["category"],
            "signature": record["signature"],
            "textually_identical": record["textually_identical"],
            "seed_patch": seed_text,
            "seed_sites": [{key: site[key] for key in site_keys} for site in record["seed_sites"]],
            "target": target,
        }
        snapshot = _Snapshot(rev, required, self._distractors(rev, required))
        commits = (
            record["first_commit"],
            rev,
            record["followup_commit"],
            record["followup_parent"],
        )
        return _Frozen(case, snapshot, commits)

    def select(
        self, records: Sequence[dict[str, Any]], limit: int, rng: random.Random
    ) -> list[_Frozen]:
        """Seeded sample: walk a random permutation until ``limit`` cases froze."""
        freeze = self.freeze_a if records and records[0]["benchmark"] == "A" else self.freeze_b
        chosen: list[_Frozen] = []
        for record in rng.sample(list(records), len(records)):
            if len(chosen) >= limit:
                break
            try:
                chosen.append(freeze(record))
            except DropCase as drop:
                self.drops[str(drop)] += 1
        chosen.sort(key=lambda frozen: str(frozen.case["id"]))
        return chosen


def snapshot_files(snapshot: _Snapshot, cap_bytes: int, max_files: int) -> dict[str, bytes]:
    """Required files plus as many distractors as the caps allow, in path order.

    A distractor that would push the snapshot over ``cap_bytes`` is skipped and
    smaller ones behind it may still be taken.
    """
    files = dict(snapshot.required)
    total = sum(len(data) for data in files.values())
    for path, data in snapshot.distractors:
        if len(files) >= max_files:
            break
        if total + len(data) <= cap_bytes:
            files[path] = data
            total += len(data)
    return files


def third_party_readme(rows: Sequence[tuple[str, str, str, str]]) -> str:
    lines = [
        "# Third-party sources",
        "",
        "The files under `bench/fixtures/blobs` are unmodified excerpts of the projects below",
        "at the commits listed in `bench/manifest.json`, redistributed under their original",
        "licenses. The license texts next to this file were copied from the default branch of",
        "each project.",
        "",
        "| Project | URL | SPDX license | License files |",
        "| --- | --- | --- | --- |",
    ]
    lines += [f"| {name} | {url} | {spdx} | {files} |" for name, url, spdx, files in rows]
    return "\n".join(lines) + "\n"


def plan_fixture_tree(
    frozen: Sequence[_Frozen],
    extra_files: dict[str, bytes],
    cap_bytes: int,
    max_files: int = SNAPSHOT_MAX_FILES,
) -> dict[str, bytes]:
    """Every file of the fixture tree (relative path -> bytes) for one snapshot cap."""
    tree = dict(extra_files)
    for item in frozen:
        files = snapshot_files(item.snapshot, cap_bytes, max_files)
        digests: dict[str, str] = {}
        for path, data in files.items():
            digest = sha256_hex(data)
            digests[path] = digest
            tree[f"blobs/{digest[:2]}/{digest}"] = data
        case = dict(item.case)
        case["files"] = digests
        tree[f"cases/{case['benchmark']}/{case['id']}.json"] = dump_json(case).encode("utf-8")
    return tree


def write_fixture_tree(root: Path, tree: dict[str, bytes]) -> None:
    """Make ``root`` contain exactly the miner-owned files in ``tree``."""
    for owned in ("blobs", "cases", "THIRD_PARTY"):
        if (root / owned).exists():
            shutil.rmtree(root / owned)
    for relative, data in sorted(tree.items()):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def freeze(
    repos_dir: Path,
    mined_dir: Path,
    fixtures_dir: Path,
    manifest_path: Path,
    *,
    budget_bytes: int = FIXTURE_BUDGET_BYTES,
    limit_a: int = CASES_A_PER_PROJECT,
    limit_b: int = CASES_B_PER_PROJECT,
    projects: Sequence[Project] = PROJECTS,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Select, verify and write the frozen fixtures; returns the manifest."""
    rng = random.Random(SEED)
    frozen: list[_Frozen] = []
    extra_files: dict[str, bytes] = {}
    readme_rows: list[tuple[str, str, str, str]] = []
    manifest_projects: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    drops: Counter[str] = Counter()
    for project in sorted(projects, key=lambda p: p.name):
        repo = repos_dir / project.name
        stats_path = mined_dir / f"{project.name}.stats.json"
        if not clone_is_usable(repo):
            skipped.append({"name": project.name, "reason": "no usable clone"})
            continue
        with BlobReader(repo) as reader:
            licenses, notices = root_license_files(repo, reader)
        texts = [(name, data.decode("utf-8", "replace")) for name, data in licenses]
        license_id, problem = verify_license(texts)
        if license_id is None:
            skipped.append({"name": project.name, "reason": f"license not verified: {problem}"})
            log(f"{project.name}: skipped, {problem}")
            continue
        if not stats_path.exists():
            skipped.append({"name": project.name, "reason": "not mined"})
            continue
        if license_id != project.expected_license:
            log(f"{project.name}: license is {license_id}, expected {project.expected_license}")
        stats = json.loads(stats_path.read_text(encoding="utf-8"))
        freezer = _Freezer(project, repo, license_id)
        try:
            records_a = sorted(
                read_jsonl(mined_dir / f"{project.name}.A.jsonl"), key=lambda r: str(r["id"])
            )
            records_b = sorted(
                read_jsonl(mined_dir / f"{project.name}.B.jsonl"), key=lambda r: str(r["id"])
            )
            chosen_a = freezer.select(records_a, limit_a, rng)
            chosen_b = freezer.select(records_b, limit_b, rng)
        finally:
            freezer.close()
        drops.update(freezer.drops)
        frozen += chosen_a + chosen_b
        own = [(n, d) for n, d in licenses if not _DEPENDENCY_NOTICE_RE.search(n)]
        names = []
        for name, data in [*own, *notices]:
            stored = "LICENSE" if len(own) == 1 and name == own[0][0] else name
            names.append(stored)
            extra_files[f"THIRD_PARTY/{project.name}/{stored}"] = data
        readme_rows.append((project.name, project.url, license_id, ", ".join(names)))
        branch, head = head_info(repo)
        commits = sorted({sha for item in chosen_a + chosen_b for sha in item.commits})
        manifest_projects.append(
            {
                "name": project.name,
                "url": project.url,
                "license": license_id,
                "default_branch": branch,
                "head": head,
                "max_commits": stats["max_commits"],
                "commits_scanned": stats["commits_scanned"],
                "commits_matching_filter": stats["commits_matching_filter"],
                "scan_newest": stats["scan_newest"],
                "scan_oldest": stats["scan_oldest"],
                "mined_A": stats["cases_A"],
                "mined_B": stats["cases_B"],
                "cases_A": len(chosen_a),
                "cases_B": len(chosen_b),
                "commits": commits,
            }
        )
        log(
            f"{project.name}: froze {len(chosen_a)}/{stats['cases_A']} A and "
            f"{len(chosen_b)}/{stats['cases_B']} B cases ({license_id})"
        )
    extra_files["THIRD_PARTY/README.md"] = third_party_readme(readme_rows).encode("utf-8")

    cap = SNAPSHOT_CAP_SCHEDULE[0]
    tree: dict[str, bytes] = {}
    for cap in SNAPSHOT_CAP_SCHEDULE:
        tree = plan_fixture_tree(frozen, extra_files, cap)
        total = sum(len(data) for data in tree.values())
        if total <= budget_bytes:
            break
        log(f"snapshot cap {cap} bytes per case gives {total} bytes: over budget")
    total = sum(len(data) for data in tree.values())
    write_fixture_tree(fixtures_dir, tree)
    manifest = {
        "generated_by": "bench/mine.py",
        "seed": SEED,
        "since": SINCE,
        "exclusions": EXCLUSION_NOTE,
        "snapshot_cap_bytes": cap,
        "snapshot_max_files": SNAPSHOT_MAX_FILES,
        "cases_per_project": {"A": limit_a, "B": limit_b},
        "freeze_drops": dict(sorted(drops.items())),
        "skipped_projects": skipped,
        "projects": manifest_projects,
    }
    write_json(manifest_path, manifest)
    if cap != SNAPSHOT_CAP_SCHEDULE[0]:
        log(f"lowered the per-case snapshot cap to {cap} bytes to fit {budget_bytes} bytes")
    if total > budget_bytes:
        log(f"WARNING: fixture tree is {total} bytes, over the {budget_bytes} byte budget")
    log(f"fixture tree: {len(tree)} files, {total} bytes ({total / 1048576:.1f} MiB)")
    return manifest


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------


def load_stats(mined_dir: Path) -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(mined_dir.glob("*.stats.json"))
    ]


def format_stats(all_stats: Sequence[dict[str, Any]]) -> str:
    """Per-project and total counts as a plain-text report."""
    lines: list[str] = []
    header = f"{'project':12}{'scanned':>9}{'filter':>8}{'mined':>7}{'blocks':>8}{'kept':>7}"
    header += f"{'A':>6}{'B':>6}"
    lines.append(header)
    totals: Counter[str] = Counter()
    keys = (
        "commits_scanned",
        "commits_matching_filter",
        "commits_mined",
        "blocks_total",
        "blocks_kept",
        "cases_A",
        "cases_B",
    )

    def row(name: str, values: Sequence[int]) -> str:
        widths = (9, 8, 7, 8, 7, 6, 6)
        return f"{name:12}" + "".join(f"{v:>{w}}" for v, w in zip(values, widths, strict=True))

    for stats in all_stats:
        lines.append(row(stats["project"], [stats[key] for key in keys]))
        totals.update({key: stats[key] for key in keys})
    lines.append(row("TOTAL", [totals[key] for key in keys]))

    for bench in ("A", "B"):
        lines.append("")
        lines.append(f"Benchmark {bench} cases by category")
        lines.append(f"{'project':12}" + "".join(f"{c:>19}" for c in CATEGORIES))
        summed: Counter[str] = Counter()
        for stats in all_stats:
            counts = stats[f"categories_{bench}"]
            summed.update(counts)
            lines.append(
                f"{stats['project']:12}" + "".join(f"{counts.get(c, 0):>19}" for c in CATEGORIES)
            )
        lines.append(f"{'TOTAL':12}" + "".join(f"{summed[c]:>19}" for c in CATEGORIES))

    titles = (
        ("commit_drops", "Commits dropped, by reason"),
        ("block_drops", "Change blocks dropped, by reason"),
        ("drops_A", "Benchmark A groups dropped, by reason"),
        ("drops_B", "Benchmark B candidates dropped, by reason"),
    )
    for key, title in titles:
        reasons = sorted({reason for stats in all_stats for reason in stats[key]})
        lines.append("")
        lines.append(title)
        for reason in reasons:
            per_project = [(s["project"], s[key].get(reason, 0)) for s in all_stats]
            total = sum(count for _, count in per_project)
            detail = " ".join(f"{name}={count}" for name, count in per_project if count)
            lines.append(f"  {reason:30}{total:>8}  {detail}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _selected(names: Sequence[str]) -> list[Project]:
    unknown = sorted(set(names) - set(PROJECT_BY_NAME))
    if unknown:
        raise SystemExit(f"unknown project(s): {', '.join(unknown)}")
    return [p for p in PROJECTS if not names or p.name in names]


def cmd_clone(args: argparse.Namespace) -> int:
    repos_dir: Path = args.repos
    repos_dir.mkdir(parents=True, exist_ok=True)
    projects = _selected(args.projects)
    failures = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        results = pool.map(lambda p: clone_project(p, repos_dir, SINCE), projects)
        for project, (ok, message) in zip(projects, results, strict=True):
            if ok:
                branch, head = head_info(repos_dir / project.name)
                print(f"{project.name:12} {message:15} {branch} {head}", flush=True)
            else:
                failures += 1
                print(f"{project.name:12} FAILED {message}", flush=True)
    return 1 if failures else 0


def _mine_task(task: tuple[str, Path, Path, int]) -> dict[str, Any]:
    return mine_project(*task)


def cmd_mine(args: argparse.Namespace) -> int:
    caps: dict[str, int] = {}
    for item in args.cap:
        name, _, value = item.partition("=")
        caps[name] = int(value)
    tasks = [
        (p.name, args.repos, args.out, caps.get(p.name, args.max_commits))
        for p in _selected(args.projects)
        if clone_is_usable(args.repos / p.name)
    ]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for stats in pool.map(_mine_task, tasks):
            print(
                f"{stats['project']:12} scanned {stats['commits_scanned']:5} "
                f"filter {stats['commits_matching_filter']:5} "
                f"A {stats['cases_A']:4} B {stats['cases_B']:4}",
                flush=True,
            )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    sys.stdout.write(format_stats(load_stats(args.mined)))
    return 0


def cmd_freeze(args: argparse.Namespace) -> int:
    freeze(
        args.repos,
        args.mined,
        args.fixtures,
        args.manifest,
        budget_bytes=int(args.budget_mb * 1024 * 1024),
        limit_a=args.limit_a,
        limit_b=args.limit_b,
    )
    return 0


AUDIT_SAMPLE = {"A": 30, "B": 14}


def audit_sample(fixtures_dir: Path, sizes: dict[str, int] = AUDIT_SAMPLE) -> list[dict[str, Any]]:
    """The seeded sample of frozen cases that ``bench/AUDIT.md`` reviews."""
    rng = random.Random(SEED)
    chosen: list[dict[str, Any]] = []
    for bench, size in sorted(sizes.items()):
        paths = sorted((fixtures_dir / "cases" / bench).glob("*.json"))
        for path in sorted(rng.sample(paths, min(size, len(paths)))):
            chosen.append(json.loads(path.read_text(encoding="utf-8")))
    return chosen


def format_audit_case(case: dict[str, Any]) -> str:
    """One frozen case as text a reviewer can judge without opening the repository."""
    lines = [f"== {case['id']}  [{case['language']}, {case['category']}]"]
    if case["benchmark"] == "A":
        lines.append(f"   commit {case['commit'][:12]}: {case['subject']}")
        sites = case["sites"]
    else:
        subjects = case["subjects"]
        lines.append(f"   first    {case['first_commit'][:12]}: {subjects['first']}")
        lines.append(
            f"   followup {case['followup_commit'][:12]} (+{case['days_between']} days): "
            f"{subjects['followup']}"
        )
        sites = [
            *case["seed_sites"],
            {**case["target"], "path": "TARGET " + case["target"]["path"]},
        ]
    lines.append(f"   signature: {case['signature']}")
    for site in sites:
        test = " (test)" if site.get("is_test") else ""
        lines.append(f"   -- {site['path']}:{site['old_start']}{test}")
        lines += [f"      - {text}" for text in site["removed"]]
        lines += [f"      + {text}" for text in site["added"]]
    return "\n".join(lines) + "\n"


def cmd_audit(args: argparse.Namespace) -> int:
    for case in audit_sample(args.fixtures):
        sys.stdout.write(format_audit_case(case))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mine.py", description="Mine and freeze the siblint benchmarks."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_clone = sub.add_parser("clone", help="shallow-clone the benchmark projects")
    p_clone.add_argument("--repos", type=Path, default=REPOS_DIR)
    p_clone.add_argument("--jobs", type=int, default=5)
    p_clone.add_argument("projects", nargs="*")
    p_clone.set_defaults(func=cmd_clone)

    p_mine = sub.add_parser("mine", help="mine Benchmark A and B cases from the clones")
    p_mine.add_argument("--repos", type=Path, default=REPOS_DIR)
    p_mine.add_argument("--out", type=Path, default=MINED_DIR)
    p_mine.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    p_mine.add_argument("--max-commits", type=int, default=MAX_COMMITS)
    p_mine.add_argument(
        "--cap", action="append", default=[], metavar="PROJECT=N", help="per-project scan cap"
    )
    p_mine.add_argument("projects", nargs="*")
    p_mine.set_defaults(func=cmd_mine)

    p_stats = sub.add_parser("stats", help="print counts for the mined output")
    p_stats.add_argument("--mined", type=Path, default=MINED_DIR)
    p_stats.set_defaults(func=cmd_stats)

    p_freeze = sub.add_parser("freeze", help="write the frozen fixtures and the manifest")
    p_freeze.add_argument("--repos", type=Path, default=REPOS_DIR)
    p_freeze.add_argument("--mined", type=Path, default=MINED_DIR)
    p_freeze.add_argument("--fixtures", type=Path, default=FIXTURES_DIR)
    p_freeze.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    p_freeze.add_argument("--budget-mb", type=float, default=FIXTURE_BUDGET_BYTES / 1048576)
    p_freeze.add_argument("--limit-a", type=int, default=CASES_A_PER_PROJECT)
    p_freeze.add_argument("--limit-b", type=int, default=CASES_B_PER_PROJECT)
    p_freeze.set_defaults(func=cmd_freeze)

    p_audit = sub.add_parser("audit", help="print the seeded sample reviewed in AUDIT.md")
    p_audit.add_argument("--fixtures", type=Path, default=FIXTURES_DIR)
    p_audit.set_defaults(func=cmd_audit)

    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    sys.exit(main())
