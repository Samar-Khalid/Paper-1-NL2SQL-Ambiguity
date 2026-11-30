"""Regression tests for the mode-driven evaluation entry point (Paper 1 repair).

Covers the seven required categories: (1) mode/batch selection, (2) lock/config
selection and run-record provenance, (3) fail-fast behavior on invalid inputs,
(4) output isolation from frozen artifacts, (5) fixture metric math against
independently derived expectations, (6) frozen-evidence agreement for the
gold-band comparison, and (7) the pilot / verify / reconstruct distinction.
Agreement of a full re-execution with the frozen metric files lives in
``test_evaluation_frozen_agreement.py`` (integration, needs external BEAVER
data). Frozen batches and run directories are only ever read here.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import unittest.mock
from pathlib import Path

import pytest

from eaa.ambiguity_resolution.annotations.ai_annotation import build_record
from eaa.ambiguity_resolution.annotations.qc import _freeze_digest
from eaa.ambiguity_resolution.evaluation.metrics import PredictedSpan
from eaa.core.contracts.schema import (
    ColumnSchema,
    DatabaseSchema,
    ForeignKeySpec,
    TableSchema,
)
from eaa.experiments import surface_b_detector_evaluation as ev
from eaa.experiments.errors import ExperimentError

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
FROZEN_PILOT = _REPO_ROOT / "data" / "annotations" / "surface_b" / "batch-1"
FROZEN_PILOT_LOCK = _REPO_ROOT / "data" / "annotations" / "surface_b" / "surface_b.v1.lock"
FROZEN_HUMAN = _REPO_ROOT / "data" / "annotations" / "surface_b" / "human-gold"
FROZEN_HUMAN_LOCK = FROZEN_HUMAN / "human-gold.v1.lock"
FROZEN_HUMAN_RUN = _REPO_ROOT / "experiments" / "runs" / "surface_b_human_gold_eval"
FROZEN_PILOT_RUN = _REPO_ROOT / "experiments" / "runs" / "surface_b_detector_eval"
CONFIG_PATH = str(_REPO_ROOT / "configs" / "experiments" / "phase1_beaver_eval.yaml")
CANONICAL_PILOT = "e215880a439656dfce29d0d9e4f466193fb78f60bf3b894aef9734bc0d469db7"
CANONICAL_HUMAN = "1df1ee495b67f2430da995a1ab8ea1c5a693c2b1c32e2737ad9a6e55fee210a4"


def _dw_schema() -> DatabaseSchema:
    """Enterprise-shaped warehouse schema (no enrichment), for stubbing."""
    return DatabaseSchema(
        database_id="dw",
        dialect="mysql",
        tables=[
            TableSchema(
                name="customers",
                columns=[
                    ColumnSchema(name="customer_id", data_type="int", primary_key=True),
                    ColumnSchema(name="name", data_type="varchar"),
                    ColumnSchema(name="region", data_type="varchar"),
                    ColumnSchema(name="status", data_type="varchar"),
                    ColumnSchema(name="tier", data_type="varchar"),
                    ColumnSchema(name="last_order_date", data_type="date"),
                ],
            ),
            TableSchema(
                name="orders",
                columns=[
                    ColumnSchema(name="order_id", data_type="int", primary_key=True),
                    ColumnSchema(
                        name="customer_id",
                        data_type="int",
                        foreign_key=ForeignKeySpec(
                            column="customer_id",
                            references_table="customers",
                            references_column="customer_id",
                        ),
                    ),
                    ColumnSchema(name="order_date", data_type="date"),
                    ColumnSchema(name="revenue", data_type="decimal"),
                    ColumnSchema(name="status", data_type="varchar"),
                ],
            ),
        ],
    )


def _run_with_stub_schema(**kwargs: object) -> ev.RunSummary:
    """Call ``ev.run`` with the schema provider stubbed to the fixture."""
    with unittest.mock.patch.object(ev, "_load_schema", lambda config_path: _dw_schema()):
        return ev.run(config_path=CONFIG_PATH, **kwargs)  # type: ignore[arg-type]


def _load_run_record(out_dir: Path) -> dict:
    return json.loads((out_dir / "run.json").read_text(encoding="utf-8"))


@pytest.fixture
def pilot_tree(tmp_path: Path) -> Path:
    """Copy of the frozen AI-pilot batch with its lock in the parent layout."""
    root = tmp_path / "surface_b" / "batch-1"
    shutil.copytree(FROZEN_PILOT, root)
    shutil.copy2(FROZEN_PILOT_LOCK, tmp_path / "surface_b" / "surface_b.v1.lock")
    return root


@pytest.fixture
def human_tree(tmp_path: Path) -> Path:
    """Copy of the frozen human-gold batch (lock inside the batch dir)."""
    root = tmp_path / "human-gold"
    shutil.copytree(FROZEN_HUMAN, root)
    return root


# -- category 1: mode / batch selection -------------------------------------


def test_resolve_mode_selects_lock_and_source() -> None:
    """Each mode fixes its lock file, gold source, and validity policy."""
    pilot = ev.resolve_mode("ai-gold-pilot")
    human = ev.resolve_mode("human-gold")
    assert pilot.evaluation_mode == ev.AI_GOLD_PILOT
    assert pilot.gold_source == "ai_generated"
    assert pilot.lock_filename == "surface_b.v1.lock"
    assert pilot.expect_human_gold is False
    assert pilot.design.allow_unanswerable is False
    assert pilot.design.required_families == ("S", "R", "C", "T", "K", "I")
    assert pilot.metrics_labels == {}
    assert human.evaluation_mode == ev.HUMAN_GOLD_VALIDATION
    assert human.gold_source == "human_gold"
    assert human.lock_filename == "human-gold.v1.lock"
    assert human.expect_human_gold is True
    assert human.design.allow_unanswerable is True
    assert human.design.max_spans_per_family is None
    assert human.design.required_families == ()
    assert human.metrics_labels == {"baseline": "signal-annotator-v1"}


def test_resolve_mode_unknown_fails_clearly() -> None:
    """An unsupported mode name is rejected and the supported set named."""
    with pytest.raises(ExperimentError, match="unknown evaluation mode"):
        ev.resolve_mode("human-gold-v2")


def test_load_gold_pilot_on_frozen_batch() -> None:
    """Pilot mode validates batch-1 against the batch-1 design (60, no deltas)."""
    gold = ev.load_gold(ev.resolve_mode("ai-gold-pilot"), FROZEN_PILOT)
    assert len(gold.records) == 60
    assert gold.frozen_sha256 == CANONICAL_PILOT
    assert gold.lock.get("human_gold") is False
    assert gold.design_deltas == ()


def test_load_gold_human_gold_uses_own_design_not_batch1() -> None:
    """The 45-question set loads under its lock design; batch-1 deltas are data."""
    gold = ev.load_gold(ev.resolve_mode("human-gold"), FROZEN_HUMAN)
    assert len(gold.records) == 45
    assert gold.frozen_sha256 == CANONICAL_HUMAN
    assert gold.lock.get("annotator_id") == "samar"
    # The batch-1 construction complaints are recorded, never fatal.
    assert any("batch size 45 != target 60" in d for d in gold.design_deltas)
    assert any("unanswerable" in d for d in gold.design_deltas)


def test_pilot_mode_refuses_human_declared_lock(pilot_tree: Path) -> None:
    """A human-gold lock planted where the pilot looks is a provenance mismatch."""
    planted = json.loads(FROZEN_HUMAN_LOCK.read_text(encoding="utf-8"))
    (pilot_tree / "surface_b.v1.lock").write_text(json.dumps(planted), encoding="utf-8")
    with pytest.raises(ExperimentError, match="provenance mismatch"):
        ev.load_gold(ev.resolve_mode("ai-gold-pilot"), pilot_tree)


def test_human_mode_refuses_ai_declared_lock(human_tree: Path) -> None:
    """An AI-pilot lock swapped into the human-gold slot is refused."""
    planted = json.loads(FROZEN_PILOT_LOCK.read_text(encoding="utf-8"))
    (human_tree / "human-gold.v1.lock").write_text(json.dumps(planted), encoding="utf-8")
    with pytest.raises(ExperimentError, match="provenance mismatch"):
        ev.load_gold(ev.resolve_mode("human-gold"), human_tree)


# -- category 2: lock/config selection and run-record provenance ------------


def test_pilot_run_record_provenance_and_pilot_only_statement(
    pilot_tree: Path, tmp_path: Path
) -> None:
    """A pilot run is stamped AI-gold pilot, never as independent gold."""
    out = tmp_path / "out"
    _run_with_stub_schema(
        mode="ai-gold-pilot", batch_root=pilot_tree, out_root=out, legs=("baseline",)
    )
    record = _load_run_record(out)
    assert record["run_tag"] == "surface-b-detector-eval"
    assert record["evaluation_mode"] == "AI_GOLD_PILOT"
    assert record["gold"]["source"] == "ai_generated"
    assert record["gold"]["num_questions"] == 60
    assert record["gold"]["frozen_sha256"] == CANONICAL_PILOT
    assert record["gold"]["lock_digest_verified"] is True
    assert record["gold"]["lock_file"].endswith("surface_b.v1.lock")
    assert "annotator" not in record["gold"]
    assert "strata" not in record["gold"]
    assert "reconstruction" not in record
    assert "NOT a benchmark-accuracy measurement" in record["statement"]
    assert "NOT independent human-gold validation" in record["statement"]
    assert record["driver"]["mode"] == "ai-gold-pilot"
    assert record["config"] == str(Path(CONFIG_PATH).resolve())
    # Pilot layout: only the legs that ran were recorded, under leg names.
    assert set(record["legs_detail"]) == {"baseline"}
    assert record["legs_detail"]["baseline"]["detector"] == "baseline"
    metrics_file = json.loads(
        (out / "metrics" / "baseline.json").read_text(encoding="utf-8")
    )
    assert metrics_file["detector"] == "baseline"


def test_human_gold_run_record_provenance_and_reconstruction_label(
    human_tree: Path, tmp_path: Path
) -> None:
    """A human-gold run carries human provenance and the reconstruction stamp."""
    out = tmp_path / "out"
    _run_with_stub_schema(
        mode="human-gold",
        batch_root=human_tree,
        out_root=out,
        legs=("baseline",),
        compare_ai_gold=False,
    )
    record = _load_run_record(out)
    assert record["run_tag"] == "surface-b-human-gold-eval"
    assert record["evaluation_mode"] == "HUMAN_GOLD_VALIDATION"
    assert record["gold"]["source"] == "human_gold"
    assert record["gold"]["annotator"] == "samar"
    assert record["gold"]["num_questions"] == 45
    assert record["gold"]["strata"] == {
        "persistent_ambiguity": 25,
        "unambiguous": 18,
        "unanswerable": 2,
    }
    assert record["gold"]["frozen_sha256"] == CANONICAL_HUMAN
    assert record["gold"]["lock_digest_verified"] is True
    assert record["gold"]["lock_file"].endswith("human-gold.v1.lock")
    assert any("batch size 45 != target 60" in d for d in record["gold"]["design_deltas_vs_batch1"])
    assert record["reconstruction"]["label"] == "reconstruction"
    assert "never committed" in record["reconstruction"]["note"]
    assert "not a replay of that run" in record["reconstruction"]["note"]
    assert record["driver"]["mode"] == "human-gold"
    assert record["human_gold_vs_ai_gold"]["skipped"] is True
    # Human-gold layout: baseline ran under the detector's own name, and the
    # two N/A arms are explicit.
    assert set(record["legs_detail"]) == {"baseline", "metadata", "reasoning"}
    assert record["legs_detail"]["baseline"]["detector"] == "signal-annotator-v1"
    assert record["legs_detail"]["metadata"]["num_questions"] == 0
    assert record["legs_detail"]["reasoning"]["num_questions"] == 0
    metrics_file = json.loads(
        (out / "metrics" / "baseline.json").read_text(encoding="utf-8")
    )
    assert metrics_file["detector"] == "signal-annotator-v1"


def test_main_selects_mode_and_config(human_tree: Path, tmp_path: Path, capsys) -> None:
    """The CLI fixes mode + config and stamps the resolved provenance."""
    out = tmp_path / "out"
    with unittest.mock.patch.object(ev, "_load_schema", lambda config_path: _dw_schema()):
        code = ev.main(
            [
                "--mode", "human-gold",
                "--batch-root", str(human_tree),
                "--out-dir", str(out),
                "--config", CONFIG_PATH,
                "--legs", "baseline",
                "--limit", "3",
                "--no-ai-gold-compare",
            ]
        )
    assert code == 0
    assert "mode: human-gold" in capsys.readouterr().out
    record = _load_run_record(out)
    assert record["evaluation_mode"] == "HUMAN_GOLD_VALIDATION"
    assert record["gold"]["source"] == "human_gold"
    assert record["gold"]["num_questions"] == 45  # full gold size, not the limit


# -- category 3: fail-fast behavior on invalid inputs -----------------------


def test_missing_batch_directory_fails(tmp_path: Path) -> None:
    """A batch root without files or lock fails with a lock error, not a crash."""
    with pytest.raises(ExperimentError, match="lock file"):
        ev.load_gold(ev.resolve_mode("human-gold"), tmp_path / "does-not-exist")


def test_missing_lock_fails(human_tree: Path) -> None:
    """A batch whose freeze record is missing is not evaluable."""
    (human_tree / "human-gold.v1.lock").unlink()
    with pytest.raises(ExperimentError, match="lock file"):
        ev.load_gold(ev.resolve_mode("human-gold"), human_tree)


def test_tampered_batch_fails_freeze_digest(human_tree: Path) -> None:
    """One changed byte breaks the recorded freeze digest before any loading."""
    target = sorted((human_tree / "annotations").glob("*.json"))[0]
    target.write_text(target.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ExperimentError, match="freeze digest mismatch"):
        ev.load_gold(ev.resolve_mode("human-gold"), human_tree)


def test_unparseable_annotation_fails_via_lock_design(human_tree: Path) -> None:
    """A corrupt file is excluded by collection, so the lock-count guard fires.

    Even with a re-hashed lock (digest bypassed), the batch no longer matches
    the lock-declared size/strata and the run fails instead of silently
    evaluating 44 of 45 questions.
    """
    target = sorted((human_tree / "annotations").glob("*.json"))[0]
    target.write_text("{broken json", encoding="utf-8")
    lock_path = human_tree / "human-gold.v1.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["sha256"] = _freeze_digest(
        [Path(rel) for rel in sorted(lock["files"])], base=human_tree
    )
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(ExperimentError, match="batch size 44 != target 45"):
        ev.load_gold(ev.resolve_mode("human-gold"), human_tree)


def test_schema_invalid_annotation_fails_loading(human_tree: Path) -> None:
    """A parseable but schema-invalid record fails the loader itself."""
    target = sorted((human_tree / "annotations").glob("*.json"))[0]
    payload = json.loads(target.read_text(encoding="utf-8"))
    payload["spans"] = "not-a-list"
    target.write_text(json.dumps(payload), encoding="utf-8")
    lock_path = human_tree / "human-gold.v1.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["sha256"] = _freeze_digest(
        [Path(rel) for rel in sorted(lock["files"])], base=human_tree
    )
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(ExperimentError, match="not loadable"):
        ev.load_gold(ev.resolve_mode("human-gold"), human_tree)


def test_doctored_lock_strata_fails(human_tree: Path) -> None:
    """Lock-declared strata that contradict the labels are a fatal inconsistency."""
    lock_path = human_tree / "human-gold.v1.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["strata"]["unambiguous"] = 17
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(ExperimentError, match="lock design"):
        ev.load_gold(ev.resolve_mode("human-gold"), human_tree)


def test_doctored_lock_size_fails(pilot_tree: Path) -> None:
    """A lock size that contradicts the loaded records is a fatal inconsistency."""
    lock_path = pilot_tree.parent / "surface_b.v1.lock"
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lock["num_questions"] = 44
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    with pytest.raises(ExperimentError, match="declares 44 questions"):
        ev.load_gold(ev.resolve_mode("ai-gold-pilot"), pilot_tree)


def test_main_fails_cleanly_on_missing_config(
    human_tree: Path, tmp_path: Path, capsys
) -> None:
    """An absent experiment config exits 1 with a message, not a traceback."""
    code = ev.main(
        [
            "--mode", "human-gold",
            "--batch-root", str(human_tree),
            "--out-dir", str(tmp_path / "out"),
            "--config", str(tmp_path / "absent.yaml"),
        ]
    )
    assert code == 1
    assert "config file not found" in capsys.readouterr().out


# -- category 4: output isolation from frozen artifacts ---------------------


def test_prepare_out_dir_refuses_frozen_run_dirs_and_data_tree(tmp_path: Path) -> None:
    """The frozen run directories and the annotation tree are refused as outputs."""
    for forbidden in (
        FROZEN_HUMAN_RUN,
        FROZEN_HUMAN_RUN / "sub",
        FROZEN_PILOT_RUN,
        _REPO_ROOT / "data" / "annotations" / "new-run",
    ):
        with pytest.raises(ExperimentError, match="frozen"):
            ev.prepare_out_dir(forbidden)
    assert not (FROZEN_HUMAN_RUN / "sub").exists()


def test_prepare_out_dir_refuses_non_empty_dir(tmp_path: Path) -> None:
    """An existing populated directory is never reused (no overwrite)."""
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "run.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ExperimentError, match="not empty"):
        ev.prepare_out_dir(existing)
    assert json.loads((existing / "run.json").read_text(encoding="utf-8")) == {}


def test_prepare_out_dir_creates_fresh_dir(tmp_path: Path) -> None:
    """A fresh output directory is created with its metrics subdirectory."""
    out = ev.prepare_out_dir(tmp_path / "fresh")
    assert (out / "metrics").is_dir()


def test_run_refuses_frozen_historical_out_dir(human_tree: Path) -> None:
    """A run pointed at the historical run dir fails before touching it."""
    before = hashlib.sha256(
        (FROZEN_HUMAN_RUN / "run.json").read_bytes()
    ).hexdigest()
    listing_before = sorted(p.name for p in FROZEN_HUMAN_RUN.iterdir())
    with pytest.raises(ExperimentError, match="frozen"):
        ev.run(
            mode="human-gold",
            batch_root=human_tree,
            out_root=FROZEN_HUMAN_RUN,
            config_path=CONFIG_PATH,
            legs=("baseline",),
        )
    assert hashlib.sha256((FROZEN_HUMAN_RUN / "run.json").read_bytes()).hexdigest() == before
    assert sorted(p.name for p in FROZEN_HUMAN_RUN.iterdir()) == listing_before


# -- category 5: fixture metric math against hand-derived values ------------


def test_fixture_metric_math_matches_hand_derived_values() -> None:
    """Existence and span metrics equal values derived by hand from the fixture.

    Existence hand calculation: tp=2 (first two), fp=1, fn=0, tn=1, so
    accuracy 3/4, precision 2/3, recall 1, F1 0.8, negative-class F1 2/3,
    macro-F1 (0.8 + 2/3)/2. Span hand calculation at every IoU threshold:
    one exact match, two non-matching predicted spans, one missed span.
    """
    persistent = build_record(
        question_id="m_persistent",
        question_text="What is the average revenue of the top customers?",
        database_id="dw",
        spans=[
            {
                "type": "S1",
                "phrase": "average revenue",
                "resolution_channel": "clarification",
            }
        ],
        notes="metric fixture",
    )
    second = build_record(
        question_id="m_second",
        question_text="Show me the best selling product lines overall.",
        database_id="dw",
        spans=[
            {
                "type": "S1",
                "phrase": "best selling",
                "resolution_channel": "clarification",
            }
        ],
        notes="metric fixture",
    )
    clean_a = build_record(
        question_id="m_clean_a",
        question_text="List all customers.",
        database_id="dw",
        notes="metric fixture",
    )
    clean_b = build_record(
        question_id="m_clean_b",
        question_text="Count the orders.",
        database_id="dw",
        notes="metric fixture",
    )
    records = [persistent, second, clean_a, clean_b]

    gold_exact = ev.gold_spans_of(persistent)
    assert len(gold_exact) == 1
    span = gold_exact[0]

    results = [
        # TP existence + exact span localization.
        ev.PredictionResult(
            question_id="m_persistent",
            database_id="dw",
            predicted_band="persistent",
            predicted_spans=(PredictedSpan(span.start, span.end, "S1"),),
        ),
        # TP existence + non-overlapping span (one fp, one fn).
        ev.PredictionResult(
            question_id="m_second",
            database_id="dw",
            predicted_band="persistent",
            predicted_spans=(PredictedSpan(0, 3, "S1"),),
        ),
        # FP existence: predicted ambiguous where gold is unambiguous.
        ev.PredictionResult(
            question_id="m_clean_a",
            database_id="dw",
            predicted_band="persistent",
            predicted_spans=(PredictedSpan(0, 4, "S1"),),
        ),
        # TN: correct unambiguous prediction, no spans.
        ev.PredictionResult(
            question_id="m_clean_b",
            database_id="dw",
            predicted_band="unambiguous",
        ),
    ]

    entry = ev.evaluate_leg("baseline", records, results)
    metrics = entry["metrics"]
    assert metrics["num_questions"] == 4

    existence = metrics["existence"]
    assert existence["counts"] == {"tp": 2, "fp": 1, "fn": 0, "tn": 1}
    assert existence["accuracy"] == pytest.approx(3 / 4, abs=1e-4)
    assert existence["ambiguous"]["precision"] == pytest.approx(2 / 3, abs=1e-4)
    assert existence["ambiguous"]["recall"] == pytest.approx(1.0, abs=1e-4)
    assert existence["ambiguous"]["f1"] == pytest.approx(0.8, abs=1e-4)
    assert existence["macro_f1"] == pytest.approx((0.8 + 2 / 3) / 2, abs=1e-4)

    for key in ("iou_0.5", "iou_0.7", "iou_1"):
        counts = metrics["span"][key]
        assert (counts["tp"], counts["fp"], counts["fn"]) == (1, 2, 1), key
        assert counts["precision"] == pytest.approx(1 / 3, abs=1e-4), key
        assert counts["recall"] == pytest.approx(1 / 2, abs=1e-4), key
        assert counts["f1"] == pytest.approx(0.4, abs=1e-4), key


# -- category 6: frozen-evidence agreement for the gold-band comparison -----


def test_human_gold_agreement_json_matches_frozen(
    human_tree: Path, tmp_path: Path
) -> None:
    """The regenerated AI-gold agreement equals the frozen evidence values."""
    out = tmp_path / "out"
    summary = _run_with_stub_schema(
        mode="human-gold",
        batch_root=human_tree,
        out_root=out,
        legs=("baseline",),
        ai_gold_root=FROZEN_PILOT,
    )
    block = summary.run_record["human_gold_vs_ai_gold"]
    assert block == {
        "common_questions": 45,
        "existence_agreement": 24,
        "existence_agreement_rate": 0.5333,
        "existence_disagreement": 21,
        "span_type_disagreements": 36,
    }
    fresh = json.loads((out / "human_gold_vs_ai_gold.json").read_text(encoding="utf-8"))
    frozen = json.loads(
        (FROZEN_HUMAN_RUN / "human_gold_vs_ai_gold.json").read_text(encoding="utf-8")
    )
    assert fresh["common_questions"] == frozen["common_questions"]
    assert fresh["existence_agreement_rate"] == frozen["existence_agreement_rate"]
    assert sorted(
        fresh["existence_disagreements"], key=lambda d: d["question_id"]
    ) == sorted(frozen["existence_disagreements"], key=lambda d: d["question_id"])
    assert sorted(
        fresh["span_type_disagreements"], key=lambda d: d["question_id"]
    ) == sorted(frozen["span_type_disagreements"], key=lambda d: d["question_id"])


# -- category 7: pilot / verify / reconstruct distinction -------------------


def test_verify_metrics_against_is_read_only_and_precise(tmp_path: Path) -> None:
    """Verification reads the frozen metrics and reports exact leaf diffs."""
    frozen = tmp_path / "frozen"
    (frozen / "metrics").mkdir(parents=True)
    (frozen / "metrics" / "baseline.json").write_text(
        json.dumps({"existence": {"accuracy": 0.5}}), encoding="utf-8"
    )
    (frozen / "metrics" / "combined.json").write_text(
        json.dumps(
            {
                "detector": "baseline",
                "metrics": {"existence": {"accuracy": 0.5}},
                "failed": [],
                "note": None,
            }
        ),
        encoding="utf-8",
    )
    listing_before = sorted(p.name for p in frozen.rglob("*"))

    identical = ev.verify_metrics_against(
        frozen,
        {
            "baseline": {"existence": {"accuracy": 0.5}},
            "combined": {"existence": {"accuracy": 0.5}},
        },
    )
    assert identical["identical"] is True
    assert identical["diffs"] == []

    differing = ev.verify_metrics_against(
        frozen,
        {
            "baseline": {"existence": {"accuracy": 0.42}},
            "combined": {"existence": {"accuracy": 0.5}},
        },
    )
    assert differing["identical"] is False
    assert differing["diffs"] == [
        {
            "path": "baseline.existence.accuracy",
            "issue": "value",
            "expected": 0.5,
            "actual": 0.42,
        }
    ]

    missing = ev.verify_metrics_against(
        frozen,
        {
            "baseline": {"existence": {"accuracy": 0.5}},
            "combined": {"existence": {"accuracy": 0.5}},
            "reasoning": {"existence": {"accuracy": 1.0}},
        },
    )
    assert missing["identical"] is False
    assert missing["diffs"][0]["issue"] == "missing frozen metric file"

    # Verification never writes into the compared directory.
    assert sorted(p.name for p in frozen.rglob("*")) == listing_before


def test_error_analysis_generator_matches_frozen_shape(human_tree: Path, tmp_path: Path) -> None:
    """A human-gold run writes an error analysis structurally equal to history."""
    out = tmp_path / "out"
    _run_with_stub_schema(
        mode="human-gold",
        batch_root=human_tree,
        out_root=out,
        legs=("baseline",),
        compare_ai_gold=False,
    )
    fresh = json.loads((out / "error_analysis.json").read_text(encoding="utf-8"))
    frozen = json.loads(
        (FROZEN_HUMAN_RUN / "error_analysis.json").read_text(encoding="utf-8")
    )
    assert set(fresh) == set(frozen)
    assert set(fresh["categories"]) == set(frozen["categories"])
    assert set(fresh["summary"]) == set(frozen["summary"])
    assert fresh["total_questions"] == frozen["total_questions"] == 45
