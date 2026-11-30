# Changelog

All notable changes to Paper 1: NL2SQL Ambiguity Detection are documented here.

## [Unreleased]

### Added
- Mode-driven evaluation entry point in `src/eaa/experiments/surface_b_detector_evaluation.py`:
  `--mode ai-gold-pilot|human-gold` (also `ev.run(mode=...)`) selects the gold source,
  lock file, provenance stamps, and batch-validity policy before any metric is computed,
  so an AI-gold pilot run and a human-gold validation run can never be mixed silently.
  Both modes verify the freeze digest recorded in their lock, refuse a lock whose
  `human_gold` provenance contradicts the selected mode, and fail clearly on missing
  locks, changed bytes, or lock/label inconsistencies. New runs default to unique
  timestamped directories under `experiments/runs/recheck/` and refuse the frozen run
  directories, the `data/annotations` tree, and any non-empty output directory.
  `--verify-against <frozen-run-dir>` deep-compares freshly computed metrics with a
  historical run and reports every differing leaf (exit 2 on mismatch);
  `--data-root` points schema loading at an external BEAVER copy.
  Runnable as `python -m eaa.experiments.surface_b_detector_evaluation`.
- Regression tests for the entry point: 25 unit tests
  (`tests/unit/ambiguity_resolution/evaluation/test_evaluation_modes.py`, marked `unit`)
  covering mode/lock selection, run-record provenance, fail-fast behaviors, output
  isolation, hand-derived metric math, and the pilot/verify/reconstruct distinction;
  2 integration tests (`test_evaluation_frozen_agreement.py`, marked `integration`,
  skipped when the BEAVER data root is absent) re-executing both frozen batches and
  deep-comparing against the frozen metric files.

### Fixed
- The frozen machine-pilot run `experiments/runs/surface_b_detector_eval/` is now part of the
  artifact (whitelisted in `.gitignore`); before, only the human-gold run was tracked, so
  `--verify-against` for the pilot could not run from a clean checkout. Metric files are
  byte-identical to the framework repository's copy; `run.json` differs only in using
  repository-relative paths instead of absolute local paths.
- `.gitattributes` keeps the frozen annotation and run files byte-exact (`-text`). With Git
  for Windows defaults (`core.autocrlf=true`) a fresh clone converted them to CRLF, every
  SHA-256 freeze check failed, and 13 tests failed from a clean checkout. Stored bytes are
  unchanged.
- The integration tests' BEAVER override is now `PAPER1_TEST_BEAVER_ROOT`; the earlier
  `EAA_TEST_BEAVER_ROOT` was read by the configuration loader as an `EAA_*` setting and
  failed config validation.
- README documents a dedicated virtual environment (the `eaa` package name is shared with the
  Enterprise AI Analyst Framework, which can shadow this tree) and the commands that
  re-execute both frozen runs.
- Detector label written into human-gold metrics files is now the detector's own name
  (`signal-annotator-v1`, per `SignalAnnotator.name`), matching the frozen human-gold
  artifact layout; the pilot keeps the leg name (`baseline`), matching the frozen pilot
  layout. Only the label string changed — no metric value differs from either frozen run
  (verified: both modes re-executed 2026-10-23 with 0 diffs against
  `experiments/runs/surface_b_detector_eval` and `experiments/runs/surface_b_human_gold_eval`).
- README "Human Gold Evaluation Set" table: the SHA-256 row now prints the canonical freeze
  digest `1df1ee495b67f2430da995a1ab8ea1c5a693c2b1c32e2737ad9a6e55fee210a4` recorded in
  `human-gold.v1.lock` (previously `be7a76e2…`, which is the raw SHA-256 of `tasks.json` —
  a file the freeze set excludes by design). Verified by recomputation on 2026-09-26 using
  the repository's own `_freeze_digest`; no frozen label, lock, or evaluation output changed.
- Restored `src/eaa/metadata/` (byte-identical to the framework tree; the export
  snapshot omitted it even though its tests were included and the export manifest
  never excluded it). Clean-checkout `pytest tests/` now collects fully and passes
  **256/256** (previously 181 passed while the 75 detector tests failed collection).
  Also removed the now-obsolete `type: ignore[import-untyped]` on the lazy
  `eaa.metadata` import in `src/eaa/experiments/baseline.py` (comment only — the
  lazy import and all behavior are unchanged) and let ruff re-sort two test import
  blocks now that `eaa.metadata` resolves as first-party. `ruff check src/ tests/`
  and `mypy src/` (120 files) are clean. The metadata evaluation leg remains N/A
  (no enrichment source exists for the evaluated data); no evaluation output changed.
- `PAPER1.md` "Key Observations" #1: false-positive denominator corrected from
  "19 FP on 18 unambiguous questions" to "19 FP on the 20 span-free questions"
  (the non-ambiguous gold pool is 18 unambiguous + 2 unanswerable items; the frozen
  metrics record FP=19 with strata 25/18/2, and the manuscript abstract and
  discussion already used the correct 20-question denominator).
  Documentation-only change: no label, lock, metric, or evaluation output changed.

### Changed
- `src/eaa/ambiguity_resolution/annotations/qc.py`: `validate_batch` gained two optional
  parameters (`max_spans_per_family`, `allow_unanswerable`) so a mode can validate a
  batch against its own recorded design; defaults are unchanged and keep the batch-1
  acceptance contract exactly as before (all existing QC checks and messages are
  untouched; no frozen label, lock, or output changed).
- The detector-evaluation driver's default output root is no longer the bare
  `surface_b_detector_eval` directory (which would collide with the frozen pilot run);
  fresh runs land in unique `experiments/runs/recheck/<mode>-<UTC stamp>/` directories,
  and the driver refuses to write into any frozen run directory or the annotation tree.
- Taxonomy documentation synchronized to the canonical 24-code implementation
  (`src/eaa/core/contracts/ambiguity.py`: eight ambiguity families plus a separate
  unanswerability branch, nine family letters). Corrected in `README.md`,
  `PAPER1.md`, `docs/24_Paper1_UI.md`, and the UI description string. The
  "10 ambiguity types across 6 families" phrasing under `[0.5.0]` reflects the
  superseded draft design and is kept only as historical record. No enum member,
  detector, label file, or evaluation output changed.

## [1.0.0] - 2026-08-21

### Final Release — Paper 1 Frozen

#### Added
- Human Gold evaluation set: 45 annotated questions, frozen with SHA-256 verification
- Human Gold evaluation results: SignalAnnotator baseline vs Human Gold
- Error analysis: span granularity mismatch documented
- Human Gold vs AI-GOLD pilot comparison (53.3% existence agreement)
- Standalone repository snapshot

#### Frozen
- Human Gold SHA-256: `1df1ee495b67f2430da995a1ab8ea1c5a693c2b1c32e2737ad9a6e55fee210a4`
- AI Pilot SHA-256: `e215880a439656dfce29d0d9e4f466193fb78f60bf3b894aef9734bc0d469db7`

## [0.9.0] - 2026-08-19

### Human Gold Annotation Workflow

#### Added
- Human annotation app (Flask-based UI)
- Annotation workspace generation from candidates
- Human validator with M1.5 taxonomy enforcement
- Batch regeneration from meta files
- Separate human-gold lock file

#### Fixed
- `clarification_required` bug: 26 spans corrected to `true`
- `dw_1061` unanswerable note added

## [0.8.0] - 2026-08-15

### AI-Gold Pilot Evaluation

#### Added
- SignalAnnotator baseline detector
- 16 signal detectors for M1.5 taxonomy
- Evaluation metrics: existence, span IoU, classification, persistence
- Deterministic evaluation pipeline
- Baseline results: existence macro F1 = 0.4952

## [0.7.0] - 2026-08-10

### Annotation Infrastructure

#### Added
- AI annotation batch generation
- Annotation models with M1.5 taxonomy
- QC validation pipeline
- Provenance tracking
- Batch freeze and lock mechanism

## [0.6.0] - 2026-08-05

### Detector Architecture

#### Added
- ReasoningBasedDetector (LLM-based)
- MetadataGroundedDetector (enrichment-based)
- Schema index for detector grounding
- Text matching utilities

## [0.5.0] - 2026-08-01

### M1.5 Taxonomy

#### Added
- 10 ambiguity types across 6 families
- Ambiguity contracts and models
- Demo CLI with baseline mode

## [0.4.0] - 2026-07-25

### Candidate Selection

#### Added
- Question screening signals
- Candidate pool generation
- BEAVER adapter integration

## [0.3.0] - 2026-07-20

### Core Framework

#### Added
- Core contracts and registry
- Plugin system for dataset adapters
- Configuration loader
- Observability infrastructure

## [0.2.0] - 2026-07-15

### BEAVER Adapter

#### Added
- BEAVER dataset adapter
- Schema provider
- Manifest and metadata handling

## [0.1.0] - 2026-07-10

### Initial Setup

#### Added
- Project structure
- pyproject.toml
- Basic test infrastructure
