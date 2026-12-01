from uuid import uuid4

import pytest

from app.models.enums import KnowledgeStatus
from app.services import knowledge_service


class _Mappings:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return _Mappings(self._rows)


class _TenantFilteredReadOnlySession:
    """Synthetic SQL boundary: emulate the tenant/status predicates safely."""

    def __init__(self, rows):
        self.rows = rows
        self.statement = None
        self.params = None

    async def execute(self, statement, params):
        self.statement = str(statement)
        self.params = params
        assert "kc.tenant_id = :tenant_id" in self.statement
        assert "kd.tenant_id = :tenant_id" in self.statement
        assert "kd.status = :processed_status" in self.statement
        return _Result([
            row for row in self.rows
            if row["chunk_tenant_id"] == params["tenant_id"]
            and row["document_tenant_id"] == params["tenant_id"]
            and row["status"] == params["processed_status"]
        ])


@pytest.mark.asyncio
async def test_search_knowledge_binds_tenant_for_chunk_and_document(monkeypatch):
    tenant_a = str(uuid4())
    tenant_b = str(uuid4())
    monkeypatch.setattr(knowledge_service, "embed_text", lambda _query: [0.0] * 384)
    session = _TenantFilteredReadOnlySession([
        {
            "chunk_tenant_id": tenant_a,
            "document_tenant_id": tenant_a,
            "status": KnowledgeStatus.PROCESSED.value,
            "content": "Customer support is available on weekdays.",
            "metadata_json": None,
            "document_id": "tenant-a-document",
            "title": "Tenant A source",
            "semantic_similarity": 0.98,
        },
        {
            "chunk_tenant_id": tenant_b,
            "document_tenant_id": tenant_b,
            "status": KnowledgeStatus.PROCESSED.value,
            "content": "Customer support is available on weekdays.",
            "metadata_json": None,
            "document_id": "tenant-b-document",
            "title": "Tenant B source",
            "semantic_similarity": 0.99,
        },
        {
            "chunk_tenant_id": tenant_a,
            "document_tenant_id": tenant_b,
            "status": KnowledgeStatus.PROCESSED.value,
            "content": "Customer support is available on weekdays.",
            "metadata_json": None,
            "document_id": "mismatched-parent-document",
            "title": "Mismatched source",
            "semantic_similarity": 1.0,
        },
    ])

    results = await knowledge_service.search_knowledge(
        session, tenant_a, "customer support weekdays", top_k=5
    )

    assert session.params["tenant_id"] == tenant_a
    assert session.params["processed_status"] == KnowledgeStatus.PROCESSED.value
    assert [item["document_id"] for item in results] == ["tenant-a-document"]

