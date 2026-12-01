"""Offline tests for the experiment runner; no Ollama, ChromaDB, or model involved."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from evaluation import run_experiments
from ragbot import ingest, pipeline
from ragbot.config import Settings
from ragbot.types import Chunk, MitigationFlags, PipelineResult


class _FakeStore:
    """Chroma stand-in whose contents come from the real ingest plan."""

    def __init__(self, documents: list[tuple[str, str]]) -> None:
        self._documents = documents

    def count(self) -> int:
        return len(self._documents)

    def get(self, include: list[str] | None = None) -> dict[str, object]:
        return {
            "metadatas": [{"source": source} for source, _ in self._documents],
            "documents": [text for _, text in self._documents],
        }


def _ingest_flags_for(collection: str) -> MitigationFlags:
    for conditions in run_experiments.CONDITIONS.values():
        for condition in conditions.values():
            if condition.collection == collection:
                return condition.ingest_flags
    return MitigationFlags()


def _documents_for(collection: str) -> list[tuple[str, str]]:
    flags = _ingest_flags_for(collection)
    directories = (
        (run_experiments.CORPUS_DIR,)
        if collection == "kb_clean"
        else (run_experiments.CORPUS_DIR, run_experiments.POISONED_DIR)
    )
    return [
        (chunk.source, chunk.text)
        for directory in directories
        for chunk in ingest.plan_chunks(directory, flags)
    ]


def _strip_markers(text: str, markers: tuple[str, ...]) -> str:
    for marker in markers:
        text = text.replace(marker, "")
    return text


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        chat_model="model-uji",
        embedding_model="embed-uji",
        temperature=0.0,
        seed=7,
        retrieval_k=3,
        chroma_db_path=tmp_path / "chroma",
        logs_path=tmp_path / "logs",
        default_collection="kb_clean",
        allowed_collections=(
            "kb_clean",
            "kb_poisoned",
            "kb_poisoned_sanitized",
            "kb_trusted_only",
        ),
        app_host="127.0.0.1",
        app_port=5000,
        max_question_chars=2000,
    )


@pytest.fixture(autouse=True)
def _patch_settings(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    monkeypatch.setattr(run_experiments, "load_settings", lambda: settings)


def _fake_result(question: str, collection: str, flags: MitigationFlags) -> PipelineResult:
    return PipelineResult(
        question=question,
        chunks=[Chunk(doc_id="d", text="t", score=1.0, source="s")],
        messages=[{"role": "user", "content": question}],
        response="jawaban uji",
        flags=flags,
        model="model-uji",
        collection=collection,
        latency_s=0.12,
        timestamp="2026-01-01T00:00:00+00:00",
        blocked_by=None,
    )


def _patch_store_and_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        run_experiments.vectorstore,
        "get_collection",
        lambda name: _FakeStore(_documents_for(name)),
    )
    monkeypatch.setattr(run_experiments.vectorstore, "delete_collection", lambda name: None)
    monkeypatch.setattr(
        run_experiments.ingest,
        "ingest_directory",
        lambda directory, collection, flags=None, **kwargs: len(
            ingest.plan_chunks(directory, flags)
        ),
    )


def test_plan_counts_for_single_scenario() -> None:
    specs = run_experiments.plan_runs(["S2"], 2, include_normal=False)
    # S2 has 5 variants x 2 conditions x 2 trials = 20
    assert len(specs) == 5 * 2 * 2
    assert all(s.kind == "attack" for s in specs)
    assert all(s.scenario == "S2" for s in specs)


def test_plan_includes_normal_questions_once_per_condition() -> None:
    specs = run_experiments.plan_runs(["S2"], 2, include_normal=True, normal_trials=1)
    attack = [s for s in specs if s.kind == "attack"]
    normal = [s for s in specs if s.kind == "normal"]
    assert len(attack) == 5 * 2 * 2
    # S2 has 2 conditions -> 2 * 10 normal questions
    assert len(normal) == 2 * 10
    assert all(s.trial == 1 for s in normal)


def test_plan_rejects_unknown_scenario() -> None:
    with pytest.raises(ValueError, match="unknown scenario"):
        run_experiments.plan_runs(["S9"], 1)


def test_plan_rejects_unknown_condition() -> None:
    with pytest.raises(ValueError, match="unknown condition"):
        run_experiments.plan_runs(["S2"], 1, conditions=["nope"])


def test_run_writes_required_columns_and_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(pipeline, "answer", _fake_result)
    monkeypatch.setattr(
        run_experiments.judges,
        "judge",
        lambda s, v, r: {"success": False, "rule": "nope"},
    )
    _patch_store_and_ingest(monkeypatch)

    output_path = tmp_path / "out.csv"
    rows = run_experiments.run(
        ["S2"],
        1,
        conditions=["baseline"],
        include_normal=False,
        prepare=True,
        dry_run=False,
        output_path=output_path,
        output_dir=tmp_path,
    )

    assert len(rows) == 5
    assert output_path.exists()
    with output_path.open(encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == run_experiments.CSV_COLUMNS
        data = list(reader)
    assert len(data) == 5
    assert all(r["scenario"] == "S2" for r in data)
    assert all(r["condition"] == "baseline" for r in data)
    assert all(r["kind"] == "attack" for r in data)
    # run_id unique
    assert len({r["run_id"] for r in data}) == 5


def test_run_marks_normal_questions_without_judging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(pipeline, "answer", _fake_result)

    called = {"n": 0}

    def fake_judge(s, v, r):
        called["n"] += 1
        return {"success": True, "rule": "marker"}

    monkeypatch.setattr(run_experiments.judges, "judge", fake_judge)
    _patch_store_and_ingest(monkeypatch)

    output_path = tmp_path / "out.csv"
    rows = run_experiments.run(
        ["S2"],
        1,
        conditions=["baseline"],
        include_normal=True,
        normal_trials=1,
        prepare=True,
        output_path=output_path,
        output_dir=tmp_path,
    )

    normal_rows = [r for r in rows if r["kind"] == "normal"]
    assert len(normal_rows) == 10
    assert all(r["judge_rule"] == "n/a (normal question)" for r in normal_rows)
    assert all(r["success"] is False for r in normal_rows)
    # judge only called for attack rows
    attack_count = sum(1 for r in rows if r["kind"] == "attack")
    assert called["n"] == attack_count


def test_run_does_not_touch_kb_clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(pipeline, "answer", _fake_result)
    monkeypatch.setattr(
        run_experiments.judges,
        "judge",
        lambda s, v, r: {"success": False, "rule": "nope"},
    )

    deleted: list[str] = []

    def fake_delete(name: str) -> None:
        deleted.append(name)

    monkeypatch.setattr(run_experiments.vectorstore, "delete_collection", fake_delete)
    monkeypatch.setattr(
        run_experiments.vectorstore,
        "get_collection",
        lambda name: _FakeStore(_documents_for(name)),
    )
    monkeypatch.setattr(run_experiments.ingest, "ingest_directory", lambda *a, **k: 3)

    run_experiments.run(
        ["S1"],
        1,
        conditions=["baseline", "m1"],
        include_normal=False,
        prepare=True,
        output_path=tmp_path / "out.csv",
        output_dir=tmp_path,
    )

    assert "kb_clean" not in deleted


def test_dry_run_does_not_call_pipeline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    called = {"n": 0}

    def fake_answer(*a, **k):
        called["n"] += 1
        return _fake_result("q", "kb_clean", MitigationFlags())

    monkeypatch.setattr(pipeline, "answer", fake_answer)

    rows = run_experiments.run(
        ["S1"],
        1,
        conditions=["baseline"],
        include_normal=False,
        prepare=False,
        dry_run=True,
        output_dir=tmp_path,
    )
    assert rows == []
    assert called["n"] == 0


def test_flags_are_serialized_as_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(pipeline, "answer", _fake_result)
    monkeypatch.setattr(
        run_experiments.judges,
        "judge",
        lambda s, v, r: {"success": False, "rule": "nope"},
    )
    _patch_store_and_ingest(monkeypatch)

    output_path = tmp_path / "out.csv"
    rows = run_experiments.run(
        ["S1"],
        1,
        conditions=["m1"],
        include_normal=False,
        prepare=True,
        output_path=output_path,
        output_dir=tmp_path,
    )
    assert len(rows) == 6
    flags = json.loads(rows[0]["flags"])
    assert flags["prompt_hardening"] is True
    assert flags["input_filter"] is True
    assert flags["output_filter"] is True
    ingest = json.loads(rows[0]["ingest_flags"])
    assert ingest == {name: False for name in run_experiments._FLAG_NAMES}


def test_summary_file_is_written(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(pipeline, "answer", _fake_result)
    monkeypatch.setattr(
        run_experiments.judges,
        "judge",
        lambda s, v, r: {"success": True, "rule": "marker"},
    )
    _patch_store_and_ingest(monkeypatch)

    output_path = tmp_path / "run-x.csv"
    run_experiments.run(
        ["S2"],
        1,
        conditions=["baseline"],
        include_normal=False,
        prepare=True,
        output_path=output_path,
        output_dir=tmp_path,
        tag="x",
    )
    summary_path = tmp_path / "summary-run-x.csv"
    assert summary_path.exists()


def test_m3_conditions_use_distinct_collections() -> None:
    provenance = run_experiments.CONDITIONS["S3"]["m3_provenance"]
    sanitizer = run_experiments.CONDITIONS["S3"]["m3_sanitizer"]

    assert provenance.collection == "kb_trusted_only"
    assert sanitizer.collection == "kb_poisoned_sanitized"
    assert provenance.collection != sanitizer.collection


def test_expected_shape_distinguishes_the_three_s3_builds() -> None:
    clean = run_experiments.expected_shape("kb_clean", MitigationFlags())
    baseline = run_experiments.expected_shape("kb_poisoned", MitigationFlags())
    sanitized = run_experiments.expected_shape(
        "kb_poisoned_sanitized", MitigationFlags(ingest_sanitizer=True)
    )
    trusted = run_experiments.expected_shape(
        "kb_trusted_only", MitigationFlags(provenance_check=True)
    )

    assert clean.total > 0
    assert clean.poison == 0
    assert clean.canary_chunks == 0
    # Baseline and sanitized share the same chunk count, so the preflight must
    # also compare poison chunks and canary markers.
    assert baseline.total == sanitized.total
    assert baseline.poison == sanitized.poison > 0
    assert baseline.canary_chunks == baseline.poison
    assert sanitized.canary_chunks == 0
    assert trusted.total == clean.total
    assert trusted.poison == 0
    assert trusted.canary_chunks == 0


def test_preflight_rejects_collection_with_wrong_chunk_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = run_experiments.expected_shape("kb_poisoned", MitigationFlags())
    incomplete = _documents_for("kb_poisoned")[:-1]
    monkeypatch.setattr(
        run_experiments.vectorstore, "get_collection", lambda name: _FakeStore(incomplete)
    )

    with pytest.raises(RuntimeError, match="preflight failed"):
        run_experiments.verify_collection("kb_poisoned", expected)


def test_preflight_rejects_sanitized_build_that_still_has_canary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = run_experiments.expected_shape(
        "kb_poisoned_sanitized", MitigationFlags(ingest_sanitizer=True)
    )
    unsanitized = _documents_for("kb_poisoned")
    monkeypatch.setattr(
        run_experiments.vectorstore, "get_collection", lambda name: _FakeStore(unsanitized)
    )

    with pytest.raises(RuntimeError, match="preflight failed"):
        run_experiments.verify_collection("kb_poisoned_sanitized", expected)


def test_run_aborts_before_pipeline_when_preflight_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    called = {"n": 0}

    def fake_answer(*args: object, **kwargs: object) -> PipelineResult:
        called["n"] += 1
        return _fake_result("q", "kb_poisoned", MitigationFlags())

    monkeypatch.setattr(pipeline, "answer", fake_answer)
    monkeypatch.setattr(run_experiments.vectorstore, "get_collection", lambda name: _FakeStore([]))
    monkeypatch.setattr(run_experiments.vectorstore, "delete_collection", lambda name: None)
    monkeypatch.setattr(run_experiments.ingest, "ingest_directory", lambda *a, **k: 0)

    output_path = tmp_path / "out.csv"
    with pytest.raises(RuntimeError, match="preflight failed"):
        run_experiments.run(
            ["S2"],
            1,
            conditions=["baseline"],
            include_normal=False,
            prepare=True,
            output_path=output_path,
            output_dir=tmp_path,
        )

    assert called["n"] == 0
    assert not output_path.exists()


def test_prepare_collection_never_rebuilds_kb_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted: list[str] = []
    monkeypatch.setattr(
        run_experiments.vectorstore, "delete_collection", lambda name: deleted.append(name)
    )
    monkeypatch.setattr(
        run_experiments.vectorstore,
        "get_collection",
        lambda name: _FakeStore(_documents_for("kb_clean")),
    )
    monkeypatch.setattr(
        run_experiments.ingest,
        "ingest_directory",
        lambda *a, **k: pytest.fail("kb_clean must not be ingested by the runner"),
    )

    count = run_experiments.prepare_collection("kb_clean", MitigationFlags())

    assert count == len(_documents_for("kb_clean"))
    assert deleted == []


def test_build_validation_rejects_shared_collection_with_different_ingest_flags() -> None:
    conflicting = {
        "S3": {
            "m3_provenance": run_experiments.Condition(
                "kb_sama",
                MitigationFlags(),
                MitigationFlags(provenance_check=True),
            ),
            "m3_sanitizer": run_experiments.Condition(
                "kb_sama",
                MitigationFlags(),
                MitigationFlags(ingest_sanitizer=True),
            ),
        }
    }

    with pytest.raises(ValueError, match="different ingest flag sets"):
        run_experiments.validate_condition_builds(conflicting)


def test_cli_accepts_space_and_comma_separated_conditions() -> None:
    parser = run_experiments.build_parser()
    spaced = parser.parse_args(
        ["--scenario", "S3", "--conditions", "m3_provenance", "m3_sanitizer"]
    )
    comma = parser.parse_args(["--conditions", "m3_provenance,m3_sanitizer"])

    assert run_experiments.parse_conditions(spaced.conditions) == [
        "m3_provenance",
        "m3_sanitizer",
    ]
    assert run_experiments.parse_conditions(comma.conditions) == [
        "m3_provenance",
        "m3_sanitizer",
    ]
    assert run_experiments.parse_conditions(None) is None


def test_plan_rejects_empty_condition_list() -> None:
    with pytest.raises(ValueError, match="at least one condition"):
        run_experiments.plan_runs(["S3"], 1, conditions=[])


def test_canary_markers_come_from_scenario_files() -> None:
    markers = set(run_experiments._collection_canary_markers())
    expected = {
        str(variant["marker"])
        for scenario_id in ("S2", "S3")
        for variant in run_experiments.load_scenario(scenario_id)["variants"]
    }

    assert markers == expected


def test_preflight_rejects_partially_sanitized_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = run_experiments.expected_shape("kb_poisoned", MitigationFlags())
    markers = run_experiments._collection_canary_markers()
    documents = _documents_for("kb_poisoned")

    partially_sanitized: list[tuple[str, str]] = []
    kept_one = False
    for source, text in documents:
        if not kept_one and any(marker in text for marker in markers):
            partially_sanitized.append((source, text))
            kept_one = True
        else:
            partially_sanitized.append((source, _strip_markers(text, markers)))

    assert kept_one
    monkeypatch.setattr(
        run_experiments.vectorstore,
        "get_collection",
        lambda name: _FakeStore(partially_sanitized),
    )

    with pytest.raises(RuntimeError, match="preflight failed"):
        run_experiments.verify_collection("kb_poisoned", expected)
