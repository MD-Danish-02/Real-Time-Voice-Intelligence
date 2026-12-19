import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1 import plivo as plivo_routes
from app.models.call import Call
from app.models.enums import CallDirection
from app.models.inbound_number import InboundNumber
from app.models.lead import Lead, LeadCallState
from app.providers.telephony.plivo import PlivoTelephonyProvider


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class _Result:
    def __init__(self, rows=(), scalar=None):
        self.rows = rows
        self.scalar = scalar

    def scalars(self):
        return _Rows(self.rows)

    def scalar_one_or_none(self):
        return self.scalar


class _ProvisionDB:
    def __init__(self, mapping, existing_call=None, lead=None):
        self.results = [_Result(rows=[mapping] if mapping else []), _Result(scalar=existing_call), _Result(scalar=lead)]
        self.added = []
        self.commits = 0

    async def execute(self, _query):
        return self.results.pop(0)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def refresh(self, _row):
        return None


@pytest.mark.parametrize("mapping, expected_status", [(None, 404), ([1, 2], 409)])
def test_inbound_destination_unmapped_or_ambiguous_fails_closed(mapping, expected_status):
    class AmbiguousResult(_Result):
        def scalars(self):
            return _Rows(mapping or [])

    class FakeDB:
        async def execute(self, _query):
            return AmbiguousResult(rows=mapping or [])

    parsed = {"to_number": "+14155550100", "from_number": "+14155550101", "provider_call_id": "provider-call"}
    with pytest.raises(HTTPException) as error:
        asyncio.run(plivo_routes._provision_inbound_call(FakeDB(), parsed))
    assert error.value.status_code == expected_status


def test_inbound_provisioning_matches_tenant_and_creates_scoped_lead_call():
    tenant_id = uuid.uuid4()
    mapping = SimpleNamespace(tenant_id=tenant_id)
    db = _ProvisionDB(mapping)
    parsed = {"to_number": "+1 (415) 555-0100", "from_number": "+1 (415) 555-0101", "provider_call_id": "provider-call"}

    call = asyncio.run(plivo_routes._provision_inbound_call(db, parsed))

    assert isinstance(call, Call)
    assert call.direction == CallDirection.INBOUND.value
    assert call.tenant_id == tenant_id
    assert call.provider_call_id == "provider-call"
    lead = next(row for row in db.added if isinstance(row, Lead))
    assert lead.tenant_id == tenant_id
    assert lead.normalized_phone == "+14155550101"
    assert any(isinstance(row, LeadCallState) and row.lead_id == lead.id for row in db.added)
    assert db.commits == 1


def test_inbound_provisioning_reuses_only_the_matched_tenant_lead():
    tenant_id, lead_id = uuid.uuid4(), uuid.uuid4()
    mapping = SimpleNamespace(tenant_id=tenant_id)
    lead = SimpleNamespace(id=lead_id, tenant_id=tenant_id)
    db = _ProvisionDB(mapping, lead=lead)
    parsed = {"to_number": "+14155550100", "from_number": "+14155550101", "provider_call_id": "provider-call-2"}

    call = asyncio.run(plivo_routes._provision_inbound_call(db, parsed))

    assert call.lead_id == lead_id
    assert not any(isinstance(row, Lead) for row in db.added)


def test_inbound_provisioning_canonicalizes_unprefixed_plivo_to_number():
    tenant_id = uuid.uuid4()
    db = _ProvisionDB(SimpleNamespace(tenant_id=tenant_id))
    parsed = {
        "to_number": "912269980605",
        "from_number": "+14155550101",
        "provider_call_id": "provider-call-unprefixed-to",
    }

    call = asyncio.run(plivo_routes._provision_inbound_call(db, parsed))

    assert call.tenant_id == tenant_id
    assert call.to_number == "+912269980605"


def test_inbound_number_normalization_canonicalizes_unprefixed_international_number():
    assert plivo_routes._normalize_plivo_number("+44 (20) 1234-5678") == "+442012345678"
    assert plivo_routes._normalize_plivo_number("020 1234 5678") == "02012345678"
    assert plivo_routes._normalize_plivo_number("912269980605") == "+912269980605"
    assert plivo_routes._normalize_plivo_number("+91 226 998 0605") == "+912269980605"
    assert plivo_routes._normalize_plivo_number("unknown") is None


def test_plivo_inbound_parser_reads_destination_from_to_field():
    parsed = PlivoTelephonyProvider().parse_inbound_webhook(
        headers={},
        body={"CallUUID": "provider-call", "From": "+14155550101", "To": "912269980605"},
    )

    assert parsed == {
        "provider_call_id": "provider-call",
        "from_number": "+14155550101",
        "to_number": "912269980605",
        "direction": "inbound",
    }
    assert plivo_routes._normalize_plivo_number(parsed["to_number"]) == "+912269980605"


@pytest.mark.parametrize("action", ["meeting", "callback"])
def test_inbound_scheduling_without_lead_returns_safe_result(monkeypatch, action):
    call = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), lead_id=None,
        telephony_provider="plivo", status="in_progress",
    )

    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, _query):
            return _Result(scalar=call)

    monkeypatch.setattr(plivo_routes, "AsyncSessionLocal", FakeDB)
    if action == "meeting":
        result = asyncio.run(plivo_routes._book_plivo_meeting(
            str(call.id), start_iso="2027-01-01T10:00:00+00:00", duration_minutes=30, title="Meeting",
        ))
        assert result["booked"] is False
    else:
        result = asyncio.run(plivo_routes._schedule_plivo_callback(
            str(call.id), callback_at_iso="2027-01-01T10:00:00+00:00", reason="requested",
        ))
        assert result["scheduled"] is False
    assert "tenant-matched caller lead" in result["reason"]
