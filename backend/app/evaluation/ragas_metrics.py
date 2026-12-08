"""RAGAS metric definitions, quality gates, and golden-dataset helpers.

This module deliberately contains no pipeline logic (ingestion, retrieval,
generation). Your pipeline produces, for each golden sample, a ``response`` and
``retrieved_contexts``; this module turns those into RAGAS rows, builds the four
metrics from the issue, and checks the scores against thresholds / a baseline.

    samples = load_golden_dataset(subset_only=True)          # PR run
    rows    = to_ragas_rows(samples, answers, contexts)      # your pipeline's output
    result  = evaluate(EvaluationDataset.from_list(rows),
                       metrics=build_metrics(), llm=..., embeddings=...)
    scores  = scores_from_rows(result.to_pandas().to_dict("records"))
    failures = check_thresholds(scores)                      # [] means pass

``ragas`` is imported lazily so the loader/validator/gates work (and can be
unit-tested) without the evaluation dependencies or any LLM key.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

EVAL_DIR = Path(__file__).resolve().parents[2] / "evaluation"  # backend/evaluation
DEFAULT_DATASET = EVAL_DIR / "golden_dataset.jsonl"
GOLDEN_PDF_DIR = EVAL_DIR / "golden_pdfs"

VALID_DIFFICULTIES = {"easy", "medium"}


# --------------------------------------------------------------------------- #
# Golden dataset
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class GoldenSample:
    id: str
    question: str
    reference: str
    reference_contexts: tuple[str, ...]
    source_doc: str
    source_section: str
    category: str
    difficulty: str
    in_pr_subset: bool


def load_golden_dataset(
    path: Path | str | None = None,
    *,
    subset_only: bool = False,
    ids: Iterable[str] | None = None,
) -> list[GoldenSample]:
    """Load golden samples. ``subset_only`` keeps the PR-subset rows."""
    path = Path(path) if path else DEFAULT_DATASET
    wanted = set(ids) if ids is not None else None
    samples: list[GoldenSample] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            sample = GoldenSample(
                id=raw["id"],
                question=raw["question"],
                reference=raw["reference"],
                reference_contexts=tuple(raw["reference_contexts"]),
                source_doc=raw["source_doc"],
                source_section=raw.get("source_section", ""),
                category=raw["category"],
                difficulty=raw["difficulty"],
                in_pr_subset=bool(raw.get("in_pr_subset", False)),
            )
        except (KeyError, json.JSONDecodeError) as exc:
            raise ValueError(f"{path.name}:{line_no}: invalid golden sample ({exc!r})") from exc
        if subset_only and not sample.in_pr_subset:
            continue
        if wanted is not None and sample.id not in wanted:
            continue
        samples.append(sample)
    return samples


def validate_golden_dataset(
    samples: Sequence[GoldenSample],
    pdf_dir: Path | str | None = None,
) -> list[str]:
    """Return a list of problems (empty list = dataset is healthy)."""
    pdf_dir = Path(pdf_dir) if pdf_dir else GOLDEN_PDF_DIR
    problems: list[str] = []
    seen: set[str] = set()
    for s in samples:
        if s.id in seen:
            problems.append(f"{s.id}: duplicate id")
        seen.add(s.id)
        if not s.question.strip():
            problems.append(f"{s.id}: empty question")
        if not s.reference.strip():
            problems.append(f"{s.id}: empty reference")
        if not s.reference_contexts or not all(c.strip() for c in s.reference_contexts):
            problems.append(f"{s.id}: missing reference_contexts")
        if s.difficulty not in VALID_DIFFICULTIES:
            problems.append(f"{s.id}: invalid difficulty {s.difficulty!r}")
        if not (pdf_dir / s.source_doc).is_file():
            problems.append(f"{s.id}: source_doc {s.source_doc!r} not found in {pdf_dir}")
    return problems


def to_ragas_rows(
    samples: Sequence[GoldenSample],
    responses: Mapping[str, str],
    retrieved_contexts: Mapping[str, Sequence[str]],
) -> list[dict[str, Any]]:
    """Build rows for ``EvaluationDataset.from_list`` from pipeline output.

    ``responses`` / ``retrieved_contexts`` are keyed by golden sample id.
    A missing answer is scored as an empty response (and will score ~0)
    rather than silently dropping the sample and inflating the averages.
    """
    return [
        {
            "user_input": s.question,
            "response": responses.get(s.id, ""),
            "retrieved_contexts": list(retrieved_contexts.get(s.id, [])),
            "reference": s.reference,
            "reference_contexts": list(s.reference_contexts),
        }
        for s in samples
    ]


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
# Canonical short name -> accepted RAGAS result-column names (varies by version).
RAGAS_COLUMNS: dict[str, tuple[str, ...]] = {
    "faithfulness": ("faithfulness",),
    "answer_relevancy": ("answer_relevancy", "response_relevancy"),
    "context_precision": ("llm_context_precision_with_reference", "context_precision"),
    "context_recall": ("context_recall", "llm_context_recall"),
}

# What each metric needs from a row, and what it tells you when it drops.
METRIC_GUIDE: dict[str, dict[str, str]] = {
    "faithfulness": {
        "issue_term": "Faithfulness (hallucination detection)",
        "inputs": "user_input, response, retrieved_contexts",
        "drops_when": "the answer makes claims not supported by the retrieved chunks (prompt / generation problem)",
    },
    "answer_relevancy": {
        "issue_term": "Answer Relevance",
        "inputs": "user_input, response (+ embeddings)",
        "drops_when": "the answer is off-topic, incomplete, or padded (prompt / generation problem)",
    },
    "context_precision": {
        "issue_term": "Context Precision",
        "inputs": "user_input, retrieved_contexts, reference",
        "drops_when": "relevant chunks are ranked below irrelevant ones, or noise is retrieved (reranker / TOP_K problem)",
    },
    "context_recall": {
        "issue_term": "Context Recall",
        "inputs": "user_input, retrieved_contexts, reference",
        "drops_when": "chunks needed to answer are not retrieved at all (chunking / embedding / retrieval problem)",
    },
}


def build_metrics() -> list[Any]:
    """The four issue-required metrics. Pass ``llm=`` / ``embeddings=`` to ``evaluate``."""
    from ragas.metrics import (
        Faithfulness,
        LLMContextPrecisionWithReference,
        LLMContextRecall,
        ResponseRelevancy,
    )

    return [
        Faithfulness(),
        ResponseRelevancy(),  # "Answer Relevance"; needs embeddings
        LLMContextPrecisionWithReference(),
        LLMContextRecall(),
    ]


# --------------------------------------------------------------------------- #
# Scores and quality gates
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Thresholds:
    """Absolute floors. Starting values: calibrate after your first full run."""

    faithfulness: float = 0.80
    answer_relevancy: float = 0.75
    context_precision: float = 0.70
    context_recall: float = 0.70
    # Relative gate: fail if a metric falls more than this far below baseline.
    max_drop_vs_baseline: float = 0.05


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def scores_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, float]:
    """Mean per metric over per-sample result rows. NaN/None samples are skipped."""
    rows = list(rows)
    scores: dict[str, float] = {}
    for name, candidates in RAGAS_COLUMNS.items():
        column = next((c for c in candidates if any(c in r for r in rows)), None)
        if column is None:
            raise KeyError(f"No result column for {name!r}; expected one of {candidates}")
        values = [r[column] for r in rows if _is_number(r.get(column))]
        scores[name] = sum(values) / len(values) if values else float("nan")
    return scores


def nan_counts_from_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Count samples without a valid score for each metric."""
    rows = list(rows)
    counts: dict[str, int] = {}
    for name, candidates in RAGAS_COLUMNS.items():
        column = next((c for c in candidates if any(c in row for row in rows)), None)
        if column is None:
            raise KeyError(f"No result column for {name!r}; expected one of {candidates}")
        counts[name] = sum(not _is_number(row.get(column)) for row in rows)
    return counts


def check_thresholds(
    scores: Mapping[str, float],
    thresholds: Thresholds = Thresholds(),
    baseline: Mapping[str, float] | None = None,
) -> list[str]:
    """Return human-readable failures. Empty list means the quality gate passed."""
    failures: list[str] = []
    for name in RAGAS_COLUMNS:
        score = scores.get(name, float("nan"))
        floor = getattr(thresholds, name)
        if not _is_number(score):
            failures.append(f"{name}: no valid score (all samples failed to score)")
            continue
        if score < floor:
            failures.append(f"{name}: {score:.3f} is below the minimum {floor:.2f}")
        if baseline and _is_number(baseline.get(name)):
            drop = baseline[name] - score
            if drop > thresholds.max_drop_vs_baseline:
                failures.append(
                    f"{name}: dropped {drop:.3f} vs baseline {baseline[name]:.3f} "
                    f"(allowed {thresholds.max_drop_vs_baseline:.2f})"
                )
    return failures


def render_markdown_report(
    scores: Mapping[str, float],
    thresholds: Thresholds = Thresholds(),
    baseline: Mapping[str, float] | None = None,
    n_samples: int | None = None,
) -> str:
    """Markdown table suitable for a PR comment or $GITHUB_STEP_SUMMARY."""
    header = "| Metric | Score | Min | Baseline | Status |\n|---|---|---|---|---|\n"
    failures = check_thresholds(scores, thresholds, baseline)
    lines = []
    for name, guide in METRIC_GUIDE.items():
        score = scores.get(name, float("nan"))
        base = baseline.get(name) if baseline else None
        failed = any(f.startswith(f"{name}:") for f in failures)
        lines.append(
            f"| {guide['issue_term']} | {score:.3f} | {getattr(thresholds, name):.2f} | "
            f"{'n/a' if base is None else f'{base:.3f}'} | {'FAIL' if failed else 'PASS'} |"
        )
    title = "### RAGAS evaluation" + (f" ({n_samples} samples)" if n_samples else "")
    return f"{title}\n\n{header}" + "\n".join(lines) + "\n"