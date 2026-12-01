"""Read-only, tenant-scoped diagnostic for the production KB retrieval path.

Run from the repository root so the application's normal root .env loading applies:
    python scripts/diagnose_knowledge_retrieval.py --tenant-name "VVnT SeQuor"

This utility never prints knowledge text, credentials, phone numbers, or DB URLs.
It runs all reads in a PostgreSQL READ ONLY transaction and always rolls back.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

def resolve_api_root(script_path: str | Path, *, file_exists=None) -> Path:
    """Resolve either the repository layout or the backend image's /app layout."""
    script_parent = Path(script_path).resolve().parents[1]
    exists = file_exists or (lambda path: path.is_file())
    for candidate in (script_parent / "apps" / "api", script_parent):
        if exists(candidate / "app" / "api" / "v1" / "plivo.py"):
            return candidate
    raise RuntimeError("Could not locate app/api/v1/plivo.py from this diagnostic script.")


API_ROOT = resolve_api_root(__file__)
sys.path.insert(0, str(API_ROOT))

from sqlalchemy import func, select, text  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.db.session import AsyncSessionLocal  # noqa: E402
from app.models.knowledge import EMBEDDING_DIM, KnowledgeChunk, KnowledgeDocument  # noqa: E402
from app.models.tenant import Tenant  # noqa: E402
from importlib.util import module_from_spec, spec_from_file_location  # noqa: E402


QUERIES = (
    ("english", "What services are included in the support plan?"),
    ("english_paraphrase", "What help can customers get, and when?"),
    ("hindi_devanagari", "आपकी सेवाओं में क्या शामिल है?"),
    ("hindi_roman", "aapki services mein kya shamil hai?"),
    ("hinglish", "support mein kya included hai?"),
    ("negative_control", "What is the capital of Mars?"),
)


class _ReadOnlySessionContext:
    """Session wrapper that marks each production helper session read-only."""

    def __init__(self, factory):
        self._session_context = factory()
        self._session = None

    async def __aenter__(self):
        self._session = await self._session_context.__aenter__()
        try:
            await self._session.execute(text("SET TRANSACTION READ ONLY"))
        except Exception:
            await self._session.rollback()
            await self._session_context.__aexit__(*sys.exc_info())
            raise
        return self._session

    async def __aexit__(self, exc_type, exc, traceback):
        if self._session is not None:
            await self._session.rollback()
        return await self._session_context.__aexit__(exc_type, exc, traceback)


class _ReadOnlySessionFactory:
    def __init__(self, factory):
        self._factory = factory

    def __call__(self):
        return _ReadOnlySessionContext(self._factory)


def load_grounding_helper():
    # Load the route module directly, avoiding API package-wide route imports.
    route_path = API_ROOT / "app" / "api" / "v1" / "plivo.py"
    spec = spec_from_file_location("plivo_grounding_diagnostic", route_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("plivo grounding helper could not be loaded")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    module.AsyncSessionLocal = _ReadOnlySessionFactory(AsyncSessionLocal)
    return module._retrieve_plivo_grounded_context


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--tenant-id", type=UUID)
    selector.add_argument("--tenant-name", help="Exact tenant name; name is not echoed.")
    return parser.parse_args()


async def run(args: argparse.Namespace) -> int:
    stage = "connect_and_begin_read_only"
    retrieve_grounded_context = load_grounding_helper()
    async with AsyncSessionLocal() as db:
        try:
            # This must be the first statement in the transaction.
            await db.execute(text("SET TRANSACTION READ ONLY"))
            if args.tenant_id:
                tenant_result = await db.execute(
                    select(Tenant.id).where(Tenant.id == args.tenant_id)
                )
            else:
                tenant_result = await db.execute(
                    select(Tenant.id).where(Tenant.name == args.tenant_name)
                )
            tenant_id = tenant_result.scalar_one_or_none()
            if tenant_id is None:
                print(json.dumps({"stage": "tenant_lookup", "tenant_found": False}))
                await db.rollback()
                return 2

            stage = "source_inventory"
            inventory_result = await db.execute(
                select(
                    KnowledgeDocument.id,
                    KnowledgeDocument.source_type,
                    KnowledgeDocument.status,
                    KnowledgeDocument.chunk_count,
                    KnowledgeDocument.title,
                    KnowledgeDocument.source_url,
                    func.count(KnowledgeChunk.id).label("stored_chunks"),
                    func.count(KnowledgeChunk.embedding).label("embedded_chunks"),
                )
                .outerjoin(
                    KnowledgeChunk,
                    (KnowledgeChunk.document_id == KnowledgeDocument.id)
                    & (KnowledgeChunk.tenant_id == KnowledgeDocument.tenant_id),
                )
                .where(KnowledgeDocument.tenant_id == tenant_id)
                .group_by(KnowledgeDocument.id)
                .order_by(KnowledgeDocument.created_at, KnowledgeDocument.id)
            )
            source_rows = inventory_result.all()
            print(json.dumps({
                "stage": "source_inventory",
                "tenant_found": True,
                "embedding_mode": settings.KNOWLEDGE_EMBEDDING_MODE,
                "embedding_dimensions": EMBEDDING_DIM,
                "source_count": len(source_rows),
                "sources": [
                    {
                        "source_id": str(row.id),
                        "source_type": row.source_type,
                        "status": row.status,
                        "reported_chunks": row.chunk_count,
                        "stored_chunks": row.stored_chunks,
                        "embedded_chunks": row.embedded_chunks,
                        "title_present": bool(row.title),
                        "source_url_present": bool(row.source_url),
                        "counts_match": row.chunk_count == row.stored_chunks,
                    }
                    for row in source_rows
                ],
            }, ensure_ascii=True))

            stage = "production_retrieval"
            for label, query in QUERIES:
                grounded = await retrieve_grounded_context(
                    type("DiagnosticCall", (), {"tenant_id": tenant_id, "lead_id": None})(),
                    "read-only-kb-diagnostic",
                    query,
                )
                retrieved = grounded.get("knowledge", [])
                # Mirror the exact safe payload shape passed to the LLM while
                # reporting metadata only, never private evidence content.
                call_context = grounded.get("call_context", {})
                grounding_items = [
                    {
                        "source_id": str(item.get("document_id")) if item.get("document_id") else None,
                        "source_type": item.get("source_type"),
                        "source_url": item.get("source_url"),
                        "metadata": item.get("source_metadata", {}),
                        "title": item.get("document_title", "Knowledge"),
                        "content": item["content"],
                    }
                    for item in retrieved if item.get("content")
                ]
                print(json.dumps({
                    "stage": "retrieval",
                    "query_label": label,
                    "query_character_count": len(query),
                    "retrieval_status": grounded.get("retrieval_status"),
                    "lead_context_status": grounded.get("lead_context_status"),
                    "retrieved_chunk_count": len(retrieved),
                    "source_ids": list(dict.fromkeys(
                        item["source_id"] for item in grounding_items if item["source_id"]
                    )),
                    "grounding_payload_item_count": len(grounding_items),
                    "grounding_payload_constructed": bool(grounding_items),
                    "approved_call_context_fields": sorted(call_context.keys()) if isinstance(call_context, dict) else [],
                    "score_range": [
                        min((float(item.get("score", 0)) for item in retrieved), default=0),
                        max((float(item.get("score", 0)) for item in retrieved), default=0),
                    ],
                }, ensure_ascii=True))

            await db.rollback()
            return 0
        except Exception as exc:  # do not echo exception text: drivers can include URLs
            await db.rollback()
            print(json.dumps({"stage": stage, "runtime_check": "failed", "error_type": type(exc).__name__}))
            return 3


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(parse_args())))
