from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.lead import Lead
from app.models.tenant import Tenant

_plivo_path = Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "plivo.py"
_spec = spec_from_file_location("plivo_under_test", _plivo_path)
plivo = module_from_spec(_spec)
_spec.loader.exec_module(plivo)


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _Session:
    def __init__(self, tenant, lead, *, fail_lead=False):
        self.tenant = tenant
        self.lead = lead
        self.fail_lead = fail_lead
        self.entities = []
        self.statements = []
        self.rollback_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement):
        entity = statement.column_descriptions[0]["entity"]
        self.entities.append(entity)
        self.statements.append(statement)
        if entity is Tenant:
            return _Result(self.tenant)
        if entity is Lead:
            if self.fail_lead:
                raise RuntimeError("optional lead lookup failed")
            return _Result(self.lead)
        raise AssertionError(f"Unexpected query entity: {entity!r}")

    async def rollback(self):
        self.rollback_count += 1


class _SessionFactory:
    def __init__(self, tenant, lead, *, fail_lead=False):
        self.sessions = []
        self.tenant = tenant
        self.lead = lead
        self.fail_lead = fail_lead

    def __call__(self):
        session = _Session(
            self.tenant,
            self.lead,
            fail_lead=self.fail_lead and not self.sessions,
        )
        self.sessions.append(session)
        return session


@pytest.mark.asyncio
async def test_grounding_search_runs_for_lead_linked_call(monkeypatch):
    tenant_id = uuid4()
    lead_id = uuid4()
    tenant = SimpleNamespace(name="Example tenant")
    lead = SimpleNamespace(name="Lead name", company="Lead company", crm_status="New")
    sessions = _SessionFactory(tenant, lead)
    search_calls = []

    async def search(db, requested_tenant_id, query, *, top_k):
        search_calls.append((db, requested_tenant_id, query, top_k))
        return [{"document_id": "doc-1", "content": "tenant evidence", "score": 0.9}]

    monkeypatch.setattr(plivo, "AsyncSessionLocal", sessions)
    monkeypatch.setattr("app.services.knowledge_service.search_knowledge", search)
    call = SimpleNamespace(id=uuid4(), tenant_id=tenant_id, lead_id=lead_id)

    result = await plivo._retrieve_plivo_grounded_context(call, str(call.id), "query")

    assert sessions.sessions[0].entities == [Tenant, Lead]
    assert len(sessions.sessions[0].statements[1]._where_criteria) == 2
    assert len(search_calls) == 1
    assert search_calls[0][1:] == (tenant_id, "query", 5)
    assert result["call_context"] == {
        "company_name": "Example tenant",
        "lead": {"name": "Lead name", "company": "Lead company", "crm_status": "New"},
    }
    assert result["retrieval_status"] == "relevant_evidence"
    assert result["lead_context_status"] == "available"


@pytest.mark.asyncio
async def test_grounding_search_runs_for_call_without_linked_lead(monkeypatch):
    tenant_id = uuid4()
    sessions = _SessionFactory(SimpleNamespace(name="Example tenant"), None)
    search_calls = []

    async def search(db, requested_tenant_id, query, *, top_k):
        search_calls.append((requested_tenant_id, query, top_k))
        return []

    monkeypatch.setattr(plivo, "AsyncSessionLocal", sessions)
    monkeypatch.setattr("app.services.knowledge_service.search_knowledge", search)
    call = SimpleNamespace(id=uuid4(), tenant_id=tenant_id, lead_id=None)

    result = await plivo._retrieve_plivo_grounded_context(call, str(call.id), "query")

    assert sessions.sessions[0].entities == [Tenant]
    assert len(search_calls) == 1
    assert search_calls[0] == (tenant_id, "query", 5)
    assert result["retrieval_status"] == "no_relevant_evidence"
    assert result["lead_context_status"] == "not_linked"


@pytest.mark.asyncio
async def test_optional_lead_lookup_failure_does_not_skip_knowledge_search(monkeypatch):
    tenant_id = uuid4()
    sessions = _SessionFactory(
        SimpleNamespace(name="Example tenant"), None, fail_lead=True
    )
    search_calls = []

    async def search(db, requested_tenant_id, query, *, top_k):
        search_calls.append(requested_tenant_id)
        return [{"document_id": "doc-2", "content": "tenant evidence", "score": 0.8}]

    monkeypatch.setattr(plivo, "AsyncSessionLocal", sessions)
    monkeypatch.setattr("app.services.knowledge_service.search_knowledge", search)
    call = SimpleNamespace(id=uuid4(), tenant_id=tenant_id, lead_id=uuid4())

    result = await plivo._retrieve_plivo_grounded_context(call, str(call.id), "query")

    assert sessions.sessions[0].entities == [Tenant, Lead]
    assert sessions.sessions[0].rollback_count == 1
    assert search_calls == [tenant_id]
    assert result["call_context"] == {"company_name": "Example tenant"}
    assert result["lead_context_status"] == "failed"
    assert result["retrieval_status"] == "relevant_evidence"


@pytest.mark.asyncio
async def test_knowledge_infrastructure_failure_is_not_reported_as_empty_success(monkeypatch):
    sessions = _SessionFactory(SimpleNamespace(name="Example tenant"), None)

    async def search(*_args, **_kwargs):
        raise RuntimeError("retrieval unavailable")

    monkeypatch.setattr(plivo, "AsyncSessionLocal", sessions)
    monkeypatch.setattr("app.services.knowledge_service.search_knowledge", search)
    call = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), lead_id=None)

    with pytest.raises(RuntimeError, match="retrieval unavailable"):
        await plivo._retrieve_plivo_grounded_context(call, str(call.id), "query")
