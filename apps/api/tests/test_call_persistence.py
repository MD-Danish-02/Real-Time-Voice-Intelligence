"""Offline persistence model checks retained after retiring the RTP tests."""

from sqlalchemy import Text

from app.models.call import Call


def test_call_end_reason_uses_unbounded_text_column():
    column_type = Call.__table__.c.end_reason.type

    assert isinstance(column_type, Text)
    call = Call(end_reason="call setup failed: " + ("x" * 500))
    assert len(call.end_reason) > 64
