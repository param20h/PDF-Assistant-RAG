"""Offline tests: no LLM, no ragas import, no network."""
import math
import re
from pathlib import Path

import pytest

from app.evaluation.ragas_metrics import (
    GOLDEN_PDF_DIR,
    Thresholds,
    check_thresholds,
    load_golden_dataset,
    render_markdown_report,
    scores_from_rows,
    to_ragas_rows,
    validate_golden_dataset,
)


@pytest.fixture(scope="module")
def samples():
    return load_golden_dataset()


def test_dataset_is_valid(samples):
    assert len(samples) == 50
    assert validate_golden_dataset(samples) == []


def test_pr_subset_is_small_but_covers_the_pipeline(samples):
    subset = load_golden_dataset(subset_only=True)
    assert 10 <= len(subset) <= 20
    assert {"ingestion", "retrieval", "graphrag", "agent"} <= {s.category for s in subset}


def test_reference_contexts_exist_in_golden_pdfs(samples):
    pypdf = pytest.importorskip("pypdf")
    squash = lambda t: re.sub(r"\s+", "", t)
    text = {}
    for s in samples:
        if s.source_doc not in text:
            reader = pypdf.PdfReader(str(Path(GOLDEN_PDF_DIR) / s.source_doc))
            text[s.source_doc] = squash("".join(p.extract_text() or "" for p in reader.pages))
        for ctx in s.reference_contexts:
            assert squash(ctx) in text[s.source_doc], f"{s.id}: context not in {s.source_doc}"


def test_to_ragas_rows_keeps_missing_answers_as_empty(samples):
    rows = to_ragas_rows(samples[:2], {samples[0].id: "answer"}, {samples[0].id: ["ctx"]})
    assert rows[0]["response"] == "answer" and rows[0]["retrieved_contexts"] == ["ctx"]
    assert rows[1]["response"] == "" and rows[1]["retrieved_contexts"] == []


def _rows(**overrides):
    base = {"faithfulness": 0.9, "answer_relevancy": 0.9,
            "llm_context_precision_with_reference": 0.9, "context_recall": 0.9}
    return [{**base, **overrides}]


def test_scores_skip_nan_samples():
    rows = _rows() + _rows(faithfulness=float("nan")) + _rows(faithfulness=0.7)
    assert scores_from_rows(rows)["faithfulness"] == pytest.approx(0.8)


def test_scores_accept_alternate_column_names():
    rows = [{"faithfulness": 1, "response_relevancy": 1, "context_precision": 1, "llm_context_recall": 1}]
    assert all(v == 1 for v in scores_from_rows(rows).values())


def test_threshold_gate_passes_and_fails():
    good = scores_from_rows(_rows())
    assert check_thresholds(good) == []
    bad = scores_from_rows(_rows(faithfulness=0.5))
    assert any(f.startswith("faithfulness") for f in check_thresholds(bad))


def test_baseline_regression_gate():
    scores = scores_from_rows(_rows(context_recall=0.80))
    baseline = {"faithfulness": 0.9, "answer_relevancy": 0.9, "context_precision": 0.9, "context_recall": 0.9}
    failures = check_thresholds(scores, Thresholds(), baseline)
    assert failures == ["context_recall: dropped 0.100 vs baseline 0.900 (allowed 0.05)"]


def test_all_nan_metric_fails_the_gate():
    scores = scores_from_rows(_rows(faithfulness=float("nan")))
    assert math.isnan(scores["faithfulness"])
    assert any("no valid score" in f for f in check_thresholds(scores))


def test_markdown_report_lists_all_four_metrics():
    report = render_markdown_report(scores_from_rows(_rows()), n_samples=1)
    for term in ("Faithfulness", "Answer Relevance", "Context Precision", "Context Recall"):
        assert term in report


def test_golden_runner_defaults_to_subset(monkeypatch):
    import scripts.evaluate_golden as runner

    monkeypatch.setattr(
        runner.sys,
        "argv",
        ["evaluate_golden.py", "--subset"],
    )
    args = runner.parse_args()
    assert args.subset is True
    assert args.full is False


def test_golden_runner_main_rejects_subset_and_full(monkeypatch):
    import scripts.evaluate_golden as runner

    monkeypatch.setattr(
        runner.sys,
        "argv",
        ["evaluate_golden.py", "--subset", "--full"],
    )
    with pytest.raises(ValueError, match="Use --subset or --full"):
        runner.main()