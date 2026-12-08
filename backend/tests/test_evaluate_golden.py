"""Offline tests for the golden evaluation runner."""
import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

import scripts.evaluate_golden as runner
from app.evaluation.ragas_metrics import load_golden_dataset, to_ragas_rows


def _patch_pipeline(monkeypatch, answer="generated marker"):
    import app.rag.chunker as chunker
    import app.rag.graph_builder as graph_builder
    import app.rag.graph_retriever as graph_retriever
    import app.rag.retriever as retriever
    import app.rag.vectorstore as vectorstore

    monkeypatch.setattr(
        chunker,
        "chunk_document",
        lambda *args, **kwargs: [{"text": "fake source chunk", "page": 1, "chunk_index": 0}],
    )
    monkeypatch.setattr(graph_builder, "build_graph", lambda chunks: {})
    monkeypatch.setattr(graph_builder, "save_graph", lambda *args, **kwargs: None)
    monkeypatch.setattr(graph_retriever, "get_entity_context", lambda **kwargs: "")
    monkeypatch.setattr(retriever, "retrieve", lambda **kwargs: [{"text": "fake retrieved context"}])
    monkeypatch.setattr(vectorstore, "store_chunks", lambda **kwargs: 1)
    monkeypatch.setattr(runner, "generate_grounded_answer", lambda question, contexts: answer)


def _fake_evaluator(monkeypatch, captured_rows, score_overrides=None):
    import app.evaluation.ragas_metrics as metrics

    monkeypatch.setattr(metrics, "build_metrics", lambda: ["fake metrics"])
    score_values = {
        "faithfulness": 0.9,
        "answer_relevancy": 0.9,
        "llm_context_precision_with_reference": 0.9,
        "context_recall": 0.9,
        **(score_overrides or {}),
    }

    class FakeDataset:
        def __init__(self, rows):
            self.rows = rows

        @classmethod
        def from_list(cls, rows):
            return cls(rows)

        def to_list(self):
            return self.rows

    def evaluate(**kwargs):
        dataset = kwargs["dataset"]
        rows = dataset.to_list()
        captured_rows.extend(rows)

        class FakeResult:
            def to_pandas(self):
                return self

            def to_dict(self, orient):
                assert orient == "records"
                return [dict(score_values) for _ in rows]

        return FakeResult()

    ragas = ModuleType("ragas")
    ragas.EvaluationDataset = FakeDataset
    ragas.evaluate = evaluate
    monkeypatch.setitem(sys.modules, "ragas", ragas)
    return evaluate


def _run(
    monkeypatch,
    tmp_path,
    args,
    *,
    score_overrides=None,
    answer="generated marker",
    captured_rows=None,
):
    captured_rows = captured_rows if captured_rows is not None else []
    _patch_pipeline(monkeypatch, answer=answer)
    evaluate = _fake_evaluator(monkeypatch, captured_rows, score_overrides)
    output = tmp_path / "report.json"
    markdown = tmp_path / "report.md"
    exit_code = runner.main(
        [*args, "--output", str(output), "--markdown-output", str(markdown)],
        preflight_fn=lambda settings: None,
        evaluate_fn=evaluate,
    )
    return exit_code, output, markdown, captured_rows


def test_runner_writes_json_markdown_and_sends_generated_answer_to_ragas(monkeypatch, tmp_path):
    exit_code, output, markdown, rows = _run(monkeypatch, tmp_path, ["--ids", "q004"])

    assert exit_code == 0
    assert output.is_file()
    assert markdown.is_file()
    assert "Faithfulness" in markdown.read_text(encoding="utf-8")
    assert rows[0]["response"] == "generated marker"
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["metadata"]["dataset_row_count"] == 1
    assert report["nan_counts"] == {
        "faithfulness": 0,
        "answer_relevancy": 0,
        "context_precision": 0,
        "context_recall": 0,
    }


def test_runner_returns_nonzero_when_metric_is_below_threshold(monkeypatch, tmp_path):
    exit_code, output, _, _ = _run(
        monkeypatch,
        tmp_path,
        ["--ids", "q004"],
        score_overrides={"faithfulness": 0.2},
    )

    assert exit_code == 1
    assert any("faithfulness" in failure for failure in json.loads(output.read_text())["failures"])


def test_nan_only_metric_fails_and_is_counted(monkeypatch, tmp_path):
    exit_code, output, _, _ = _run(
        monkeypatch,
        tmp_path,
        ["--ids", "q004"],
        score_overrides={"faithfulness": float("nan")},
    )

    report = json.loads(output.read_text())
    assert exit_code == 1
    assert report["scores"]["faithfulness"] is None
    assert report["nan_counts"]["faithfulness"] == 1
    assert any("no valid score" in failure for failure in report["failures"])


def test_ids_and_limit_filter_after_full_selection(monkeypatch, tmp_path):
    _, _, _, rows = _run(
        monkeypatch,
        tmp_path,
        ["--full", "--ids", "q004,q008", "--limit", "1"],
    )

    assert len(rows) == 1
    assert rows[0]["user_input"] == load_golden_dataset(ids=["q004"])[0].question


def test_missing_answers_are_empty_responses():
    sample = load_golden_dataset(ids=["q004"])[0]
    rows = to_ragas_rows([sample], {}, {})

    assert rows[0]["response"] == ""
    assert rows[0]["retrieved_contexts"] == []


def test_limit_must_be_positive():
    with pytest.raises(SystemExit):
        runner.parse_args(["--limit", "0"])


def test_preflight_reports_http_status_without_exposing_credentials(monkeypatch):
    import huggingface_hub

    class FakeError(Exception):
        response = SimpleNamespace(status_code=400)

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def chat_completion(self, **kwargs):
            raise FakeError()

    monkeypatch.setattr(huggingface_hub, "InferenceClient", FakeClient)
    settings = SimpleNamespace(HF_TOKEN="test-only-credential", LLM_MODEL="test/model")

    with pytest.raises(RuntimeError, match="HTTP 400") as error:
        runner.preflight_huggingface(settings)

    assert "test-only-credential" not in str(error.value)
    assert "before PDF ingestion" in str(error.value)


def test_preflight_explains_hugging_face_payment_required(monkeypatch):
    import huggingface_hub

    class FakeError(Exception):
        response = SimpleNamespace(status_code=402)

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def chat_completion(self, **kwargs):
            raise FakeError()

    monkeypatch.setattr(huggingface_hub, "InferenceClient", FakeClient)
    settings = SimpleNamespace(HF_TOKEN="test-only-credential", LLM_MODEL="test/model")

    with pytest.raises(RuntimeError, match="HTTP 402") as error:
        runner.preflight_huggingface(settings)

    assert "billing" in str(error.value)
    assert "credits" in str(error.value)
