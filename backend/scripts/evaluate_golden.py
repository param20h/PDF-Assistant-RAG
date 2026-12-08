"""Run RAGAS against the repository's golden PDF and Q&A dataset."""
from __future__ import annotations

import argparse
import gc
import json
import logging
import math
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.evaluation.ragas_metrics import RAGAS_COLUMNS

DEFAULT_OUTPUT = Path(tempfile.gettempdir()) / "ragas-golden-evaluation" / "golden_evaluation.json"


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate the golden RAG dataset")
    parser.add_argument("--subset", action="store_true", help="Evaluate only the PR subset")
    parser.add_argument("--full", action="store_true", help="Evaluate the full golden dataset")
    parser.add_argument("--baseline", type=Path, help="Optional baseline JSON")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="JSON report path")
    parser.add_argument(
        "--markdown-output",
        type=Path,
        help="Markdown report path (defaults to --output with a .md extension)",
    )
    parser.add_argument("--limit", type=_positive_int, help="Maximum samples after other filters")
    parser.add_argument("--ids", help="Comma-separated golden sample IDs to evaluate")
    return parser.parse_args(argv)


def generate_grounded_answer(question: str, contexts: Sequence[str]) -> str:
    if not contexts:
        return "I do not have enough retrieved context to answer this question."

    from huggingface_hub import InferenceClient

    from app.config import get_settings
    from app.rag.prompts import RAG_PROMPT_TEMPLATE

    settings = get_settings()
    if not settings.HF_TOKEN:
        raise RuntimeError("HF_TOKEN is required for golden dataset evaluation")

    context_block = "\n\n".join(
        f"Context {index}:\n{context}" for index, context in enumerate(contexts, start=1)
    )
    prompt = RAG_PROMPT_TEMPLATE.format(context=context_block, question=question)
    response = InferenceClient(
        model=settings.LLM_MODEL,
        token=settings.HF_TOKEN,
        provider="auto",
    ).chat_completion(
        messages=[
            {"role": "system", "content": "You are a careful RAG evaluation assistant."},
            {"role": "user", "content": prompt},
        ],
        model=settings.LLM_MODEL,
        max_tokens=min(settings.LLM_MAX_NEW_TOKENS, 512),
        temperature=0.0,
    )
    if not response.choices:
        return ""
    return (response.choices[0].message.content or "").strip()


def preflight_huggingface(settings) -> None:
    """Check credentials and model availability before any PDFs are ingested."""
    if not settings.HF_TOKEN:
        raise RuntimeError("HF_TOKEN is required; no golden PDFs were ingested")

    from huggingface_hub import InferenceClient

    client = InferenceClient(
        model=settings.LLM_MODEL,
        token=settings.HF_TOKEN,
        provider="auto",
        timeout=30,
    )
    try:
        response = client.chat_completion(
            messages=[{"role": "user", "content": "Reply with OK."}],
            model=settings.LLM_MODEL,
            max_tokens=1,
            temperature=0.0,
        )
    except Exception as exc:
        error_response = getattr(exc, "response", None)
        status = getattr(error_response, "status_code", None) or getattr(exc, "status_code", None)
        server_message = (getattr(exc, "server_message", None) or str(exc)).lower()
        if status in (401, 403):
            reason = f"HTTP {status}: check HF_TOKEN and access to the configured model"
        elif status == 402:
            reason = (
                "HTTP 402: check Hugging Face billing, Inference Provider credits, "
                "and usage limits for the configured model"
            )
        elif status == 429:
            reason = "HTTP 429: Hugging Face rate limit exceeded"
        elif status == 404 or (
            any(term in server_message for term in ("unknown model", "model not found", "model does not exist"))
            or ("provider" in server_message and "not supported" in server_message)
        ):
            reason = f"configured model {settings.LLM_MODEL!r} or its provider is unavailable"
        elif status in (400, 422):
            reason = (
                f"HTTP {status}: request rejected; check the model ID, chat-completion support, "
                "provider availability, and model access"
            )
        elif status is not None:
            reason = f"HTTP {status}: Hugging Face could not serve the configured model"
        else:
            reason = f"request failed ({type(exc).__name__})"
        raise RuntimeError(f"Hugging Face preflight failed before PDF ingestion: {reason}") from None
    if not response.choices:
        raise RuntimeError("Hugging Face preflight returned no choices; no golden PDFs were ingested")


class _QueryTransformFallbackHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.detected = False

    def emit(self, record: logging.LogRecord) -> None:
        if "query transformation failed, using original query" in record.getMessage().lower():
            self.detected = True


def collect_golden_outputs(
    samples,
    *,
    answer_generator: Callable[[str, Sequence[str]], str] | None = None,
) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    from app.config import get_settings
    from app.rag.chunker import chunk_document
    from app.rag.graph_builder import build_graph, save_graph
    from app.rag.graph_retriever import get_entity_context
    from app.rag.retriever import retrieve
    from app.rag.vectorstore import store_chunks

    settings = get_settings()
    answer_generator = answer_generator or generate_grounded_answer
    user_id = "golden-evaluation"
    pdf_dir = BACKEND_DIR / "evaluation" / "golden_pdfs"
    responses: dict[str, str] = {}
    contexts_by_id: dict[str, list[str]] = {}
    fallback_sample_ids: list[str] = []

    source_docs = sorted({sample.source_doc for sample in samples})
    document_ids: dict[str, str] = {}

    for source_doc in source_docs:
        document_id = f"golden_{source_doc.replace('.', '_')}"
        document_ids[source_doc] = document_id
        pdf_path = pdf_dir / source_doc
        chunks = chunk_document(str(pdf_path), settings.CHUNK_SIZE, settings.CHUNK_OVERLAP)
        if not chunks:
            raise RuntimeError(f"No chunks extracted from golden PDF: {source_doc}")

        try:
            graph = build_graph(chunks)
            save_graph(graph, user_id=user_id, document_id=document_id)
        except Exception as exc:
            print(f"Warning: GraphRAG indexing failed for {source_doc}: {type(exc).__name__}", file=sys.stderr)

        store_chunks(
            chunks=chunks,
            document_id=document_id,
            filename=source_doc,
            user_id=user_id,
        )

    retriever_logger = logging.getLogger("app.rag.retriever")
    for sample in samples:
        document_id = document_ids[sample.source_doc]
        fallback_handler = _QueryTransformFallbackHandler()
        retriever_logger.addHandler(fallback_handler)
        try:
            chunks = retrieve(
                query=sample.question,
                user_id=user_id,
                document_id=document_id,
                top_k=settings.TOP_K_RETRIEVAL,
            )
        finally:
            retriever_logger.removeHandler(fallback_handler)
        if fallback_handler.detected:
            fallback_sample_ids.append(sample.id)

        contexts = [str(chunk["text"]) for chunk in chunks if chunk.get("text")]
        graph_context = get_entity_context(
            query=sample.question,
            user_id=user_id,
            document_id=document_id,
        )
        if graph_context.strip():
            contexts.append(graph_context.strip())

        contexts_by_id[sample.id] = contexts
        responses[sample.id] = answer_generator(sample.question, contexts)

    return responses, contexts_by_id, fallback_sample_ids


def run_ragas(
    rows: list[dict[str, Any]],
    *,
    evaluate_fn: Callable | None = None,
) -> tuple[dict[str, float], list[dict[str, Any]]]:
    from ragas import EvaluationDataset, evaluate

    from app.config import get_settings
    from app.evaluation.ragas_metrics import build_metrics, scores_from_rows

    settings = get_settings()
    evaluator_llm = None
    evaluator_embeddings = None
    if evaluate_fn is None:
        if not settings.HF_TOKEN:
            raise RuntimeError("HF_TOKEN is required for RAGAS evaluation")
        from langchain_huggingface import HuggingFaceEmbeddings, HuggingFaceEndpoint
        from ragas.llms import LangchainLLMWrapper

        evaluator_llm = LangchainLLMWrapper(
            HuggingFaceEndpoint(
                repo_id=settings.LLM_MODEL,
                provider="auto",
                huggingfacehub_api_token=settings.HF_TOKEN,
                max_new_tokens=512,
                temperature=0.0,
                timeout=300,
            )
        )
        evaluator_embeddings = HuggingFaceEmbeddings(
            model_name=settings.EMBEDDING_MODEL,
            model_kwargs={"device": "cpu"},
            encode_kwargs={"normalize_embeddings": True},
        )
        evaluate_fn = evaluate

    dataset = EvaluationDataset.from_list(rows)
    result = evaluate_fn(
        dataset=dataset,
        metrics=build_metrics(),
        llm=evaluator_llm,
        embeddings=evaluator_embeddings,
    )
    result_rows = result.to_pandas().to_dict("records")
    return scores_from_rows(result_rows), result_rows


def load_baseline(path: Path | None) -> dict[str, float] | None:
    if path is None:
        return None
    if not path.is_file():
        raise FileNotFoundError(f"Baseline file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    score_payload = raw.get("scores", raw)
    return {
        name: float(score_payload[name])
        for name in RAGAS_COLUMNS
        if score_payload.get(name) is not None
    }


def _finite_or_none(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _sample_score_rows(samples, result_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    scored: list[dict[str, Any]] = []
    for sample, row in zip(samples, result_rows):
        sample_scores: dict[str, Any] = {"id": sample.id}
        for metric, columns in RAGAS_COLUMNS.items():
            column = next((name for name in columns if name in row), None)
            sample_scores[metric] = _finite_or_none(row.get(column)) if column else None
        scored.append(sample_scores)
    return scored


def _render_report(
    scores: Mapping[str, float],
    thresholds,
    baseline: Mapping[str, float] | None,
    sample_count: int,
    nan_counts: Mapping[str, int],
    metadata: Mapping[str, Any],
    fallback_sample_ids: Sequence[str],
    failures: Sequence[str],
) -> str:
    from app.evaluation.ragas_metrics import render_markdown_report

    report = render_markdown_report(scores, thresholds, baseline, sample_count)
    report += "\n### Run details\n\n"
    for key, value in metadata.items():
        report += f"- **{key.replace('_', ' ').title()}:** {value}\n"
    report += "\n### Samples without a valid metric score\n\n"
    report += "| Metric | Samples |\n|---|---:|\n"
    for name, count in nan_counts.items():
        report += f"| {name} | {count} |\n"
    report += "\n### Query transformation\n\n"
    if fallback_sample_ids:
        report += (
            "WARNING: transformation fallback was logged for: "
            + ", ".join(fallback_sample_ids)
            + ". Detection depends on the retriever's warning log.\n"
        )
    else:
        report += (
            "No fallback warning was observed. Detection depends on the retriever's "
            "warning log; an unlogged fallback cannot be detected.\n"
        )
    report += "\n### Quality gate\n\n"
    report += "\n".join(f"- {failure}" for failure in failures) if failures else "All configured gates passed."
    report += "\n"
    return report


def _cleanup_chroma(original_settings) -> None:
    vectorstore_module = sys.modules.get("app.rag.vectorstore")
    client = None
    try:
        if vectorstore_module is not None:
            client = getattr(vectorstore_module, "_chroma_client", None)
            vectorstore_module._chroma_client = None
            vectorstore_module.settings = original_settings
            if client is not None:
                client.clear_system_cache()
    finally:
        del client
        gc.collect()


def main(
    argv: Sequence[str] | None = None,
    *,
    preflight_fn: Callable | None = None,
    evaluate_fn: Callable | None = None,
) -> int:
    args = parse_args(argv)
    if args.subset and args.full:
        raise ValueError("Use --subset or --full, not both")
    if not args.subset and not args.full:
        args.subset = True

    from app.config import get_settings
    from app.evaluation.ragas_metrics import (
        Thresholds,
        check_thresholds,
        load_golden_dataset,
        nan_counts_from_rows,
        to_ragas_rows,
        validate_golden_dataset,
    )

    original_settings = get_settings()
    previous_environment = {
        key: os.environ.get(key)
        for key in ("SECRET_KEY", "DEBUG", "CHROMA_PERSIST_DIR", "GRAPH_PERSIST_DIR", "UPLOAD_DIR")
    }

    with tempfile.TemporaryDirectory(prefix="ragas-golden-", ignore_cleanup_errors=True) as temp_dir:
        temp_path = Path(temp_dir)
        os.environ["SECRET_KEY"] = "local-golden-evaluation-secret"
        os.environ["DEBUG"] = "false"
        os.environ["CHROMA_PERSIST_DIR"] = str(temp_path / "chroma")
        os.environ["GRAPH_PERSIST_DIR"] = str(temp_path / "graphs")
        os.environ["UPLOAD_DIR"] = str(temp_path / "uploads")
        get_settings.cache_clear()
        settings = get_settings()

        try:
            samples = load_golden_dataset(subset_only=args.subset)
            if args.ids:
                requested_ids = [sample_id.strip() for sample_id in args.ids.split(",") if sample_id.strip()]
                if not requested_ids:
                    raise ValueError("--ids must contain at least one sample ID")
                available_ids = {sample.id for sample in samples}
                unknown_ids = sorted(set(requested_ids) - available_ids)
                if unknown_ids:
                    raise ValueError(f"Unknown sample IDs for the selected dataset: {', '.join(unknown_ids)}")
                requested_ids = set(requested_ids)
                samples = [sample for sample in samples if sample.id in requested_ids]
            if args.limit is not None:
                samples = samples[: args.limit]
            if not samples:
                raise ValueError("No golden samples selected")

            problems = validate_golden_dataset(samples)
            if problems:
                raise ValueError("Invalid golden dataset:\n" + "\n".join(problems))

            (preflight_fn or preflight_huggingface)(settings)
            responses, contexts, fallback_sample_ids = collect_golden_outputs(samples)
            rows = to_ragas_rows(samples, responses, contexts)
            scores, result_rows = run_ragas(rows, evaluate_fn=evaluate_fn)
            nan_counts = nan_counts_from_rows(result_rows)
            baseline = load_baseline(args.baseline)
            thresholds = Thresholds()
            failures = check_thresholds(scores, thresholds, baseline)

            metadata = {
                "judge_model": settings.LLM_MODEL,
                "dataset_row_count": len(samples),
                "chunk_size": settings.CHUNK_SIZE,
                "top_k": settings.TOP_K_RETRIEVAL,
                "reranker": settings.RERANKER_MODEL,
                "embedding_model": settings.EMBEDDING_MODEL,
                "chromadb_version": __import__("chromadb").__version__,
            }
            if fallback_sample_ids:
                print(
                    "WARNING: query transformation fell back to the original query for "
                    + ", ".join(fallback_sample_ids),
                    file=sys.stderr,
                )

            payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "dataset": "golden_dataset.jsonl",
                "subset": args.subset,
                "question_count": len(samples),
                "metadata": metadata,
                "scores": {name: _finite_or_none(score) for name, score in scores.items()},
                "nan_counts": nan_counts,
                "sample_scores": _sample_score_rows(samples, result_rows),
                "query_transform_fallback_sample_ids": fallback_sample_ids,
                "failures": failures,
                "thresholds": {
                    name: getattr(thresholds, name)
                    for name in (*RAGAS_COLUMNS.keys(), "max_drop_vs_baseline")
                },
                "baseline": baseline,
            }
            markdown = _render_report(
                scores,
                thresholds,
                baseline,
                len(samples),
                nan_counts,
                metadata,
                fallback_sample_ids,
                failures,
            )

            markdown_output = args.markdown_output or args.output.with_suffix(".md")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            markdown_output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
            markdown_output.write_text(markdown, encoding="utf-8")
            print(markdown)
            print(f"Wrote RAGAS JSON report to {args.output}")
            print(f"Wrote RAGAS Markdown report to {markdown_output}")

            return 1 if failures else 0
        finally:
            try:
                _cleanup_chroma(original_settings)
            finally:
                for key, value in previous_environment.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                get_settings.cache_clear()


if __name__ == "__main__":
    raise SystemExit(main())
