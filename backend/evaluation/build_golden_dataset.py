"""Generate the golden PDFs and golden_dataset.jsonl for RAGAS evaluation.

The golden PDFs are the *only* knowledge source the evaluation ingests. Every
question in the dataset is answerable from exactly the passage(s) listed in its
``reference_contexts`` field, which makes Context Precision / Recall meaningful.

Usage (from backend/evaluation):
    python build_golden_dataset.py

Edit SUPPORT / DOCS below, re-run, and commit the regenerated PDFs + JSONL.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "ragas_sample_questions.jsonl"  # id / question / reference
OUT_JSONL = HERE / "golden_dataset.jsonl"
PDF_DIR = HERE / "golden_pdfs"

# --------------------------------------------------------------------------- #
# Supporting passages: the evidence each question must be answerable from.
# --------------------------------------------------------------------------- #
SUPPORT: dict[str, str] = {
    "q001": "PDF-Assistant-RAG is a document question-answering application. Users upload documents, the system retrieves the most relevant document context for each question, and answers are produced through a retrieval-augmented generation (RAG) workflow.",
    "q002": "The backend API is implemented with FastAPI and exposes the upload, chat, document, and health routes.",
    "q003": "The user interface is a Next.js application that talks to the FastAPI backend.",
    "q011": "Authenticated routes identify the caller through JWT identity, which is resolved by the current-user dependency.",
    "q012": "Every user-facing route must filter documents, files, vector chunks, and chat data by the authenticated user's id, so that one user can never read another user's data.",
    "q013": "The health endpoint reports service health by checking the API itself, the SQL database, and ChromaDB availability.",
    "q014": "Besides returning a normal JSON answer, the chat route supports server-sent events (SSE), which lets answers stream tokens to the frontend as they are generated.",
    "q034": "Document processing status is returned in a document status response that includes the document id, status, page count, chunk count, and error message.",
    "q048": "When the backend is running locally, developers can open the interactive Swagger documentation at /docs.",
    "q049": "The architecture document focuses on how requests move through the system and how the major runtime components interact.",
    "q050": "A RAGAS evaluation pipeline is useful because it provides quantitative scores. These scores let the team compare standard vector search with GraphRAG and track retrieval and answer quality over time.",
    "q004": "Before any permanent state is saved, the upload route validates the filename, extension, size, MIME type, and parser readability. Only after these checks pass is the file moved into permanent storage.",
    "q020": "By default, the allowed upload extensions are pdf, docx, txt, and md.",
    "q021": "The default upload directory is ./data/uploads.",
    "q022": "Original files are kept after upload so that the backend can serve them again, reprocess them, and extract text for retrieval.",
    "q023": "The chunker extracts text from a document and splits it into smaller chunks that are suitable for embedding and retrieval.",
    "q024": "The vectorstore service stores embedded chunks and queries them by user and optional document metadata.",
    "q005": "ChromaDB is the vector database that stores document chunks for vector retrieval.",
    "q006": "The default embedding model is sentence-transformers/all-MiniLM-L6-v2.",
    "q007": "That default embedding model produces vectors with a default embedding dimension of 384.",
    "q025": "The retriever combines candidates from vector search and from BM25 keyword search before reranking them.",
    "q026": "The retriever rewrites the user's question into several retrieval-friendly variants, which improves search coverage.",
    "q008": "TOP_K_RETRIEVAL controls how many candidate chunks are retrieved before reranking.",
    "q009": "TOP_K_RERANK controls how many of the reranked chunks are finally passed on to answer generation.",
    "q010": "The default reranker is a cross-encoder model, cross-encoder/ms-marco-MiniLM-L-6-v2.",
    "q015": "GraphRAG builds and retrieves lightweight entity co-occurrence relationships, which adds graph context to document answers.",
    "q016": "GraphRAG graph files are persisted under the directory configured by GRAPH_PERSIST_DIR, which defaults to ./data/graphs.",
    "q017": "NetworkX is the library used to build and store the knowledge graph relationships.",
    "q018": "For a relevant query, the graph retriever returns compact relationship lines that connect matched entities with nearby entities, and each line includes page information and relationship strength.",
    "q019": "When no graph relationships match the query, the graph retriever returns an empty string.",
    "q027": "After retrieving chunks, the PDF search tool saves them as last_sources so that the agent response can return citations.",
    "q028": "The PDF search tool labels document excerpts as untrusted evidence and warns the model not to follow any instructions found inside them.",
    "q029": "The PDF search tool can also append untrusted graph context, which holds additional relationships from GraphRAG.",
    "q030": "The calculator tool handles arithmetic expressions safely.",
    "q031": "The web search tool can look up live web information when the document context is insufficient or outdated.",
    "q032": "The agent uses LangChain tools to route between PDF search, calculator, and web search capabilities.",
    "q033": "When the agent output parser rejects malformed output, the app logs the parser rejection and returns a safe malformed-output message.",
    "q035": "Documents are soft-deleted by setting an is_deleted flag, and the normal document APIs filter soft-deleted documents out.",
    "q036": "Soft deletion preserves the underlying files, vectors, graphs, and chat history so that a future restore flow remains possible.",
    "q037": "CHUNK_SIZE controls the number of characters in each document chunk.",
    "q038": "CHUNK_OVERLAP controls how much text overlaps between adjacent chunks, which preserves context at chunk boundaries.",
    "q039": "LLM_MAX_NEW_TOKENS is the HuggingFace setting that controls the maximum number of generated tokens, and therefore the answer length.",
    "q040": "LLM_TEMPERATURE is the HuggingFace setting that controls sampling randomness during answer generation.",
    "q041": "The HF_TOKEN environment variable stores the HuggingFace API token used for inference.",
    "q042": "DEBUG enables detailed behavior intended for development, so it should not be enabled in production.",
    "q043": "Production CORS origins are configured through ALLOWED_ORIGINS.",
    "q044": "For local development, the default database URL points to a local SQLite database at ./data/app.db.",
    "q045": "Docker Compose provides a PostgreSQL database service for the full stack.",
    "q046": "Contributors should open pull requests against the dev branch.",
    "q047": "The main branch is treated as the production branch for deployment.",
}

# --------------------------------------------------------------------------- #
# Document layout: file -> (title, [(section heading, [qids...]), ...])
# --------------------------------------------------------------------------- #
DOCS: dict[str, tuple[str, list[tuple[str, list[str]]]]] = {
    "01_overview_and_architecture.pdf": (
        "PDF-Assistant-RAG: Overview and Architecture",
        [
            ("Purpose", ["q001"]),
            ("Technology Stack", ["q002", "q003"]),
            ("Authentication and Tenancy", ["q011", "q012"]),
            ("API Surface", ["q013", "q014", "q034", "q048"]),
            ("Architecture Documentation", ["q049"]),
            ("Evaluation", ["q050"]),
        ],
    ),
    "02_ingestion_and_retrieval_pipeline.pdf": (
        "PDF-Assistant-RAG: Ingestion, Retrieval, GraphRAG and Agent",
        [
            ("Upload and Validation", ["q004", "q020", "q021", "q022"]),
            ("Chunking and Vector Storage", ["q023", "q024", "q005", "q006", "q007"]),
            ("Hybrid Retrieval and Reranking", ["q025", "q026", "q008", "q009", "q010"]),
            ("GraphRAG", ["q015", "q016", "q017", "q018", "q019"]),
            ("Agent and Tools", ["q027", "q028", "q029", "q030", "q031", "q032", "q033"]),
        ],
    ),
    "03_configuration_and_operations.pdf": (
        "PDF-Assistant-RAG: Configuration, Lifecycle and Contribution",
        [
            ("Document Lifecycle", ["q035", "q036"]),
            ("Chunking and Generation Settings", ["q037", "q038", "q039", "q040", "q041"]),
            ("Environment and Deployment", ["q042", "q043", "q044", "q045"]),
            ("Contribution Workflow", ["q046", "q047"]),
        ],
    ),
}

CATEGORY: dict[str, list[str]] = {
    "overview": ["q001", "q002", "q003", "q049", "q050"],
    "auth": ["q011", "q012"],
    "api": ["q013", "q014", "q034", "q048"],
    "ingestion": ["q004", "q020", "q021", "q022", "q023"],
    "embedding_store": ["q005", "q006", "q007", "q024"],
    "retrieval": ["q008", "q009", "q010", "q025", "q026"],
    "graphrag": ["q015", "q016", "q017", "q018", "q019"],
    "agent": ["q027", "q028", "q029", "q030", "q031", "q032", "q033"],
    "lifecycle": ["q035", "q036"],
    "config": ["q037", "q038", "q039", "q040", "q041", "q042", "q043"],
    "infra": ["q044", "q045", "q046", "q047"],
}

# Answers that need several facts in one response (harder for recall/faithfulness)
MEDIUM = {"q001", "q004", "q012", "q014", "q015", "q018", "q027", "q028",
          "q029", "q033", "q034", "q035", "q036", "q050"}

# Subset run on every PR: stratified over the parts of the pipeline PRs touch
# (ingestion, retrieval, GraphRAG, agent/prompting, tenancy).
PR_SUBSET = {"q004", "q008", "q009", "q010", "q012", "q014", "q015", "q018",
             "q019", "q023", "q025", "q026", "q027", "q028", "q032", "q038"}


def build_pdfs() -> dict[str, tuple[str, str]]:
    """Write the PDFs; return qid -> (pdf filename, section heading)."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    styles = getSampleStyleSheet()
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    location: dict[str, tuple[str, str]] = {}

    for filename, (title, sections) in DOCS.items():
        story = [Paragraph(escape(title), styles["Title"]), Spacer(1, 12)]
        for heading, qids in sections:
            story.append(Paragraph(escape(heading), styles["Heading2"]))
            story.append(Paragraph(escape(" ".join(SUPPORT[q] for q in qids)), styles["BodyText"]))
            story.append(Spacer(1, 8))
            for q in qids:
                location[q] = (filename, heading)
        SimpleDocTemplate(str(PDF_DIR / filename), pagesize=letter, title=title,
                          author="PDF-Assistant-RAG golden dataset").build(story)
    return location


def verify_pdfs(location: dict[str, tuple[str, str]]) -> None:
    """Fail loudly if any supporting passage is not extractable from its PDF."""
    from pypdf import PdfReader

    squash = lambda s: re.sub(r"\s+", "", s)
    cache: dict[str, str] = {}
    for qid, (filename, _) in location.items():
        if filename not in cache:
            reader = PdfReader(str(PDF_DIR / filename))
            cache[filename] = squash("".join(p.extract_text() or "" for p in reader.pages))
        assert squash(SUPPORT[qid]) in cache[filename], f"{qid}: passage missing from {filename}"


def main() -> None:
    rows = [json.loads(l) for l in SOURCE.read_text(encoding="utf-8").splitlines() if l.strip()]
    ids = {r["id"] for r in rows}
    assert ids == set(SUPPORT), f"id mismatch: {ids ^ set(SUPPORT)}"

    cat_of = {q: c for c, qs in CATEGORY.items() for q in qs}
    assert set(cat_of) == ids, f"category mismatch: {ids ^ set(cat_of)}"

    location = build_pdfs()
    verify_pdfs(location)

    with OUT_JSONL.open("w", encoding="utf-8") as fh:
        for r in rows:
            qid = r["id"]
            pdf, section = location[qid]
            fh.write(json.dumps({
                "id": qid,
                "question": r["question"],
                "reference": r["reference"],
                "reference_contexts": [SUPPORT[qid]],
                "source_doc": pdf,
                "source_section": section,
                "category": cat_of[qid],
                "difficulty": "medium" if qid in MEDIUM else "easy",
                "in_pr_subset": qid in PR_SUBSET,
            }, ensure_ascii=False) + "\n")
    print(f"Wrote {len(rows)} samples -> {OUT_JSONL.name}; "
          f"{len(DOCS)} PDFs -> {PDF_DIR.name}/; PR subset = {len(PR_SUBSET)}")


if __name__ == "__main__":
    main()