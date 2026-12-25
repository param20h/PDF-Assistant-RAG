import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock


def test_store_chunks_deletes_old_chunks(monkeypatch):
    """
    Test that store_chunks cleans up old chunks for the specific document and user
    before embedding and saving the new chunks.
    """
    # Keep track of fake module from sys.modules
    fake_module = sys.modules.get("app.rag.vectorstore")

    # Temporarily remove fake_module to import the real module
    if fake_module:
        del sys.modules["app.rag.vectorstore"]

    try:
        # Import the real module
        import app.rag.vectorstore as real_vectorstore

        # Mock the ChromaDB client and collection
        mock_client = MagicMock()
        mock_collection = MagicMock()
        mock_client.get_or_create_collection.return_value = mock_collection
        mock_client.get_collection.return_value = mock_collection

        # Simulate existing chunks in ChromaDB
        mock_collection.get.return_value = {"ids": ["doc_123_0", "doc_123_1"]}

        monkeypatch.setattr(real_vectorstore, "get_chroma_client", lambda: mock_client)

        # Mock embedding model on the app.rag.embeddings module directly
        import app.rag.embeddings as embeddings_module
        mock_embeddings = MagicMock()
        mock_embeddings.embed_documents.return_value = [[0.1] * 384]
        monkeypatch.setattr(
            embeddings_module,
            "get_embedding_model",
            lambda: mock_embeddings,
        )

        # Mock BM25 actions to avoid I/O or extra imports
        monkeypatch.setattr("app.rag.bm25.store_bm25_index", lambda *args, **kwargs: None)
        monkeypatch.setattr("app.rag.bm25.delete_bm25_index", lambda *args, **kwargs: None)

        # Execute store_chunks
        chunks = [{"text": "Hello world", "page": 1, "chunk_index": 0}]
        real_vectorstore.store_chunks(
            chunks=chunks,
            document_id="doc_123",
            filename="test.pdf",
            user_id="user_123",
        )

        # Assertions
        # 1. It should check for existing chunks using correct metadata filters
        mock_collection.get.assert_called_once_with(
            where={"document_id": {"$eq": "doc_123"}},
            include=[],
        )
        # 2. It should delete those chunks by ID
        mock_collection.delete.assert_called_once_with(ids=["doc_123_0", "doc_123_1"])
        # 3. It should add the new chunks to the collection
        mock_collection.add.assert_called_once()

    finally:
        # Restore the fake module
        if fake_module:
            sys.modules["app.rag.vectorstore"] = fake_module


def test_query_chunks_only_requests_valid_include_fields(monkeypatch):
    """ChromaDB raises ValueError for unknown include values, which breaks every document search."""
    # conftest.py replaces app.rag.vectorstore with a fake, so load the real file directly
    path = Path(__file__).resolve().parents[1] / "app" / "rag" / "vectorstore.py"
    spec = importlib.util.spec_from_file_location("real_vectorstore", path)
    real_vectorstore = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real_vectorstore)

    valid_fields = {"documents", "embeddings", "metadatas", "distances", "uris", "data"}

    def strict_query(include, **_kwargs):
        invalid = set(include) - valid_fields
        if invalid:
            raise ValueError(f"Invalid include values: {invalid}")
        return {
            "ids": [["doc_123_0"]],
            "documents": [["Hello world"]],
            "metadatas": [[{"filename": "test.pdf", "document_id": "doc_123", "page": 2}]],
            "distances": [[0.25]],
        }

    mock_client = MagicMock()
    mock_client.get_collection.return_value.query.side_effect = strict_query
    monkeypatch.setattr(real_vectorstore, "get_chroma_client", lambda: mock_client)

    chunks = real_vectorstore.query_chunks([0.1], user_id="user_123", document_id="doc_123")

    assert len(chunks) == 1
    assert chunks[0]["id"] == "doc_123_0"
    assert chunks[0]["text"] == "Hello world"
    assert chunks[0]["page"] == 2
    assert chunks[0]["score"] == 0.75
