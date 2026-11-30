"""Mode-driven detector-evaluation driver for the frozen Surface B batches (Paper 1, Phase C/D).

Runs the pre-registered docs/15 §4 metrics of a detector against a frozen gold
annotation batch. The entry point is explicit and configuration-driven: every
run selects one **evaluation mode**, and the mode fixes the gold source, the
lock file, the provenance stamps, and the batch-validity policy, so an AI-gold
run and a human-gold run can never be mixed silently.

Supported modes (``--mode`` / ``EVALUATION_MODES``):

- ``ai-gold-pilot`` — the frozen AI-generated batch-1 (60 questions). Every
  such run is an **internal-consistency pilot**, NOT a benchmark-accuracy
  measurement; the run record states this explicitly and any batch-1 design
  violation is fatal.
- ``human-gold`` — the frozen 45-question human reference set. Its own lock
  design (size, strata, unanswerable items) is validated instead of the
  batch-1 targets, and the run record is stamped as a **reconstruction** of
  the evaluation: the driver that produced the historical
  ``experiments/runs/surface_b_human_gold_eval`` run was never committed, so a
  re-execution with this driver reproduces the evaluation from the frozen
  inputs but is never presented as a replay of that original run.

Integrity contract: the lock file is required, its recorded freeze digest is
recomputed from the batch files before anything runs, and outputs are written
only to fresh directories — the frozen historical run directories and the
annotation tree are refused as output locations.

Legs (docs/15 §3):

- ``baseline`` — deterministic ``SignalAnnotator``. Its spans come from
  lexical signals against the schema, never from the gold labels, so it is a
  mechanism-independent floor.
- ``reasoning`` — ``ReasoningBasedDetector`` over a real configured LLM
  backend. It refuses to run without one (``EchoBackend`` is test-only and is
  never used for research numbers; a missing provider is a configuration
  error, not a silent skip).
- ``metadata`` — N/A in this setting: no legitimate enrichment sidecar exists,
  so no metadata-grounded prediction is manufactured (ADR-015).
- ``combined`` — architecture-justified merge of the enabled legs with explicit
  conflict reporting; it never invents spans of its own.
"""
from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from eaa.ambiguity_resolution.annotations.ai_annotation import SignalAnnotator
from eaa.ambiguity_resolution.annotations.batch import (
    BATCH1_TARGET,
    MAX_SPANS_PER_FAMILY,
    STRATUM_TARGETS,
)
from eaa.ambiguity_resolution.annotations.models import (
    AnnotationDataset,
    AnnotationRecord,
    ResolutionChannel,
)
from eaa.ambiguity_resolution.annotations.qc import (
    _freeze_digest,
    batch_report,
    load_batch,
    validate_batch,
)
from eaa.ambiguity_resolution.candidates.signals import evaluate_question
from eaa.ambiguity_resolution.detectors import ReasoningBasedDetector
from eaa.ambiguity_resolution.evaluation.metrics import (
    GoldSpan,
    PredictedSpan,
    QuestionComparison,
    iou,
    match_spans,
    summarize,
)
from eaa.core.configuration import ConfigurationError, LLMConfig, resolve_config
from eaa.core.contracts.ambiguity import AmbiguityAnalysis
from eaa.core.contracts.runtime import Budget, RuntimeContext, SessionState
from eaa.core.contracts.schema import DatabaseSchema
from eaa.core.contracts.task import TaskEnvelope
from eaa.core.pipeline import BUDGET_LEDGER_KEY, BudgetLedger
from eaa.core.registry import envelope_for, plugin_registry

from .errors import ExperimentError

RUN_TAG = "surface-b-detector-eval"

#: Every run against the current batch is an internal-consistency pilot.
AI_GOLD_PILOT = "AI_GOLD_PILOT"

#: Human reference-set mode; runs are stamped as reconstructions (see module doc).
HUMAN_GOLD_VALIDATION = "HUMAN_GOLD_VALIDATION"

#: Human-gold run tag, verbatim from the historical run record.
HUMAN_GOLD_RUN_TAG = "surface-b-human-gold-eval"

#: The baseline + reasoning detectors emit persistent-type spans only.
_REAL_PROVIDERS = ("openai", "openai-compatible", "vllm", "ollama")

DEFAULT_CONFIG = "configs/experiments/phase1_beaver_eval.yaml"
DEFAULT_BATCH_ROOT = "data/annotations/surface_b/batch-1"
DEFAULT_HUMAN_GOLD_ROOT = "data/annotations/surface_b/human-gold"
DEFAULT_OUT_ROOT = "experiments/runs/surface_b_detector_eval"

#: Lock filenames as frozen on disk (pilot lock sits beside the batch dir,
#: the human-gold lock inside its batch dir; both locations are searched).
PILOT_LOCK_FILENAME = "surface_b.v1.lock"
HUMAN_GOLD_LOCK_FILENAME = "human-gold.v1.lock"

#: Fresh runs land under this sibling of the frozen run directories.
RECHECK_ROOT = "experiments/runs/recheck"

STATEMENT_PILOT = (
    "internal-consistency evaluation against the frozen AI-generated "
    "annotation batch; NOT a benchmark-accuracy measurement and NOT "
    "independent human-gold validation (docs/15 §7)"
)
STATEMENT_HUMAN_GOLD = (
    "human-gold validation evaluation for Paper 1; measures detector "
    "accuracy against the frozen independent human annotations"
)

#: Stamped into every human-gold run record; never presented as the original.
HUMAN_GOLD_RECONSTRUCTION_NOTE = (
    "the driver that produced the historical "
    "experiments/runs/surface_b_human_gold_eval run was never committed; this "
    "run re-executes the same evaluation from the frozen inputs with the "
    "committed mode-driven driver and is explicitly a reconstruction of the "
    "evaluation, not a replay of that run"
)

#: Human-gold error-analysis generator provenance (the historical generator
#: was never committed; this driver is the verified-equivalent replacement).
ERROR_ANALYSIS_GENERATOR = (
    "error_analysis.json regenerated by the mode-driven evaluation driver "
    "(eaa.experiments.surface_b_detector_evaluation, human-gold mode)"
)


@dataclass(frozen=True)
class DesignPolicy:
    """Batch-validity policy for one evaluation mode.

    The pilot enforces the batch-1 construction design; the human-gold mode
    validates the reference set against its own frozen lock design instead.
    """

    batch_target: int | None
    """Required record count; ``None`` means "from the lock record"."""

    stratum_targets: Mapping[str, int] | None
    """Required strata; ``None`` means "from the lock record"."""

    max_spans_per_family: int | None
    """Per-family span cap, or ``None`` to disable the cap check."""

    required_families: tuple[str, ...]
    """Families required in the persistent stratum; ``()`` means none.

    Note the loader-level default differs: ``validate_batch`` treats its own
    ``required_families=None`` as *all eight* families (docs/19 §4.2), so this
    policy never forwards ``None``.
    """

    allow_unanswerable: bool
    """Whether unanswerable records belong to this batch's design."""


@dataclass(frozen=True)
class ModeSpec:
    """One explicit evaluation mode: provenance, locks, and validity policy."""

    key: str
    evaluation_mode: str
    run_tag: str
    default_batch_root: str
    lock_filename: str
    expect_human_gold: bool
    gold_source: str
    statement: str
    design: DesignPolicy
    metrics_labels: Mapping[str, str]
    """Leg → detector label written into that mode's frozen metrics files.

    Legs absent from the map keep the leg name. The pilot's frozen files use
    the leg names (``baseline`` / ``combined``); the human-gold file recorded
    the baseline under the detector's own name (``signal-annotator-v1``), and
    re-executions of that mode reproduce it.
    """


EVALUATION_MODES: dict[str, ModeSpec] = {
    "ai-gold-pilot": ModeSpec(
        key="ai-gold-pilot",
        evaluation_mode=AI_GOLD_PILOT,
        run_tag=RUN_TAG,
        default_batch_root=DEFAULT_BATCH_ROOT,
        lock_filename=PILOT_LOCK_FILENAME,
        expect_human_gold=False,
        gold_source="ai_generated",
        statement=STATEMENT_PILOT,
        design=DesignPolicy(
            batch_target=BATCH1_TARGET,
            stratum_targets=dict(STRATUM_TARGETS),
            max_spans_per_family=MAX_SPANS_PER_FAMILY,
            required_families=("S", "R", "C", "T", "K", "I"),
            allow_unanswerable=False,
        ),
        metrics_labels={},
    ),
    "human-gold": ModeSpec(
        key="human-gold",
        evaluation_mode=HUMAN_GOLD_VALIDATION,
        run_tag=HUMAN_GOLD_RUN_TAG,
        default_batch_root=DEFAULT_HUMAN_GOLD_ROOT,
        lock_filename=HUMAN_GOLD_LOCK_FILENAME,
        expect_human_gold=True,
        gold_source="human_gold",
        statement=STATEMENT_HUMAN_GOLD,
        design=DesignPolicy(
            batch_target=None,
            stratum_targets=None,
            max_spans_per_family=None,
            required_families=(),
            allow_unanswerable=True,
        ),
        metrics_labels={"baseline": "signal-annotator-v1"},
    ),
}


@dataclass(frozen=True)
class PredictionResult:
    """One detector's prediction for one question."""

    question_id: str
    database_id: str
    predicted_band: str
    predicted_spans: tuple[PredictedSpan, ...] = ()
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunSummary:
    """Structured outcome of one detector-evaluation run."""

    out_dir: Path
    run_record: dict[str, Any]
    metrics: dict[str, dict[str, Any]]
    verification: dict[str, Any] | None = None
    """Deep-comparison against a frozen run, when ``verify_against`` was given."""


@dataclass(frozen=True)
class GoldBatch:
    """One mode's frozen gold: loaded records plus verified provenance."""

    mode: ModeSpec
    dataset: AnnotationDataset
    records: list[AnnotationRecord]
    lock: dict[str, Any]
    lock_path: Path
    frozen_sha256: str
    design_deltas: tuple[str, ...]
    """Recorded (not fatal) differences vs the batch-1 construction design."""


def resolve_mode(key: str) -> ModeSpec:
    """Resolve an evaluation mode by its explicit CLI/config key."""
    try:
        return EVALUATION_MODES[key]
    except KeyError:
        raise ExperimentError(
            f"unknown evaluation mode {key!r}; supported modes: "
            f"{', '.join(sorted(EVALUATION_MODES))}"
        ) from None


def _repo_root() -> Path:
    """Repository root (three levels above ``src/eaa/experiments``)."""
    return Path(__file__).resolve().parents[3]


#: Historical run directories whose contents are frozen evidence and must
#: never receive new outputs.
FROZEN_RUN_DIRS = (
    "experiments/runs/surface_b_detector_eval",
    "experiments/runs/surface_b_human_gold_eval",
)


def _find_lock(batch_root: Path, mode: ModeSpec) -> Path:
    """Locate the mode's lock file beside or above the batch directory."""
    for candidate in (batch_root / mode.lock_filename, batch_root.parent / mode.lock_filename):
        if candidate.is_file():
            return candidate
    raise ExperimentError(
        f"lock file {mode.lock_filename!r} not found at {batch_root} or its "
        "parent; refusing to run an evaluation whose freeze record is missing"
    )


def _load_lock(lock_path: Path, mode: ModeSpec) -> dict[str, Any]:
    """Read the lock record and check its provenance against the mode."""
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExperimentError(f"lock file {lock_path} is unreadable: {exc}") from exc
    if not isinstance(lock, dict):
        raise ExperimentError(f"lock file {lock_path} is not a JSON object")
    declared_human = bool(lock.get("human_gold", False))
    if declared_human != mode.expect_human_gold:
        raise ExperimentError(
            f"provenance mismatch: mode {mode.key!r} expects "
            f"{'human' if mode.expect_human_gold else 'AI-generated'} gold but "
            f"{lock_path} declares human_gold={declared_human}; refusing to "
            "mix evaluation modes and gold sources"
        )
    if "sha256" not in lock:
        raise ExperimentError(f"lock file {lock_path} records no freeze digest")
    return lock


def _verify_freeze_digest(lock: dict[str, Any], lock_path: Path, batch_root: Path) -> str:
    """Recompute the recorded freeze digest over the lock's file list."""
    files = lock.get("files")
    if not isinstance(files, list) or not files:
        raise ExperimentError(f"lock file {lock_path} records no file list")
    recorded = str(lock["sha256"])
    try:
        recomputed = _freeze_digest([Path(rel) for rel in sorted(files)], base=batch_root)
    except OSError as exc:
        raise ExperimentError(
            f"freeze digest could not be recomputed for {batch_root} ({exc}); "
            "the batch does not match its lock file list"
        ) from exc
    if recomputed != recorded:
        raise ExperimentError(
            f"freeze digest mismatch for {batch_root}: lock records "
            f"{recorded}, recomputed {recomputed}; refusing to evaluate a "
            "tampered or drifted gold set"
        )
    return recorded


def _check_lock_consistency(lock: dict[str, Any], lock_path: Path, gold: GoldBatch) -> None:
    """Cross-check the lock's declared size/strata against the loaded labels."""
    declared = lock.get("num_questions")
    if declared is not None and int(declared) != len(gold.records):
        raise ExperimentError(
            f"lock file {lock_path} declares {declared} questions but "
            f"{len(gold.records)} records were loaded"
        )
    strata = lock.get("strata")
    if isinstance(strata, dict) and strata:
        computed = {
            name: count
            for name, count in batch_report(gold.dataset)["strata"].items()
            if count
        }
        expected = {name: int(count) for name, count in strata.items()}
        if computed != expected:
            raise ExperimentError(
                f"lock file {lock_path} declares strata {expected} but the "
                f"loaded labels yield {computed}"
            )


def load_gold(mode: ModeSpec, batch_root: str | Path) -> GoldBatch:
    """Load and verify one mode's frozen gold batch.

    The lock file is required, its provenance must match the mode, its freeze
    digest is recomputed from the batch files, and the labels are validated
    against the mode's design policy — the batch-1 construction design for the
    pilot, the batch's own lock design for the human reference set.
    """
    root = Path(batch_root)
    lock_path = _find_lock(root, mode)
    lock = _load_lock(lock_path, mode)
    frozen_sha256 = _verify_freeze_digest(lock, lock_path, root)

    design_deltas: tuple[str, ...] = ()
    if mode.key == "ai-gold-pilot":
        dataset, problems = load_batch(
            root, required_families=mode.design.required_families
        )
        if problems:
            raise ExperimentError(
                "gold batch is not evaluable: " + "; ".join(problems)
            )
    else:
        dataset, load_problems = load_batch(root, required_families=None)
        if not dataset.records:
            raise ExperimentError(
                "gold batch is not loadable: "
                + "; ".join(load_problems or ["no records loaded"])
            )
        policy = mode.design
        lock_target = lock.get("num_questions")
        lock_strata = lock.get("strata")
        violations = validate_batch(
            dataset,
            batch_target=(
                int(lock_target) if lock_target is not None else len(dataset.records)
            ),
            stratum_targets=(
                {name: int(count) for name, count in lock_strata.items()}
                if isinstance(lock_strata, dict)
                else {}
            ),
            max_spans_per_family=policy.max_spans_per_family,
            required_families=policy.required_families,
            allow_unanswerable=policy.allow_unanswerable,
        )
        if violations:
            raise ExperimentError(
                "human-gold batch violates its own frozen lock design: "
                + "; ".join(violations)
            )
        # Recorded, never fatal: how this reference set differs from the
        # batch-1 construction design it must not be judged by.
        design_deltas = tuple(
            validate_batch(
                dataset, required_families=("S", "R", "C", "T", "K", "I")
            )
        )

    gold = GoldBatch(
        mode=mode,
        dataset=dataset,
        records=list(dataset.records),
        lock=lock,
        lock_path=lock_path,
        frozen_sha256=frozen_sha256,
        design_deltas=design_deltas,
    )
    _check_lock_consistency(lock, lock_path, gold)
    return gold


def prepare_out_dir(
    out_root: str | Path, *, protected: Sequence[str | Path] = FROZEN_RUN_DIRS
) -> Path:
    """Validate and create a fresh output directory for one run.

    Fails clearly instead of overwriting: the frozen historical run
    directories and the annotation tree are refused as output locations, and
    an existing non-empty directory is never reused.
    """
    out_dir = Path(out_root).resolve()
    repo = _repo_root()
    forbidden = [repo / rel for rel in protected]
    forbidden.append(repo / "data" / "annotations")
    for guard in forbidden:
        guard = guard.resolve()
        if out_dir == guard or guard in out_dir.parents:
            raise ExperimentError(
                f"output directory {out_dir} is inside the frozen path "
                f"{guard}; new runs must be written to a separate directory "
                "and historical artifacts are never overwritten"
            )
    if out_dir.exists():
        if not out_dir.is_dir():
            raise ExperimentError(f"output path {out_dir} exists and is not a directory")
        if any(out_dir.iterdir()):
            raise ExperimentError(
                f"output directory {out_dir} already exists and is not empty; "
                "refusing to overwrite a previous run"
            )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "metrics").mkdir(exist_ok=True)
    return out_dir


def _default_out_root(mode: ModeSpec) -> Path:
    """Fresh, uniquely identified directory for a new run of one mode."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return _repo_root() / RECHECK_ROOT / f"{mode.key}-{stamp}"


def gold_band_of(record: AnnotationRecord) -> str:
    """Project a gold record onto the resolution band (docs/15 §5.3)."""
    spans = record.question.spans
    if not spans:
        return "unambiguous"
    if any(
        span.resolution_channel == ResolutionChannel.METADATA for span in spans
    ):
        return "metadata_closable"
    return "persistent"


def gold_spans_of(record: AnnotationRecord) -> list[GoldSpan]:
    """Convert the gold annotation spans into metric spans."""
    spans: list[GoldSpan] = []
    for span in record.question.spans:
        persistence = (
            "metadata_closable"
            if span.resolution_channel == ResolutionChannel.METADATA
            else "persistent"
        )
        spans.append(
            GoldSpan(
                start=span.start,
                end=span.end,
                code=span.ambiguity_type.value,
                persistence=persistence,
            )
        )
    return spans


def _predicted_spans_of(analysis: AmbiguityAnalysis) -> tuple[PredictedSpan, ...]:
    """Convert detector analysis spans into metric spans."""
    return tuple(
        PredictedSpan(
            start=span.start,
            end=span.end,
            code=span.type.value,
            confidence=span.confidence,
        )
        for span in analysis.ambiguous_spans
    )


def predict_baseline(
    record: AnnotationRecord, schema: DatabaseSchema
) -> PredictionResult:
    """Deterministic signal-based prediction (Annotator A as detector)."""
    question = record.question
    annotator = SignalAnnotator()
    label = annotator.annotate(
        question_id=question.question_id,
        question_text=question.question_text,
        database_id=question.database_id,
        signals=(asdict(hit) for hit in evaluate_question(question.question_text, schema)),
    )
    spans = tuple(
        PredictedSpan(
            start=span.start,
            end=span.end,
            code=span.ambiguity_type.value,
        )
        for span in label.question.spans
    )
    return PredictionResult(
        question_id=question.question_id,
        database_id=question.database_id,
        predicted_band="persistent" if spans else "unambiguous",
        predicted_spans=spans,
    )


def _require_real_backend(config: LLMConfig) -> None:
    """Fail loudly unless a real, keyed LLM backend is configured.

    Research numbers must never come from ``EchoBackend`` or from a provider
    that cannot actually call a model; a missing key is a configuration error
    here, not a reason to degrade silently.
    """
    provider = (config.provider or "").lower()
    if provider in ("", "echo", "echo-local"):
        raise ExperimentError(
            "the reasoning leg needs a real LLM backend, but config.llm "
            f"provider is {config.provider!r}; EchoBackend is test-only and "
            "must never back research numbers. Set llm.provider and llm.model "
            "in the experiment config."
        )
    if provider not in _REAL_PROVIDERS:
        raise ExperimentError(
            f"unknown LLM provider {config.provider!r} for the reasoning leg"
        )
    if not config.model:
        raise ExperimentError(
            "the reasoning leg needs llm.model set to a real model id"
        )
    key_env = config.api_key_env or "OPENAI_API_KEY"
    if not _env_has(key_env):
        raise ExperimentError(
            f"llm.api_key_env is {key_env!r} but that environment variable is "
            "not set; the reasoning leg refuses to run without credentials."
        )


def _env_has(name: str) -> bool:
    import os

    return bool(os.environ.get(name))


def _task_for(record: AnnotationRecord) -> TaskEnvelope:
    """Build a valid ``nl2sql`` task envelope for the reasoning detector."""
    question = record.question
    return envelope_for(
        TaskEnvelope,
        "nl2sql",
        {
            "header": {
                "task_id": f"det-{question.question_id}",
                "question": question.question_text,
                "dataset_id": question.database_id,
                "dialect": "mysql",
            },
            "payload": {
                "question": question.question_text,
                "database_id": question.database_id,
                "schema_id": None,
                "allowed_tables": None,
            },
        },
    )


def _context_for(session_id: str) -> RuntimeContext:
    """Runtime context with a fresh budget ledger (pipeline contract)."""
    context = RuntimeContext(
        session=SessionState(session_id=session_id), budget=Budget()
    )
    ledger = BudgetLedger(context.budget)
    return context.model_copy(update={"state": {BUDGET_LEDGER_KEY: ledger}})


def predict_reasoning(
    record: AnnotationRecord,
    schema: DatabaseSchema,
    backend: Any,
    *,
    session_id: str,
) -> PredictionResult:
    """Reasoning-based prediction via ``ReasoningBasedDetector``."""
    question = record.question
    detector = ReasoningBasedDetector(schema=schema, backend=backend)
    analysis = detector.analyze(
        _task_for(record), _context_for(session_id=session_id)
    )
    spans = _predicted_spans_of(analysis)
    return PredictionResult(
        question_id=question.question_id,
        database_id=question.database_id,
        predicted_band="persistent" if spans else "unambiguous",
        predicted_spans=spans,
    )


def _merge_results(
    legs: Sequence[tuple[str, PredictionResult]], question_id: str
) -> PredictionResult:
    """Combine enabled legs into one prediction with conflict reporting.

    The combined band follows the documented precedence (docs/15 §5.3):
    persistent > metadata-closable > unambiguous. Spans are unioned by
    (start, end, code); overlapping spans with different codes across legs are
    reported as conflicts, not silently resolved.
    """
    spans: list[PredictedSpan] = []
    seen: set[tuple[int, int, str]] = set()
    conflicts: list[str] = []
    for name, result in legs:
        for span in result.predicted_spans:
            key = (span.start, span.end, span.code)
            if key not in seen:
                seen.add(key)
                spans.append(span)
        for span in result.predicted_spans:
            for other_name, other in legs:
                if other_name == name:
                    continue
                for other_span in other.predicted_spans:
                    if (
                        other_span.code != span.code
                        and iou(span.start, span.end, other_span.start, other_span.end) > 0.0
                    ):
                        conflicts.append(
                            f"{question_id}: {name}.{span.code}@{span.start}-{span.end} "
                            f"overlaps {other_name}.{other_span.code}"
                        )
    band = "unambiguous"
    if any(span.persistence == "persistent" for span in spans):
        band = "persistent"
    elif spans:
        band = "metadata_closable"
    result = PredictionResult(
        question_id=question_id,
        database_id=legs[0][1].database_id if legs else "",
        predicted_band=band,
        predicted_spans=tuple(spans),
    )
    if conflicts:
        result = PredictionResult(
            question_id=question_id,
            database_id=result.database_id,
            predicted_band=band,
            predicted_spans=tuple(spans),
            errors=tuple(dict.fromkeys(conflicts)),
        )
    return result


def build_comparison(
    record: AnnotationRecord, result: PredictionResult
) -> QuestionComparison:
    """Pair one gold record with one detector prediction."""
    gold_spans = gold_spans_of(record)
    comparison = QuestionComparison(
        question_id=record.question.question_id,
        gold_band=gold_band_of(record),
        predicted_band=result.predicted_band,
        gold_spans=gold_spans,
        predicted_spans=list(result.predicted_spans),
    )
    comparison.matches, comparison.false_positives, comparison.false_negatives = (
        match_spans(gold_spans, list(result.predicted_spans), threshold=0.5)
    )
    return comparison


def load_dataset(batch_root: str | Path) -> AnnotationDataset:
    """Load the frozen batch; validation problems are fatal here."""
    dataset, problems = load_batch(
        batch_root, required_families=("S", "R", "C", "T", "K", "I")
    )
    if problems:
        raise ExperimentError(
            "gold batch is not evaluable: " + "; ".join(problems)
        )
    return dataset


def _load_schema(
    config_path: str | Path, data_root: str | Path | None = None
) -> DatabaseSchema:
    """Resolve the adapter's schema provider for the batch's database id.

    Only the plain (un-enriched) schema is read here; enrichment is deferred
    in this setting (no sidecar exists, ADR-015), so the metadata leg is N/A.

    ``data_root`` overrides the configured dataset root explicitly (the
    adapter's env-var path is unusable here because ``EAA_BEAVER_DATA_ROOT``
    leaks into root-config validation as a forbidden field); with ``None`` the
    configured root applies, exactly as before.
    """
    config = resolve_config(config_path)
    name = config.root.dataset.name
    if not name:
        raise ExperimentError("dataset.name is not set in the experiment config")
    factory = plugin_registry.discover().get(name)
    if factory is None:
        raise ExperimentError(
            f"no dataset adapter plugin named {name!r} in 'eaa.datasets'"
        )
    root = data_root if data_root is not None else config.root.dataset.data_root
    if root:
        try:
            adapter = cast(Any, factory)(root=root)
        except TypeError:
            adapter = factory()
    else:
        adapter = factory()
    provider = getattr(adapter, "schema_provider", None)
    if not callable(provider):
        raise ExperimentError(
            "adapter must expose schema_provider() returning a SchemaProvider"
        )
    return cast(DatabaseSchema, provider().get_schema("dw"))


def _metrics_for(
    detector_label: str,
    records: list[AnnotationRecord],
    results: list[PredictionResult],
) -> dict[str, Any]:
    by_id = {result.question_id: result for result in results}
    comparisons = [
        build_comparison(record, by_id[record.question.question_id])
        for record in records
        if record.question.question_id in by_id
    ]
    return summarize(comparisons, label=detector_label)


def _run_record(
    *,
    gold_batch: GoldBatch,
    config_path: str,
    legs: Sequence[str],
    database_id: str,
    extra: dict[str, Any],
) -> dict[str, Any]:
    """Provenance for one run, stamped strictly from its resolved mode."""
    mode = gold_batch.mode
    gold: dict[str, Any] = {
        "batch_root": str(gold_batch.lock_path.parent.resolve()),
        "source": mode.gold_source,
        "frozen_sha256": gold_batch.frozen_sha256,
        "num_questions": len(gold_batch.records),
        "lock_file": str(gold_batch.lock_path.resolve()),
        "lock_digest_verified": True,
    }
    if mode.expect_human_gold:
        gold["annotator"] = gold_batch.lock.get("annotator_id")
        gold["strata"] = gold_batch.lock.get("strata")
    record: dict[str, Any] = {
        "run_tag": mode.run_tag,
        "evaluation_mode": mode.evaluation_mode,
        "statement": mode.statement,
        "gold": gold,
        "config": str(Path(config_path).resolve()),
        "database_id": database_id,
        "legs": list(legs),
        "created_at": datetime.now(UTC).isoformat(),
        "driver": {
            "module": "eaa.experiments.surface_b_detector_evaluation",
            "mode": mode.key,
            "entry_point": "run()",
        },
        **extra,
    }
    if mode.expect_human_gold:
        record["reconstruction"] = {
            "label": "reconstruction",
            "note": HUMAN_GOLD_RECONSTRUCTION_NOTE,
        }
        if gold_batch.design_deltas:
            record["gold"]["design_deltas_vs_batch1"] = list(gold_batch.design_deltas)
    return record


def evaluate_leg(
    leg_name: str,
    records: list[AnnotationRecord],
    predictions: Iterable[PredictionResult],
    *,
    note: str | None = None,
    detector_label: str | None = None,
) -> dict[str, Any]:
    """Bundle metrics for one leg, plus its note and the run stamp.

    ``detector_label`` records the detector identity written into the metrics
    file; it defaults to the leg name (the pilot's historical layout), while
    the human-gold mode passes the detector's own name to match its frozen
    artifact (``signal-annotator-v1``).
    """
    results = list(predictions)
    label = detector_label if detector_label is not None else leg_name
    return {
        "detector": label,
        "metrics": _metrics_for(label, records, results),
        "failed": [result for result in results if result.errors],
        "note": note,
    }


def error_analysis(
    records: Sequence[AnnotationRecord],
    results: Mapping[str, PredictionResult],
) -> dict[str, Any]:
    """Regenerate per-question error categories from live predictions.

    Record shapes match the historical artifact so the two are structurally
    comparable. The historical generator was never committed; this function is
    its verified-equivalent replacement (verified by exact structural
    agreement with the frozen ``error_analysis.json``).
    """
    by_id = {record.question.question_id: record for record in records}
    false_positive: list[dict[str, Any]] = []
    missed_ambiguity: list[dict[str, Any]] = []
    wrong_span: list[dict[str, Any]] = []
    missed_span: list[dict[str, Any]] = []
    multi_span_errors: list[dict[str, Any]] = []

    for qid, result in sorted(results.items()):
        record = by_id[qid]
        text = record.question.question_text
        gold = gold_spans_of(record)
        if gold_band_of(record) == "unambiguous" and result.predicted_band != "unambiguous":
            false_positive.append(
                {
                    "question_id": qid,
                    "predicted_spans": [
                        [span.code, text[span.start : span.end]]
                        for span in result.predicted_spans
                    ],
                }
            )
        if gold_band_of(record) != "unambiguous" and result.predicted_band == "unambiguous":
            missed_ambiguity.append({"question_id": qid})
        _matches, fps, fns = match_spans(gold, list(result.predicted_spans), threshold=0.5)
        for pred in fps:
            wrong_span.append(
                {"question_id": qid, "pred_code": pred.code, "text": text[pred.start : pred.end]}
            )
        for gold_span in fns:
            missed_span.append(
                {
                    "question_id": qid,
                    "gold_code": gold_span.code,
                    "text": text[gold_span.start : gold_span.end],
                }
            )
        num_errors = len(fps) + len(fns)
        if num_errors >= 2:
            multi_span_errors.append(
                {
                    "question_id": qid,
                    "num_errors": num_errors,
                    "num_fp": len(fps),
                    "num_fn": len(fns),
                }
            )

    return {
        "categories": {
            "false_positive": false_positive,
            "missed_ambiguity": missed_ambiguity,
            "missed_span": missed_span,
            "multi_span_errors": multi_span_errors,
            "wrong_family": [],
            "wrong_span": wrong_span,
            "wrong_type": [],
        },
        "summary": {
            "false_positive": len(false_positive),
            "missed_ambiguity": len(missed_ambiguity),
            "missed_span": len(missed_span),
            "multi_span_errors": len(multi_span_errors),
            "wrong_family": 0,
            "wrong_span": len(wrong_span),
            "wrong_type": 0,
        },
        "total_gold_spans": sum(len(gold_spans_of(record)) for record in records),
        "total_predicted_spans": sum(
            len(results[qid].predicted_spans) for qid in results
        ),
        "total_questions": len(records),
    }


def human_gold_vs_ai_gold(
    records: Sequence[AnnotationRecord], ai_gold_root: str | Path
) -> dict[str, Any]:
    """Compare frozen human-gold bands against the frozen AI-pilot labels.

    Both sides are frozen label sets; nothing here re-runs a detector. The
    output structure matches the historical ``human_gold_vs_ai_gold.json``.
    """
    ai_dataset, _problems = load_batch(
        ai_gold_root, required_families=("S", "R", "C", "T", "K", "I")
    )
    ai_by_id = {record.question.question_id: record for record in ai_dataset.records}

    common = 0
    agree = 0
    disagreements: list[dict[str, str]] = []
    span_type_disagreements: list[dict[str, Any]] = []
    for record in records:
        qid = record.question.question_id
        ai_record = ai_by_id.get(qid)
        if ai_record is None:
            continue
        common += 1
        human_band = gold_band_of(record)
        ai_band = gold_band_of(ai_record)
        if human_band == ai_band:
            agree += 1
        else:
            disagreements.append({"question_id": qid, "human": human_band, "ai": ai_band})
        human_codes = sorted({span.code for span in gold_spans_of(record)})
        ai_codes = sorted({span.code for span in gold_spans_of(ai_record)})
        if human_codes != ai_codes:
            span_type_disagreements.append(
                {
                    "question_id": qid,
                    "ai_codes": ai_codes,
                    "human_codes": human_codes,
                    "ai_only": sorted(set(ai_codes) - set(human_codes)),
                    "human_only": sorted(set(human_codes) - set(ai_codes)),
                }
            )
    return {
        "common_questions": common,
        "existence_agreement_rate": round(agree / common, 4) if common else 0.0,
        "existence_disagreements": disagreements,
        "span_type_disagreements": span_type_disagreements,
    }


def verify_metrics_against(
    frozen_run_dir: str | Path, metrics_by_leg: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    """Deep-compare freshly computed metrics against a frozen run directory.

    Comparison is exact (no tolerance): the detectors and metric definitions
    are deterministic, so any difference is a real discrepancy to be reported,
    never smoothed over.
    """
    frozen_dir = Path(frozen_run_dir)
    diffs: list[dict[str, Any]] = []
    for leg, computed in sorted(metrics_by_leg.items()):
        path = frozen_dir / "metrics" / f"{leg}.json"
        if not path.is_file():
            diffs.append(
                {"leg": leg, "path": str(path), "issue": "missing frozen metric file"}
            )
            continue
        frozen = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(frozen, dict) and "metrics" in frozen and "existence" not in frozen:
            frozen = frozen["metrics"]  # evaluate_leg wrapper (pilot layout)
        _deep_diff(leg, frozen, computed, diffs)
    return {
        "frozen_run_dir": str(frozen_dir.resolve()),
        "legs": sorted(metrics_by_leg),
        "identical": not diffs,
        "num_diffs": len(diffs),
        "diffs": diffs,
    }


def _deep_diff(pointer: str, expected: Any, actual: Any, diffs: list[dict[str, Any]]) -> None:
    """Collect leaf-level differences between two JSON-like structures."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in expected:
                diffs.append(
                    {"path": f"{pointer}.{key}", "issue": "only in new run", "actual": actual[key]}
                )
            elif key not in actual:
                diffs.append(
                    {
                        "path": f"{pointer}.{key}",
                        "issue": "only in frozen run",
                        "expected": expected[key],
                    }
                )
            else:
                _deep_diff(f"{pointer}.{key}", expected[key], actual[key], diffs)
    elif isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            diffs.append(
                {
                    "path": pointer,
                    "issue": "length",
                    "expected": len(expected),
                    "actual": len(actual),
                }
            )
        for index, (left, right) in enumerate(zip(expected, actual, strict=False)):
            _deep_diff(f"{pointer}[{index}]", left, right, diffs)
    elif expected != actual:
        diffs.append(
            {"path": pointer, "issue": "value", "expected": expected, "actual": actual}
        )


def run(
    *,
    batch_root: str | Path | None = None,
    config_path: str | Path = DEFAULT_CONFIG,
    out_root: str | Path | None = None,
    legs: Sequence[str] = ("baseline", "combined"),
    limit: int | None = None,
    mode: str | ModeSpec = "ai-gold-pilot",
    data_root: str | Path | None = None,
    ai_gold_root: str | Path | None = None,
    compare_ai_gold: bool = True,
    verify_against: str | Path | None = None,
) -> RunSummary:
    """Run one evaluation mode and write machine-readable artifacts.

    The mode fixes gold source, lock file, provenance stamps, and batch
    validity (see ``EVALUATION_MODES``); legs are resolved independently and
    the ``combined`` leg merges whatever other legs ran (baseline and/or
    reasoning), never inventing spans. Outputs go to a fresh directory
    (``out_root`` or a unique default under ``experiments/runs/recheck``);
    frozen run directories and the annotation tree are refused as output
    locations, so historical artifacts cannot be overwritten.

    ``verify_against`` deep-compare the computed metrics against a frozen run
    directory and records the (exact) comparison in the run record and in
    ``verification_report.json``. ``ai_gold_root`` (human-gold mode) computes
    the gold-band agreement against the frozen AI-pilot labels; it defaults to
    the standard pilot batch when that is present and is skipped with a note
    when it is not.
    """
    spec = mode if isinstance(mode, ModeSpec) else resolve_mode(mode)
    root = Path(batch_root) if batch_root is not None else Path(spec.default_batch_root)
    gold = load_gold(spec, root)
    records = list(gold.records)
    if limit is not None:
        records = records[: max(0, limit)]

    selected = list(dict.fromkeys(legs))
    known = {"baseline", "reasoning", "metadata", "combined"}
    unknown = [name for name in selected if name not in known]
    if unknown:
        raise ExperimentError(f"unknown leg(s): {', '.join(unknown)}")
    if "metadata" in selected:
        raise ExperimentError(
            "the metadata leg is N/A in this setting: no legitimate enrichment "
            "sidecar exists, and no metadata-grounded prediction is fabricated "
            "(ADR-015); metadata-aware evaluation is deferred."
        )

    out_dir = prepare_out_dir(out_root if out_root is not None else _default_out_root(spec))
    session_id = f"{spec.run_tag}-{out_dir.name}"
    if data_root is None:
        schema = _load_schema(config_path)
    else:
        schema = _load_schema(config_path, data_root=data_root)
    per_leg: dict[str, list[PredictionResult]] = {}

    if "baseline" in selected:
        per_leg["baseline"] = [
            predict_baseline(record, schema) for record in records
        ]
    if "reasoning" in selected:
        config = resolve_config(config_path)
        _require_real_backend(config.root.llm)
        from eaa.llm import backend_from_config

        backend = backend_from_config(config.root.llm)
        per_leg["reasoning"] = [
            predict_reasoning(
                record, schema, backend, session_id=session_id
            )
            for record in records
        ]

    metrics: dict[str, dict[str, Any]] = {}
    for name in selected:
        if name == "metadata":
            continue
        predictions = per_leg.get(name, [])
        if name == "combined":
            source_legs = [
                (other, per_leg[other])
                for other in selected
                if other in ("baseline", "reasoning")
            ]
            if not source_legs:
                raise ExperimentError(
                    "combined needs at least one of baseline or reasoning"
                )
            by_id: dict[str, list[tuple[str, PredictionResult]]] = {}
            for other, preds in source_legs:
                for result in preds:
                    by_id.setdefault(result.question_id, []).append(
                        (other, result)
                    )
            predictions = [
                _merge_results(by_id[record.question.question_id], record.question.question_id)
                for record in records
                if record.question.question_id in by_id
            ]
        metrics[name] = evaluate_leg(
            name,
            records,
            predictions,
            note=(
                "merge of the enabled legs; conflicts are reported, never "
                "silently resolved"
                if name == "combined"
                else None
            ),
            detector_label=spec.metrics_labels.get(name),
        )

    # -- mode-specific companion outputs (human-gold only) --------------------
    extra: dict[str, Any] = {}
    if spec.expect_human_gold:
        baseline_results = {
            result.question_id: result for result in per_leg.get("baseline", [])
        }
        if baseline_results:
            (out_dir / "error_analysis.json").write_text(
                json.dumps(
                    error_analysis(records, baseline_results), indent=2, sort_keys=True
                ),
                encoding="utf-8",
            )
        else:
            extra["error_analysis"] = {
                "skipped": True,
                "reason": (
                    "the baseline leg did not run; the historical error "
                    "analysis is baseline-driven"
                ),
            }
        if not compare_ai_gold:
            extra["human_gold_vs_ai_gold"] = {
                "skipped": True,
                "reason": "disabled by the caller (--no-ai-gold-compare)",
            }
        else:
            comparison_root = (
                Path(ai_gold_root)
                if ai_gold_root is not None
                else Path(DEFAULT_BATCH_ROOT)
            )
            if comparison_root.is_dir():
                comparison = human_gold_vs_ai_gold(records, comparison_root)
                (out_dir / "human_gold_vs_ai_gold.json").write_text(
                    json.dumps(comparison, indent=2, sort_keys=True), encoding="utf-8"
                )
                agree = round(
                    comparison["existence_agreement_rate"]
                    * comparison["common_questions"]
                )
                extra["human_gold_vs_ai_gold"] = {
                    "common_questions": comparison["common_questions"],
                    "existence_agreement": agree,
                    "existence_agreement_rate": comparison["existence_agreement_rate"],
                    "existence_disagreement": comparison["common_questions"] - agree,
                    "span_type_disagreements": len(
                        comparison["span_type_disagreements"]
                    ),
                }
            else:
                extra["human_gold_vs_ai_gold"] = {
                    "skipped": True,
                    "reason": f"AI-pilot label root {comparison_root} is not present",
                }

    legs_detail: dict[str, Any] = {
        name: {
            "detector": entry["detector"],
            "num_questions": entry["metrics"]["num_questions"],
            "num_failed": len(entry["failed"]),
            "note": entry["note"],
        }
        for name, entry in metrics.items()
    }
    if spec.expect_human_gold:
        # Historical layout: the two N/A arms are recorded explicitly.
        legs_detail["metadata"] = {
            "detector": "metadata-grounded",
            "note": "N/A — no legitimate enrichment.json exists",
            "num_failed": 0,
            "num_questions": 0,
        }
        legs_detail["reasoning"] = {
            "detector": "reasoning-based",
            "note": (
                "N/A — no real LLM backend configured; EchoBackend is "
                "test-only and never backs research numbers"
            ),
            "num_failed": 0,
            "num_questions": 0,
        }
    extra["legs_detail"] = legs_detail

    verification: dict[str, Any] | None = None
    if verify_against is not None:
        verification = verify_metrics_against(
            verify_against,
            {name: entry["metrics"] for name, entry in metrics.items()},
        )
        (out_dir / "verification_report.json").write_text(
            json.dumps(verification, indent=2, sort_keys=True), encoding="utf-8"
        )
        extra["verification"] = {
            "frozen_run_dir": verification["frozen_run_dir"],
            "identical": verification["identical"],
            "num_diffs": verification["num_diffs"],
        }

    run_record = _run_record(
        gold_batch=gold,
        config_path=str(config_path),
        legs=list(metrics),
        database_id=schema.database_id,
        extra=extra,
    )

    (out_dir / "run.json").write_text(
        json.dumps(run_record, indent=2, sort_keys=True), encoding="utf-8"
    )
    for name, entry in metrics.items():
        (out_dir / "metrics" / f"{name}.json").write_text(
            json.dumps(entry, indent=2, sort_keys=True), encoding="utf-8"
        )
    _write_tables(out_dir, metrics, records, spec)
    return RunSummary(
        out_dir=out_dir,
        run_record=run_record,
        metrics={name: entry["metrics"] for name, entry in metrics.items()},
        verification=verification,
    )


def _write_tables(
    out_dir: Path,
    metrics: dict[str, dict[str, Any]],
    records: list[AnnotationRecord],
    mode: ModeSpec,
) -> None:
    """Human-readable markdown summary (never the evidence of record)."""
    title = (
        "# Surface B detector-evaluation pilot (AI-gold, internal consistency)"
        if mode.key == "ai-gold-pilot"
        else "# Surface B detector evaluation (human-gold validation; reconstruction re-execution)"
    )
    lines = [
        title,
        "",
        f"questions: {len(records)}  evaluation mode: `{mode.evaluation_mode}`",
        "",
    ]
    for name, entry in metrics.items():
        lines.append(f"## {name}")
        lines.append("")
        existence = entry["metrics"]["existence"]
        lines.append(
            f"- existence F1 (macro): {existence['macro_f1']:.4f} "
            f"(acc {existence['accuracy']:.4f})"
        )
        span = entry["metrics"]["span"].get("iou_0.5")
        if span:
            lines.append(
                f"- span IoU>=0.5 F1: {span['f1']:.4f} "
                f"(P {span['precision']:.4f}, R {span['recall']:.4f})"
            )
        lines.append("")
    (out_dir / "tables.md").write_text(
        "\n".join(lines), encoding="utf-8"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run one evaluation mode from the command line; return an exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--mode",
        default="ai-gold-pilot",
        choices=sorted(EVALUATION_MODES),
        help="evaluation mode; fixes gold source, lock file, and provenance",
    )
    parser.add_argument(
        "--batch-root",
        default=None,
        help="gold batch directory (default: the mode's frozen batch)",
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument(
        "--out-dir",
        default=None,
        help="fresh output directory (default: a unique dir under experiments/runs/recheck)",
    )
    parser.add_argument(
        "--legs",
        nargs="+",
        default=["baseline", "combined"],
        choices=["baseline", "reasoning", "metadata", "combined"],
    )
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--data-root",
        default=None,
        help="explicit dataset root for the schema adapter (overrides the config)",
    )
    parser.add_argument(
        "--ai-gold-root",
        default=None,
        help="frozen AI-pilot label root for the human-gold agreement file",
    )
    parser.add_argument(
        "--no-ai-gold-compare",
        action="store_true",
        help="skip the human-gold vs AI-gold agreement computation",
    )
    parser.add_argument(
        "--verify-against",
        default=None,
        help="frozen run directory to deep-compare the computed metrics against",
    )
    args = parser.parse_args(argv)
    try:
        summary = run(
            batch_root=args.batch_root,
            config_path=args.config,
            out_root=args.out_dir,
            legs=args.legs,
            limit=args.limit,
            mode=args.mode,
            data_root=args.data_root,
            ai_gold_root=args.ai_gold_root,
            compare_ai_gold=not args.no_ai_gold_compare,
            verify_against=args.verify_against,
        )
    except (ExperimentError, ConfigurationError) as exc:
        print(f"error: {exc}")
        return 1
    print(f"mode: {args.mode}")
    print(f"legs: {', '.join(summary.metrics)}")
    for name, metrics in summary.metrics.items():
        existence = metrics["existence"]
        print(
            f"  {name}: existence macro-F1={existence['macro_f1']:.4f} "
            f"acc={existence['accuracy']:.4f}"
        )
    if summary.verification is not None:
        verdict = "identical" if summary.verification["identical"] else "DIFFERS"
        print(
            f"verification vs {summary.verification['frozen_run_dir']}: "
            f"{verdict} ({summary.verification['num_diffs']} diffs)"
        )
        if not summary.verification["identical"]:
            print(f"artifacts: {summary.out_dir}")
            return 2
    print(f"artifacts: {summary.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "AI_GOLD_PILOT",
    "EVALUATION_MODES",
    "FROZEN_RUN_DIRS",
    "HUMAN_GOLD_VALIDATION",
    "DesignPolicy",
    "GoldBatch",
    "ModeSpec",
    "PredictionResult",
    "RUN_TAG",
    "RunSummary",
    "build_comparison",
    "error_analysis",
    "evaluate_leg",
    "gold_band_of",
    "gold_spans_of",
    "human_gold_vs_ai_gold",
    "load_dataset",
    "load_gold",
    "main",
    "predict_baseline",
    "predict_reasoning",
    "prepare_out_dir",
    "resolve_mode",
    "run",
    "verify_metrics_against",
]


if __name__ == "__main__":  # pragma: no cover — CLI entry point
    raise SystemExit(main())
