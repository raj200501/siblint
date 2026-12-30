"""The searched corpus and its on-disk inverted index.

``Corpus`` lists the source files of a repository (respecting ``.gitignore``
and skipping generated, vendored, binary and oversized files), and hands out
parsed trees for the files a pattern could possibly match.

"Could possibly match" is decided by an inverted index kept in
``<repo>/.siblint/index.sqlite``.  For every file it stores a set of features:

* ``k`` -- each node kind that occurs,
* ``g`` -- each parent/child and grandparent/parent/child chain of node kinds
  (normalized AST-shape n-grams: names and literal values are not part of
  them),
* ``t`` -- each identifier and literal token,
* ``e`` -- each key of an enumeration site (for the parity analysis).

A pattern requires the features of its concrete part (the defect signature and
the kind of the edited parent); a file lacking any of them cannot contain a
match and is not parsed.  Pruning is therefore sound: it never drops a file
that exact matching would accept.

The index is content-addressed: features are stored per blob (BLAKE2 of the
file bytes and the language), files point at blobs, and a refresh only parses
files whose size or mtime changed *and* whose content hash is new.  Small
corpora are scanned directly and no index is written.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from typing import TYPE_CHECKING

from siblint.langs import CLS_IDENT, CLS_LITERAL, Lang, get_lang, spec_for_path
from siblint.pattern import SIG, Pattern
from siblint.tree import FlatTree, parse
from siblint.walk import SourceFile, WalkOptions, iter_source_files

if TYPE_CHECKING:
    from siblint.api import Config

__all__ = ["INDEX_MIN_FILES", "Corpus", "Index", "file_features", "required_features"]

INDEX_VERSION = "3"
INDEX_FILE = "index.sqlite"
INDEX_MIN_FILES = 64  # below this, scanning is cheaper than maintaining an index
_MASK = (1 << 63) - 1


def _h(tag: bytes, data: bytes) -> int:
    digest = hashlib.blake2b(tag + b"\0" + data, digest_size=8).digest()
    return int.from_bytes(digest, "big") & _MASK


def token_feature(raw: bytes) -> int:
    return _h(b"t", raw[:128])


def enum_key_feature(key: str) -> int:
    return _h(b"e", key.encode("utf-8", "replace")[:128])


class _Grams:
    """Per-language memo of kind n-gram feature ids."""

    def __init__(self, lang: Lang) -> None:
        self.names = lang.kind_names
        self.one: dict[int, int] = {}
        self.two: dict[tuple[int, int], int] = {}
        self.three: dict[tuple[int, int, int], int] = {}

    def k1(self, a: int) -> int:
        f = self.one.get(a)
        if f is None:
            f = self.one[a] = _h(b"k", self.names[a].encode())
        return f

    def k2(self, a: int, b: int) -> int:
        f = self.two.get((a, b))
        if f is None:
            f = self.two[(a, b)] = _h(b"g", f"{self.names[a]}/{self.names[b]}".encode())
        return f

    def k3(self, a: int, b: int, c: int) -> int:
        f = self.three.get((a, b, c))
        if f is None:
            key = f"{self.names[a]}/{self.names[b]}/{self.names[c]}".encode()
            f = self.three[(a, b, c)] = _h(b"g", key)
        return f


_GRAMS: dict[str, _Grams] = {}


def _grams(lang: Lang) -> _Grams:
    g = _GRAMS.get(lang.name)
    if g is None:
        g = _GRAMS[lang.name] = _Grams(lang)
    return g


def file_features(tree: FlatTree) -> set[int]:
    """The index features of one parsed file."""
    g = _grams(tree.lang)
    kind, parent, nxt, cls = tree.kind, tree.parent, tree.nxt, tree.cls
    kinds: set[int] = set()
    pairs: set[tuple[int, int]] = set()
    triples: set[tuple[int, int, int]] = set()
    tokens: set[bytes] = set()
    src, start, end = tree.src, tree.start, tree.end
    for i in range(len(kind)):
        k = kind[i]
        kinds.add(k)
        p = parent[i]
        if p >= 0:
            pk = kind[p]
            pairs.add((pk, k))
            gp = parent[p]
            if gp >= 0:
                triples.add((kind[gp], pk, k))
        if nxt[i] == i + 1 and cls[i] in (CLS_IDENT, CLS_LITERAL):
            tokens.add(src[start[i] : end[i]])
    feats = {g.k1(k) for k in kinds}
    feats.update(g.k2(a, b) for a, b in pairs)
    feats.update(g.k3(a, b, c) for a, b, c in triples)
    feats.update(token_feature(t) for t in tokens)
    from siblint.parity import enum_sites

    for site in enum_sites(tree):
        feats.update(enum_key_feature(key) for key in site.keys)
    return feats


def required_features(pat: Pattern) -> list[int]:
    """Features every file containing a match of ``pat`` must have."""
    g = _grams(pat.lang)
    req = [g.k1(pat.parent_kind)]
    req.extend(token_feature(raw) for raw in pat.sig_token_bytes)
    for root in pat.focus:
        if root.role != SIG:
            continue
        req.append(g.k2(pat.parent_kind, root.kind))
        stack = [(root, pat.parent_kind)]
        while stack:
            p, up = stack.pop()
            for c in p.children:
                if c.role == SIG:
                    req.append(g.k2(p.kind, c.kind))
                    req.append(g.k3(up, p.kind, c.kind))
                    stack.append((c, p.kind))
    return list(dict.fromkeys(req))


class Index:
    """SQLite-backed inverted index: feature -> blobs, path -> blob."""

    def __init__(self, directory: str) -> None:
        os.makedirs(directory, exist_ok=True)
        ignore = os.path.join(directory, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="utf-8") as fh:
                fh.write("*\n")
        self.path = os.path.join(directory, INDEX_FILE)
        self.db = sqlite3.connect(self.path)
        self.parsed = 0
        self.reused = 0
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=OFF")
            self._init()
        except sqlite3.Error:
            self.db.close()
            raise

    def _init(self) -> None:
        db = self.db
        db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        row = db.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        if row is None or row[0] != INDEX_VERSION:
            for table in ("files", "blobs", "postings"):
                db.execute(f"DROP TABLE IF EXISTS {table}")
            db.execute("INSERT OR REPLACE INTO meta VALUES('version', ?)", (INDEX_VERSION,))
        db.execute(
            "CREATE TABLE IF NOT EXISTS blobs("
            "id INTEGER PRIMARY KEY, hash TEXT UNIQUE, lang TEXT, nodes INTEGER)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS files("
            "path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, blob INTEGER)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS postings("
            "feat INTEGER, blob INTEGER, PRIMARY KEY(feat, blob)) WITHOUT ROWID"
        )
        db.commit()

    def close(self) -> None:
        self.db.close()

    def refresh(self, files: Sequence[SourceFile]) -> None:
        """Bring the index in line with ``files`` (the current working tree)."""
        db = self.db
        known = {
            path: (size, mtime, blob)
            for path, size, mtime, blob in db.execute(
                "SELECT path, size, mtime_ns, blob FROM files"
            )
        }
        grammar: dict[str, str] = {}
        for f in files:
            row = known.pop(f.path, None)
            if row is not None and row[0] == f.size and row[1] == f.mtime_ns:
                self.reused += 1
                continue
            spec = spec_for_path(f.path)
            if spec is None:
                continue
            try:
                with open(f.abspath, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            lang = get_lang(spec.name)
            fp = grammar.get(lang.name)
            if fp is None:
                fp = grammar[lang.name] = lang.fingerprint()
            digest = hashlib.blake2b(data, digest_size=20, person=fp.encode()[:16]).hexdigest()
            got = db.execute("SELECT id FROM blobs WHERE hash=?", (digest,)).fetchone()
            if got is None:
                tree = parse(lang, data)
                feats = file_features(tree)
                cur = db.execute(
                    "INSERT INTO blobs(hash, lang, nodes) VALUES(?, ?, ?)",
                    (digest, lang.name, len(tree)),
                )
                blob = cur.lastrowid
                db.executemany(
                    "INSERT OR IGNORE INTO postings VALUES(?, ?)", ((x, blob) for x in feats)
                )
                self.parsed += 1
            else:
                blob = got[0]
                self.reused += 1
            db.execute(
                "INSERT OR REPLACE INTO files VALUES(?, ?, ?, ?)",
                (f.path, f.size, f.mtime_ns, blob),
            )
        if known:
            db.executemany("DELETE FROM files WHERE path=?", ((p,) for p in known))
        stale = [
            r[0]
            for r in db.execute("SELECT id FROM blobs WHERE id NOT IN (SELECT blob FROM files)")
        ]
        if stale:
            db.executemany("DELETE FROM postings WHERE blob=?", ((b,) for b in stale))
            db.executemany("DELETE FROM blobs WHERE id=?", ((b,) for b in stale))
        db.commit()

    def paths_with_all(self, feats: Iterable[int], lang: str) -> set[str]:
        """Paths of files (of ``lang``) whose blob has every feature in ``feats``."""
        blobs: set[int] | None = None
        for feat in feats:
            rows = {
                r[0] for r in self.db.execute("SELECT blob FROM postings WHERE feat=?", (feat,))
            }
            blobs = rows if blobs is None else blobs & rows
            if not blobs:
                return set()
        return self._paths(blobs, lang)

    def paths_with_any(self, feats: Iterable[int], lang: str, at_least: int = 1) -> set[str]:
        counts: dict[int, int] = {}
        for feat in feats:
            for (blob,) in self.db.execute("SELECT blob FROM postings WHERE feat=?", (feat,)):
                counts[blob] = counts.get(blob, 0) + 1
        return self._paths({b for b, n in counts.items() if n >= at_least}, lang)

    def _paths(self, blobs: set[int] | None, lang: str) -> set[str]:
        out: set[str] = set()
        query = "SELECT f.path, f.blob FROM files f JOIN blobs b ON b.id = f.blob WHERE b.lang=?"
        for path, blob in self.db.execute(query, (lang,)):
            if blobs is None or blob in blobs:
                out.add(path)
        return out

    def counts(self) -> dict[str, int]:
        db = self.db
        return {
            "files": db.execute("SELECT COUNT(*) FROM files").fetchone()[0],
            "blobs": db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0],
            "postings": db.execute("SELECT COUNT(*) FROM postings").fetchone()[0],
        }


def _open_index(directory: str, files: Sequence[SourceFile]) -> Index | None:
    """The index in ``directory``, brought up to date, or ``None`` to scan instead.

    The index is a cache.  A file that is not a database (a truncated copy, a
    file from something else) is replaced once.  A directory that cannot be
    written, or an index another process holds locked, is left alone and the
    check scans every file.
    """
    for attempt in range(2):
        index: Index | None = None
        try:
            index = Index(directory)
            index.refresh(files)
            return index
        except sqlite3.DatabaseError as exc:
            if index is not None:
                index.close()
            # Locked and read-only databases raise subclasses; only the plain
            # error means that the file itself is unusable.
            if type(exc) is not sqlite3.DatabaseError or attempt or not _discard(directory):
                return None
        except (OSError, sqlite3.Error):
            if index is not None:
                index.close()
            return None
    return None


def _discard(directory: str) -> bool:
    """Remove the index file in ``directory`` (and its journal); true if it is gone."""
    try:
        for suffix in ("", "-wal", "-shm"):
            path = os.path.join(directory, INDEX_FILE + suffix)
            if os.path.isfile(path) and not os.path.islink(path):
                os.remove(path)
    except OSError:
        return False
    return not os.path.lexists(os.path.join(directory, INDEX_FILE))


class Corpus:
    """The files of one repository that siblint searches."""

    def __init__(self, root: str, cfg: Config, *, force_index: bool = False) -> None:
        self.root = root
        self.cfg = cfg
        files, self.skipped = iter_source_files(root, WalkOptions(max_file_size=cfg.max_file_size))
        self.files: dict[str, SourceFile] = {f.path: f for f in files}
        self.by_lang: dict[str, list[str]] = {}
        for f in files:
            spec = spec_for_path(f.path)
            if spec is not None:
                self.by_lang.setdefault(spec.name, []).append(f.path)
        self.index: Index | None = None
        if force_index or (cfg.use_index and len(files) >= INDEX_MIN_FILES):
            self.index = _open_index(cfg.index_dir or os.path.join(root, ".siblint"), files)
        self._shortlists: dict[str, set[str] | None] = {}
        self.files_parsed = 0

    def shortlist(self, pat: Pattern) -> set[str] | None:
        """Paths that may contain a match (``None`` means every file)."""
        if self.index is None:
            return None
        got = self._shortlists.get(pat.fingerprint, ...)
        if got is ...:
            got = self.index.paths_with_all(required_features(pat), pat.lang.name)
            self._shortlists[pat.fingerprint] = got
        assert got is None or isinstance(got, set)
        return got

    def may_match(self, pat: Pattern, path: str) -> bool:
        short = self.shortlist(pat)
        return short is None or path in short

    def paths(self, lang: str) -> list[str]:
        return self.by_lang.get(lang, [])

    def read(self, path: str) -> bytes | None:
        f = self.files.get(path)
        if f is None:
            return None
        try:
            with open(f.abspath, "rb") as fh:
                return fh.read()
        except OSError:
            return None

    def tree(self, lang: Lang, path: str) -> FlatTree | None:
        data = self.read(path)
        if data is None or b"\0" in data[:8192]:
            return None
        self.files_parsed += 1
        return parse(lang, data)

    def trees(self, lang: Lang, patterns: Sequence[Pattern]) -> Iterator[tuple[str, FlatTree]]:
        """Parsed trees of every file some pattern in ``patterns`` may match."""
        wanted: set[str] | None = set()
        for pat in patterns:
            short = self.shortlist(pat)
            if short is None:
                wanted = None
                break
            assert wanted is not None
            wanted |= short
        for path in self.paths(lang.name):
            if wanted is not None and path not in wanted:
                continue
            tree = self.tree(lang, path)
            if tree is not None:
                yield path, tree

    def enum_paths(self, lang: str, keys: Iterable[str]) -> list[str]:
        """Files that may hold an enumeration site sharing two keys of ``keys``."""
        if self.index is None:
            return self.paths(lang)
        feats = [enum_key_feature(k) for k in keys]
        hits = self.index.paths_with_any(feats, lang, at_least=min(2, len(feats)))
        return [p for p in self.paths(lang) if p in hits]

    def stats(self) -> dict[str, float]:
        out = {
            "files": float(len(self.files)),
            "files_parsed": float(self.files_parsed),
            "indexed": 1.0 if self.index is not None else 0.0,
        }
        if self.index is not None:
            out["index_files_parsed"] = float(self.index.parsed)
            out["index_files_reused"] = float(self.index.reused)
        return out
