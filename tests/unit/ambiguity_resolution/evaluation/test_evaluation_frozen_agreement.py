"""Agreement tests: re-execution vs the frozen historical metric files.

These are the strongest regression checks of the repaired driver: re-run each
mode on its original frozen inputs with the real BEAVER schema and deep-compare
the freshly computed metrics against the committed historical run outputs
(``verify_against``). They require the external BEAVER data root and are
skipped where it is absent; nothing in the frozen batches or run directories
is written.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from eaa.experiments import surface_b_detector_evaluation as ev

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[4]
FROZEN_PILOT = _REPO_ROOT / "data" / "annotations" / "surface_b" / "batch-1"
FROZEN_HUMAN = _REPO_ROOT / "data" / "annotations" / "surface_b" / "human-gold"
FROZEN_HUMAN_RUN = _REPO_ROOT / "experiments" / "runs" / "surface_b_human_gold_eval"
FROZEN_PILOT_RUN = _REPO_ROOT / "experiments" / "runs" / "surface_b_detector_eval"
CONFIG_PATH = str(_REPO_ROOT / "configs" / "experiments" / "phase1_beaver_eval.yaml")

#: The sibling framework copy of the official BEAVER download (gitignored);
#: overridable for machines keeping it elsewhere.
BEAVER_DATA_ROOT = Path(
    os.environ.get(
        "PAPER1_TEST_BEAVER_ROOT",
        str(_REPO_ROOT.parent / "Enterprise-AI-Analyst-Framework" / "data" / "raw" / "beaver"),
    )
)
_BEAVER_AVAILABLE = (BEAVER_DATA_ROOT / "manifest.json").is_file()
_SKIP_REASON = f"BEAVER data root not available at {BEAVER_DATA_ROOT}"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.skipif(not _BEAVER_AVAILABLE, reason=_SKIP_REASON)
def test_human_gold_reexecution_reproduces_frozen_metrics(tmp_path: Path) -> None:
    """Human-gold mode reproduces every frozen metric value and companion file."""
    out = tmp_path / "out"
    summary = ev.run(
        mode="human-gold",
        batch_root=FROZEN_HUMAN,
        out_root=out,
        config_path=CONFIG_PATH,
        legs=("baseline", "combined"),
        data_root=BEAVER_DATA_ROOT,
        ai_gold_root=FROZEN_PILOT,
        verify_against=FROZEN_HUMAN_RUN,
    )
    assert summary.verification is not None, "verification report missing"
    assert summary.verification["identical"] is True, summary.verification["diffs"]

    fresh_error = _read(out / "error_analysis.json")
    frozen_error = _read(FROZEN_HUMAN_RUN / "error_analysis.json")
    assert fresh_error == frozen_error

    fresh_agreement = _read(out / "human_gold_vs_ai_gold.json")
    frozen_agreement = _read(FROZEN_HUMAN_RUN / "human_gold_vs_ai_gold.json")
    assert fresh_agreement == frozen_agreement


@pytest.mark.skipif(not _BEAVER_AVAILABLE, reason=_SKIP_REASON)
def test_pilot_reexecution_reproduces_frozen_metrics(tmp_path: Path) -> None:
    """AI-gold pilot mode reproduces the historical pilot metric files."""
    out = tmp_path / "out"
    summary = ev.run(
        mode="ai-gold-pilot",
        batch_root=FROZEN_PILOT,
        out_root=out,
        config_path=CONFIG_PATH,
        legs=("baseline", "combined"),
        data_root=BEAVER_DATA_ROOT,
        verify_against=FROZEN_PILOT_RUN,
    )
    assert summary.verification is not None, "verification report missing"
    assert summary.verification["identical"] is True, summary.verification["diffs"]
