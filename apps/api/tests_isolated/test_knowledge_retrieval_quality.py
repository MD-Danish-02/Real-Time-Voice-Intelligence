import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest

from app.models.enums import KnowledgeStatus
from app.services import knowledge_service as knowledge


class _Mappings:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return _Mappings(self.rows)

    def scalar_one(self):
        return self.rows


class _ReadOnlySession:
    def __init__(self, tenant_id, rows, *, processed_zero_chunk_count=0):
        self.tenant_id = str(tenant_id)
        self.rows = rows
        self.processed_zero_chunk_count = processed_zero_chunk_count
        self.statement = ""
        self.params = {}
        self.zero_chunk_check_performed = False

    async def execute(self, statement, params=None):
        self.statement = str(statement)
        self.params = params or {}
        if "count(" in self.statement.lower():
            self.zero_chunk_check_performed = True
            assert "knowledge_documents" in self.statement
            return _Result(self.processed_zero_chunk_count)
        assert "kc.tenant_id = :tenant_id" in self.statement
        assert "kd.tenant_id = :tenant_id" in self.statement
        assert "kd.status = :processed_status" in self.statement
        return _Result([
            row for row in self.rows
            if row["chunk_tenant_id"] == self.tenant_id
            and row["document_tenant_id"] == self.tenant_id
            and row["status"] == KnowledgeStatus.PROCESSED.value
        ])


def _row(tenant_id, content, *, source_type="document", source_id="source-1", source_url=None, metadata=None):
    return {
        "chunk_tenant_id": str(tenant_id),
        "document_tenant_id": str(tenant_id),
        "status": KnowledgeStatus.PROCESSED.value,
        "content": content,
        "metadata_json": metadata,
        "document_id": source_id,
        "title": f"{source_type} title",
        "source_type": source_type,
        "source_url": source_url,
        "semantic_similarity": 0.95,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "content"),
    [
        ("What services do you offer?", "We provide cloud migration solutions."),
        ("What help can customers get, and when?", "Customer support is available on weekdays."),
        ("आपकी कंपनी कौन सी सेवाएँ देती है?", "Company services include cloud migration."),
        ("aap log kya services dete ho?", "We provide cloud migration solutions."),
        ("Cloud migration ka solution hai kya?", "Cloud migration and related solutions are offered."),
    ],
)
async def test_relevant_english_hindi_roman_hindi_and_hinglish_retrieve(query, content, monkeypatch):
    tenant_id = uuid4()
    monkeypatch.setattr(knowledge, "embed_text", lambda _query: [0.0] * 384)
    session = _ReadOnlySession(tenant_id, [_row(tenant_id, content)])

    result = await knowledge.search_knowledge(session, tenant_id, query)

    assert len(result) == 1
    assert result[0]["score"] >= 0.35
    assert result[0]["semantic_score"] == 0.95


@pytest.mark.asyncio
async def test_unrelated_query_does_not_pass_on_generic_help_term(monkeypatch):
    tenant_id = uuid4()
    monkeypatch.setattr(knowledge, "embed_text", lambda _query: [0.0] * 384)
    session = _ReadOnlySession(
        tenant_id,
        [_row(tenant_id, "We provide cloud migration and customer support.")],
    )

    result = await knowledge.search_knowledge(session, tenant_id, "Can you provide Mars cloud migration?")

    assert result == []


@pytest.mark.asyncio
async def test_processed_zero_chunk_documents_are_reported_but_never_retrieved(monkeypatch):
    tenant_id = uuid4()
    monkeypatch.setattr(knowledge, "embed_text", lambda _query: [0.0] * 384)
    session = _ReadOnlySession(
        tenant_id,
        [],
        processed_zero_chunk_count=1,
    )

    result = await knowledge.search_knowledge(session, tenant_id, "What services are available?")

    assert result == []
    assert session.zero_chunk_check_performed
    assert "kd.status = :processed_status" in session.statement or session.zero_chunk_check_performed


@pytest.mark.asyncio
async def test_empty_source_ingestion_is_marked_failed_instead_of_processed():
    from types import SimpleNamespace

    class _IngestionSession:
        async def commit(self):
            return None
        async def refresh(self, _document):
            return None
        async def execute(self, *_args, **_kwargs):
            return None
        def add(self, _chunk):
            raise AssertionError("empty text must not create chunks")

    document = SimpleNamespace(id=uuid4(), status="pending", chunk_count=0, error=None)
    result = await knowledge.ingest_document(_IngestionSession(), uuid4(), document, " \n \t ")

    assert result.status == KnowledgeStatus.FAILED.value
    assert result.chunk_count == 0
    assert "No searchable text" in result.error


@pytest.mark.asyncio
async def test_processed_tenant_chunks_from_all_source_categories_keep_provenance(monkeypatch):
    tenant_id = uuid4()
    monkeypatch.setattr(knowledge, "embed_text", lambda _query: [0.0] * 384)
    source_types = ("document", "website", "faq", "product", "custom_text")
    rows = [
        _row(
            tenant_id,
            "Cloud service details and migration support.",
            source_type=source_type,
            source_id=f"{source_type}-id",
            source_url="https://example.test/path?access_token=private#section" if source_type == "website" else None,
            metadata='{"page": 2, "section": "Overview"}',
        )
        for source_type in source_types
    ]
    session = _ReadOnlySession(tenant_id, rows)

    result = await knowledge.search_knowledge(session, tenant_id, "cloud migration service support", top_k=5)

    assert {item["source_type"] for item in result} == set(source_types)
    website = next(item for item in result if item["source_type"] == "website")
    assert website["source_url"] == "https://example.test/path"
    assert website["source_metadata"] == {"page": 2, "section": "Overview"}
    assert all(item["document_id"] for item in result)


def test_hash_embedding_space_and_existing_threshold_are_unchanged():
    vector = knowledge._local_hash_embedding("same existing embedding path")
    assert len(vector) == 384
    assert sum(value * value for value in vector) == pytest.approx(1.0)
    assert knowledge.search_knowledge.__kwdefaults__["similarity_threshold"] == 0.35


def test_short_follow_up_uses_recent_turns_without_rewriting_call_history():
    messages = [
        {"role": "system", "content": "system instructions"},
        {"role": "user", "content": "What services do you offer?"},
        {"role": "assistant", "content": "We offer cloud migration and support."},
        {"role": "user", "content": "How much does it cost?"},
    ]
    before = [dict(message) for message in messages]

    contextual_query = knowledge.build_contextual_retrieval_query(messages)

    assert "cloud migration" in contextual_query
    assert "How much does it cost?" in contextual_query
    assert messages == before
    roman_follow_up = knowledge.build_contextual_retrieval_query([
        {"role": "system", "content": "x"},
        {"role": "user", "content": "What services do you offer?"},
        {"role": "assistant", "content": "We offer cloud migration and support."},
        {"role": "user", "content": "Uske baare mein aur bataiye."},
    ])
    assert "cloud migration" in roman_follow_up
    assert "Uske baare mein aur bataiye." in roman_follow_up
    assert knowledge.should_skip_knowledge_retrieval("Hello!")
    assert not knowledge.should_skip_knowledge_retrieval("Hello, what services do you offer?")
    assert knowledge.build_contextual_retrieval_query([
        {"role": "system", "content": "x"}, {"role": "user", "content": "Namaste"}
    ]) == "Namaste"


def test_read_only_diagnostic_resolves_repository_and_container_layouts():
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "diagnose_knowledge_retrieval.py"
    spec = importlib.util.spec_from_file_location("kb_diagnostic_path_test", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    repository_api = Path("C:/voxai/apps/api")
    repo_script = Path("C:/voxai/scripts/diagnose_knowledge_retrieval.py")
    assert module.resolve_api_root(
        repo_script,
        file_exists=lambda path: path == repository_api / "app/api/v1/plivo.py",
    ) == repository_api

    image_root = Path("C:/app")
    image_script = image_root / "scripts/diagnose_knowledge_retrieval.py"
    assert module.resolve_api_root(
        image_script,
        file_exists=lambda path: path == image_root / "app/api/v1/plivo.py",
    ) == image_root
