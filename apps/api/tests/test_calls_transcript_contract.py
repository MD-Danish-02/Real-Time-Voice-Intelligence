import uuid
from types import SimpleNamespace

import pytest

from app.api.v1.calls import call_detail


@pytest.mark.asyncio
async def test_call_detail_returns_only_call_scoped_speaker_turns_and_lead_context():
    tenant_id = uuid.uuid4()
    call_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id, tenant_id=tenant_id, lead_id=lead_id, direction="outbound", status="completed",
        attempt_number=1, telephony_provider="plivo", started_at=None, answered_at=None, ended_at=None,
        duration_seconds=31, from_number="+10000000001", to_number="+10000000002",
    )
    turns = [
        SimpleNamespace(speaker="customer", text="Caller turn", started_at_ms=100, confidence=0.9),
        SimpleNamespace(speaker="ai", text="Agent turn", started_at_ms=200, confidence=None),
    ]
    lead = SimpleNamespace(name="Test Caller", phone="+10000000002")

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

        def scalars(self):
            return self

        def all(self):
            return self.value

    class DB:
        def __init__(self):
            self.statements = []

        async def execute(self, statement):
            self.statements.append(str(statement))
            index = len(self.statements)
            return Result({1: call, 2: turns, 3: lead, 4: None}[index])

    db = DB()
    result = await call_detail(call_id, SimpleNamespace(tenant_id=tenant_id), db)

    assert result.id == call_id
    assert result.lead_name == "Test Caller"
    assert result.to_number == "+10000000002"
    assert [(turn.speaker, turn.text) for turn in result.transcript_segments] == [
        ("customer", "Caller turn"), ("ai", "Agent turn"),
    ]
    transcript_query = db.statements[1]
    assert "transcripts.call_id" in transcript_query
    assert "transcripts.tenant_id" in transcript_query
    assert "transcript_segments.tenant_id" in transcript_query
    assert "transcript_segments.started_at_ms" in transcript_query


@pytest.mark.asyncio
async def test_call_detail_represents_transcript_pending_as_an_empty_turn_list():
    tenant_id = uuid.uuid4()
    call_id = uuid.uuid4()
    call = SimpleNamespace(
        id=call_id, tenant_id=tenant_id, lead_id=None, direction="inbound", status="in_progress",
        attempt_number=1, telephony_provider="plivo", started_at=None, answered_at=None, ended_at=None,
        duration_seconds=None, from_number="+10000000003", to_number="+10000000004",
    )

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

        def scalars(self):
            return self

        def all(self):
            return self.value

    class DB:
        def __init__(self):
            self.call_count = 0

        async def execute(self, _statement):
            self.call_count += 1
            value = {1: call, 2: [], 3: None}[self.call_count]
            return Result(value)

    result = await call_detail(call_id, SimpleNamespace(tenant_id=tenant_id), DB())
    assert result.status == "in_progress"
    assert result.transcript_segments == []
