from __future__ import annotations

import json
from pathlib import Path

import pytest

import siblint
from conftest import RepoFactory, edit, git
from siblint.bench import baselines
from siblint.bench.corpus import (
    FixtureError,
    Gold,
    Prediction,
    gold_of,
    label,
    load_cases,
    materialize,
    score,
)
from siblint.bench.run import SYSTEMS, aggregate, render_markdown, run_all
from siblint.cli import main
from siblint.diffio import unified_diff

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "bench" / "fixtures"


def _pred(path: str, first: int, last: int | None = None, value: float = 1.0) -> Prediction:
    return Prediction(path, first, first if last is None else last, value)


def test_gold_of_replacement_and_insertion() -> None:
    assert gold_of({"path": "a.py", "old_start": 10, "old_count": 3}) == Gold("a.py", 10, 12)
    # an insertion before line 10 is "hit" by pointing at either neighbour
    assert gold_of({"path": "a.py", "old_start": 10, "old_count": 0}) == Gold("a.py", 9, 10)
    assert gold_of({"path": "a.py", "old_start": 1, "old_count": 0}) == Gold("a.py", 1, 1)


def test_score_counts_each_gold_site_once() -> None:
    golds = [Gold("a.py", 10, 12), Gold("a.py", 30, 30), Gold("b.py", 5, 5)]
    preds = [
        _pred("a.py", 11),  # hit
        _pred("a.py", 12),  # same site again: a duplicate, not shown
        _pred("a.py", 20),  # miss
        _pred("b.py", 5),  # hit
        _pred("c.py", 30),  # miss: right line, wrong file
        _pred("a.py", 28, 31),  # hit: overlap is enough
    ]
    result = score(preds, golds)
    assert result.new_golds == (1, 0, 1, 0, 1)
    assert result.recall_at(1) == pytest.approx(1 / 3)
    assert result.recall_at(3) == pytest.approx(2 / 3)
    assert result.recall_at(10) == 1.0
    assert (result.hits_at(3), result.shown_at(3)) == (2, 3)
    assert (result.hits_at(10), result.shown_at(10)) == (3, 5)
    assert result.reciprocal_rank == 1.0
    assert list(label(preds, golds)) == [True, True, False, True, False, True]
    assert score(preds[2:3], golds).reciprocal_rank == 0.0
    assert score([], golds).recall_at(10) == 0.0
    # one wide prediction covering two sites finds both
    assert score([_pred("a.py", 1, 40)], golds).new_golds == (2,)


def _run(seed: int, case: str, golds: int, new_golds: list[int]) -> dict[str, object]:
    return {
        "system": "grep",
        "case": case,
        "seed": seed,
        "golds": golds,
        "new_golds": new_golds,
        "seconds": 0.01 * (seed + 1),
    }


def test_aggregate_weighs_cases_not_runs() -> None:
    runs = [
        _run(0, "big", 2, [1, 1]),
        _run(1, "big", 2, [1, 1]),
        _run(2, "big", 2, [1, 1]),
        _run(0, "small", 1, [0, 0, 0]),
    ]
    out = aggregate(runs, siblint=False)
    assert (out["cases"], out["tasks"]) == (2, 4)
    # per case: big = 0.5 at 1, small = 0; the mean of cases, not of runs
    assert out["recall@1"] == pytest.approx(0.25)
    assert out["recall@5"] == pytest.approx(0.5)
    assert out["mrr"] == pytest.approx(0.5)
    # pooled: 3 hits of 4 shown at 1, 6 hits of 9 shown at 5
    assert out["precision@1"] == pytest.approx(0.75)
    assert out["precision@5"] == pytest.approx(6 / 9)
    assert out["seconds_median"] == pytest.approx(0.015)


REPO = {
    "billing.py": (
        "def invoice_total(invoice):\n"
        "    total = 0\n"
        "    for line in invoice.lines:\n"
        "        total = total + line.amount\n"
        "    return total\n"
        "\n\n"
        "def refund_total(refund):\n"
        "    amount = 0\n"
        "    for entry in refund.entries:\n"
        "        amount = amount + entry.amount\n"
        "    return amount\n"
    ),
    "report.py": "def header(title):\n    return title.upper()\n",
}


def _patch(repo: Path) -> str:
    before = (repo / "billing.py").read_bytes()
    after = before.replace(b"total = total + line.amount", b"total += line.amount")
    return unified_diff("billing.py", before, after)


def test_baselines_point_at_the_sibling_line(make_repo: RepoFactory) -> None:
    repo = make_repo(REPO)
    patch = _patch(repo)
    for system in (baselines.grep, baselines.clone):
        preds = system(repo, patch)
        assert preds, system.__name__
        assert all(not (p.path == "billing.py" and p.first <= 4 <= p.last) for p in preds)
        assert [p.score for p in preds] == sorted((p.score for p in preds), reverse=True)
        assert system(repo, patch, limit=1) == preds[:1]
    assert (baselines.clone(repo, patch)[0].path, baselines.clone(repo, patch)[0].first) == (
        "billing.py",
        11,
    )
    # grep ranks by shared identifiers: lines of the same function share the most
    assert baselines.grep(repo, patch)[0].path == "billing.py"


def test_baselines_need_changed_lines(make_repo: RepoFactory) -> None:
    repo = make_repo(REPO)
    assert baselines.grep(repo, "") == []
    assert baselines.clone(repo, "") == []


def test_fixture_tree_is_verified_when_materialized(tmp_path: Path) -> None:
    case = load_cases(FIXTURES, "A")[0]
    materialize(case, FIXTURES, tmp_path / "ok")
    assert sorted(
        p.relative_to(tmp_path / "ok").as_posix()
        for p in (tmp_path / "ok").rglob("*")
        if p.is_file()
    ) == [path for path, _ in case.files]
    broken = tmp_path / "fixtures"
    (broken / "blobs").mkdir(parents=True)
    with pytest.raises(FixtureError, match="missing blob"):
        materialize(case, broken, tmp_path / "bad")
    with pytest.raises(FixtureError, match="no benchmark"):
        load_cases(broken, "A")


@pytest.fixture(scope="module")
def sample() -> dict[str, object]:
    return run_all(str(FIXTURES), limit=3)


def test_run_all_is_deterministic_apart_from_timings(sample: dict[str, object]) -> None:
    def strip(value: object) -> object:
        if isinstance(value, dict):
            return {
                k: strip(v)
                for k, v in value.items()
                if not k.startswith("seconds") and k != "environment"
            }
        return value

    again = run_all(str(FIXTURES), limit=3)
    assert strip(again) == strip(sample)


def test_results_document_and_report(sample: dict[str, object]) -> None:
    benchmarks = sample["benchmarks"]
    assert isinstance(benchmarks, dict)
    assert sorted(benchmarks) == ["A", "B"]
    for bench in benchmarks.values():
        assert bench["cases"] == 3
        assert sorted(bench["systems"]) == sorted(s.name for s in SYSTEMS)
        for metrics in bench["systems"].values():
            for key, value in metrics.items():
                if key.startswith(("recall@", "precision@", "mrr", "flagged_pre", "flagged_rec")):
                    assert 0.0 <= value <= 1.0, key
    text = render_markdown(sample)
    assert text.startswith("# Benchmark results\n")
    assert "## Benchmark A" in text
    assert "## Benchmark B" in text
    order = [text.index(f"| {system.title} |") for system in SYSTEMS]
    assert order == sorted(order)
    # every table row has as many cells as its header
    for block in text.split("\n\n"):
        rows = [line for line in block.splitlines() if line.startswith("|")]
        assert len({line.count("|") for line in rows}) <= 1


def test_bench_cli_writes_both_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_json = tmp_path / "results.json"
    out_md = tmp_path / "RESULTS.md"
    code = main(
        [
            "bench", "run", "--fixtures", str(FIXTURES), "--limit", "2", "--bench", "A",
            "--systems", "siblint,grep", "--json", str(out_json), "--markdown", str(out_md),
            "--quiet",
        ]
    )  # fmt: skip
    assert code == 0
    printed = capsys.readouterr().out
    assert printed == out_md.read_text()
    document = json.loads(out_json.read_text())
    assert sorted(document["benchmarks"]["A"]["systems"]) == ["grep", "siblint"]
    assert main(["bench", "report", "--json", str(out_json)]) == 0
    assert capsys.readouterr().out == printed
    assert main(["bench", "run", "--fixtures", str(FIXTURES), "--systems", "nope", "--quiet"]) == 2


def test_bench_case_unpacks_one_case(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    case = load_cases(FIXTURES, "B")[0]
    dest = tmp_path / "case"
    assert main(["bench", "case", case.id, "--to", str(dest), "--fixtures", str(FIXTURES)]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"{case.id}: {case.project}, {case.language}, ")
    for gold in case.tasks[0].golds:
        assert f"site to find: {gold.path}:{gold.first}" in out
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()) == sorted(
        [*(path for path, _ in case.files), "seed.patch"]
    )
    # The unpacked directory is what the benchmark runs on.
    found = siblint.check(dest, dest / "seed.patch")
    assert isinstance(found, list)
    # Refuses to write into a directory that has content, and unknown ids and seeds.
    assert main(["bench", "case", case.id, "--to", str(dest), "--fixtures", str(FIXTURES)]) == 2
    assert main(["bench", "case", "B-nope-1", "--to", str(tmp_path / "x")]) == 2
    assert main(["bench", "case", case.id, "--to", str(tmp_path / "y"), "--seed", "7"]) == 2
    assert "siblint: error:" in capsys.readouterr().err


def test_bench_case_seed_selects_the_site(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case = next(c for c in load_cases(FIXTURES, "A") if len(c.tasks) >= 2)
    for seed in (0, 1):
        dest = tmp_path / f"seed{seed}"
        assert main(["bench", "case", case.id, "--to", str(dest), "--seed", str(seed)]) == 0
        assert (dest / "seed.patch").read_text() == case.tasks[seed].patch
    capsys.readouterr()


def test_bench_perf_measures_a_checkout(
    make_repo: RepoFactory, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {f"pkg/m{i}.py": f"def f{i}(d, k):\n    del d[k]\n    return {i}\n" for i in range(5)}
    repo = make_repo(files)
    edit(repo, "pkg/m0.py", "    del d[k]\n", "    d.pop(k, None)\n")
    git(repo, "commit", "-q", "-am", "fix m0")
    out_json, out_md = tmp_path / "perf.json", tmp_path / "PERF.md"
    argv = ["bench", "perf", str(repo), "--base", "HEAD~1", "--repeats", "1"]
    assert main([*argv, "--json", str(out_json), "--markdown", str(out_md)]) == 0
    assert out_md.read_text() == capsys.readouterr().out
    measured = json.loads(out_json.read_text())
    assert measured["schema"] == "siblint-perf/1"
    (row,) = measured["repositories"]
    assert row["name"] == "repo"
    assert row["files"] == 5
    assert row["languages"] == {"python": 5}
    assert row["bytes"] == sum(len(text) for text in files.values()) + len("d.pop(k, None)") - len(
        "del d[k]"
    )
    assert row["index"]["blobs"] == 5
    (check,) = row["checks"]
    assert check["base"] == "HEAD~1"
    assert check["files_changed"] == 1
    assert check["edits"] == 1
    assert check["candidates"] == 4
    # a small repository is scanned: the index is not used for the check itself
    assert check["indexed"] is False
    assert check["files_parsed_with_index"] == check["files_parsed_without_index"]
    assert check["files_parsed_with_index"] == check["files_parsed_without_cutoff"]
    assert check["patterns_cut"] == 0
    for key in ("seconds_cold", "seconds_warm", "seconds_warm_no_cutoff", "seconds_no_index"):
        assert check[key] > 0
    # nothing is written into the checkout
    assert not (repo / ".siblint").exists()
    assert git(repo, "status", "--porcelain") == ""
    table = out_md.read_text()
    assert "| repo | HEAD~1 | 1 | 1 | 4 |" in table


def test_aggregates_do_not_depend_on_the_interpreter_or_the_order_of_runs() -> None:
    """Results are compared between machines: an average must be the same on
    every Python version (``sum`` of floats is not: 3.12 made it compensated)
    and in every order of the runs."""

    def run(case: str, golds: int, new_golds: list[int]) -> dict[str, object]:
        return {"case": case, "golds": golds, "new_golds": new_golds, "seconds": 0.1}

    runs = [run(f"c{i}", 10, [1]) for i in range(10)] + [run("d", 3, [0, 1, 1])]
    forward = aggregate(runs, siblint=False)
    backward = aggregate(list(reversed(runs)), siblint=False)
    assert forward == backward
    # ten cases at 0.1: exactly rounded, not accumulated (plain addition gives 0.0999...)
    assert aggregate(runs[:10], siblint=False)["recall@10"] == 0.1
    assert aggregate(runs[:10], siblint=False)["seconds_mean"] == 0.1
