"""
Knowledge Engine: turns uploaded documents / website text / FAQs into
retrievable chunks in pgvector. Two embedding backends are supported:

- "local" (default): a deterministic, dependency-free hashing embedder.
  It is a REAL, working embedding function (character n-gram hashing +
  L2 normalization, similar in spirit to feature hashing / random
  projection) - not a mock that returns zeros - so retrieval genuinely
  works end-to-end in this sandbox with no model download required.
- "sentence_transformers": swaps in a real pretrained embedding model
  (all-MiniLM-L6-v2, 384-dim) for materially better retrieval quality in
  production. Requires the `sentence-transformers` package + model
  download, so it is opt-in via KNOWLEDGE_EMBEDDING_MODE.
"""
import hashlib
import json
import math
import re
import time
import uuid

from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.models.enums import KnowledgeStatus
from app.models.knowledge import EMBEDDING_DIM, KnowledgeChunk, KnowledgeDocument
from app.providers.provider_safety import is_test_safety_active
from app.security.ssrf import UnsafeOutboundURL, validate_public_url

# Keep Latin words for English/Hinglish and preserve Devanagari runs for Hindi.
# A shared deterministic tokenizer keeps ingestion and query vectors compatible.
_WORD_RE = re.compile(r"[a-zA-Z0-9']+|[\u0900-\u097F]+", re.UNICODE)
_RETRIEVAL_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "for", "from", "have",
    "how", "i", "in", "is", "it", "me", "my", "of", "on", "or", "our", "please", "the",
    "to", "was", "we", "what", "when", "where", "which", "who", "with", "you", "your",
    "hai", "hain", "ho", "hoga", "ka", "ki", "ke", "kya", "main", "mein", "mera", "meri",
    "mere", "mujhe", "par", "se", "tha", "thi", "the", "aur", "kaise", "bataye", "batao",
    "क्या", "है", "हैं", "का", "की", "के", "में", "और", "मुझे", "आप", "यह", "इस", "को", "से",
})
_sentence_transformer_model = None
logger = get_logger("knowledge.service")
_QUERY_TERM_ALIASES = {
    "pricing": {"कीमत", "दाम", "लागत", "keemat", "daam", "lagat"},
    "price": {"कीमत", "दाम", "मूल्य", "keemat", "daam"},
    "cost": {"लागत", "कीमत", "lagat", "keemat"},
    "services": {"सेवा", "सेवाएँ", "सेवाओं", "seva", "sevaayein"},
    "service": {"सेवा", "सेवाएँ", "seva"},
    "business": {"व्यवसाय", "कारोबार", "vyavsay", "karobar"},
    "company": {"कंपनी"}, "support": {"सहायता", "मदद"},
    "help": {"सहायता", "मदद"}, "features": {"सुविधाएँ", "फीचर"},
    "feature": {"सुविधा", "फीचर"}, "kya": {"क्या"}, "hai": {"है"},
    "hain": {"हैं"}, "kaise": {"कैसे"}, "baare": {"बारे"},
    "mein": {"में"}, "batao": {"बताओ"}, "bataiye": {"बताइए"},
}
_QUERY_TERM_EQUIVALENTS: dict[str, set[str]] = {}
for _term, _aliases in _QUERY_TERM_ALIASES.items():
    _QUERY_TERM_EQUIVALENTS.setdefault(_term, {_term}).update(_aliases)
    for _alias in _aliases:
        _QUERY_TERM_EQUIVALENTS.setdefault(_alias, {_alias}).add(_term)


def _knowledge_terms(value: str) -> set[str]:
    """Return informative Latin/Hinglish, numeric, and Devanagari terms."""
    terms = set()
    for raw in _WORD_RE.findall((value or "").casefold()):
        term = raw.strip("'")
        if len(term) > 1 and term not in _RETRIEVAL_STOPWORDS:
            terms.add(term)
    return terms


def _local_hash_embedding(text_value: str) -> list[float]:
    vector = [0.0] * EMBEDDING_DIM
    tokens = _WORD_RE.findall(text_value.lower())
    for token in tokens:
        for n in (2, 3):
            for i in range(max(len(token) - n + 1, 1)):
                gram = token[i:i + n]
                digest = hashlib.md5(gram.encode()).digest()
                index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIM
                sign = 1.0 if digest[4] % 2 == 0 else -1.0
                vector[index] += sign
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


def _sentence_transformer_embedding(text_value: str) -> list[float]:
    if is_test_safety_active():
        raise RuntimeError("Model downloads are disabled by test safety mode.")
    global _sentence_transformer_model
    if _sentence_transformer_model is None:
        from sentence_transformers import SentenceTransformer  # heavy, optional dependency
        _sentence_transformer_model = SentenceTransformer("all-MiniLM-L6-v2")
    return _sentence_transformer_model.encode(text_value, normalize_embeddings=True).tolist()


def embed_text(text_value: str) -> list[float]:
    if is_test_safety_active() and settings.KNOWLEDGE_EMBEDDING_MODE != "local":
        raise RuntimeError("Only local embeddings are enabled by test safety mode.")
    if settings.KNOWLEDGE_EMBEDDING_MODE == "sentence_transformers":
        return _sentence_transformer_embedding(text_value)
    return _local_hash_embedding(text_value)


def chunk_text(raw_text: str, *, chunk_size: int = 800, overlap: int = 120) -> list[str]:
    """Simple sliding-window chunker on whitespace-normalized text."""
    normalized = re.sub(r"\s+", " ", raw_text or "").strip()
    if not normalized:
        return []
    chunks = []
    start = 0
    while start < len(normalized):
        end = min(start + chunk_size, len(normalized))
        chunks.append(normalized[start:end])
        if end == len(normalized):
            break
        start = end - overlap
    return chunks


async def ingest_document(
    db: AsyncSession, tenant_id: uuid.UUID, document: KnowledgeDocument, raw_text: str,
) -> KnowledgeDocument:
    document.status = KnowledgeStatus.PROCESSING.value
    await db.commit()

    try:
        # remove any previous chunks (reprocess case)
        await db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.document_id == document.id))

        chunks = chunk_text(raw_text)
        for index, chunk_content in enumerate(chunks):
            embedding = embed_text(chunk_content)
            db.add(KnowledgeChunk(
                tenant_id=tenant_id, document_id=document.id, chunk_index=index,
                content=chunk_content, metadata_json=json.dumps({"title": document.title}),
                embedding=embedding,
            ))
        document.chunk_count = len(chunks)
        document.status = KnowledgeStatus.PROCESSED.value
        document.error = None
    except Exception as exc:  # noqa: BLE001
        document.status = KnowledgeStatus.FAILED.value
        document.error = str(exc)[:2000]

    await db.commit()
    await db.refresh(document)
    return document


async def search_knowledge(
    db: AsyncSession, tenant_id: uuid.UUID, query: str, *, top_k: int = 5, similarity_threshold: float = 0.35,
) -> list[dict]:
    """
    Tenant-scoped hybrid retrieval. The lightweight hashing embedding is only
    used to rank candidates; a candidate must also share informative query
    terms, preventing unrelated hash collisions from passing as evidence.
    """
    started_at = time.perf_counter()
    query_terms = _knowledge_terms(query)
    if not query_terms:
        logger.info(
            "knowledge_retrieval_completed", tenant_id=str(tenant_id), query_term_count=0,
            candidate_chunk_count=0, retrieved_chunk_count=0, source_ids=[],
            retrieval_duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
        )
        return []
    expanded_terms = {
        term: _QUERY_TERM_EQUIVALENTS.get(term, {term})
        for term in query_terms
    }
    search_terms = set().union(*expanded_terms.values())
    query_embedding = embed_text(query)
    embedding_literal = "[" + ",".join(f"{v:.6f}" for v in query_embedding) + "]"
    lexical_conditions = [f"kc.content ILIKE :term_{index}" for index, _ in enumerate(sorted(search_terms))]
    lexical_params = {
        f"term_{index}": f"%{term}%" for index, term in enumerate(sorted(search_terms))
    }
    candidate_limit = min(max(top_k * 10, 50), 250)

    try:
        result = await db.execute(
            text(
            f"""
            SELECT kc.content, kc.metadata_json, kc.document_id, kd.title,
                   1 - (kc.embedding <=> :embedding) AS semantic_similarity
            FROM knowledge_chunks kc
            JOIN knowledge_documents kd ON kd.id = kc.document_id
            WHERE kc.tenant_id = :tenant_id
              AND kd.tenant_id = :tenant_id
              AND kd.status = :processed_status
              AND ((kc.embedding <=> :embedding) <= :max_vector_distance
                   OR ({' OR '.join(lexical_conditions)}))
            ORDER BY kc.embedding <=> :embedding
            LIMIT :candidate_limit
            """
            ),
            {
                "embedding": embedding_literal,
                "tenant_id": str(tenant_id),
                "processed_status": KnowledgeStatus.PROCESSED.value,
                "max_vector_distance": max(0.0, min(1.0, 1.0 - similarity_threshold)),
                "candidate_limit": candidate_limit,
                **lexical_params,
            },
        )
    except Exception as exc:
        logger.warning(
            "knowledge_retrieval_failed", tenant_id=str(tenant_id), error_type=type(exc).__name__,
            missing_name=getattr(exc, "name", None) if isinstance(exc, NameError) else None,
            query_term_count=len(query_terms), candidate_chunk_count=0, retrieved_chunk_count=0,
            source_ids=[], retrieval_duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
        )
        raise
    rows = result.mappings().all()
    scored = []
    for row in rows:
        content = str(row["content"] or "")
        content_terms = _knowledge_terms(content)
        matched_terms = {
            term for term, aliases in expanded_terms.items()
            if aliases.intersection(content_terms)
        }
        lexical_score = len(matched_terms) / len(query_terms)
        overlap = matched_terms
        if not overlap or lexical_score < similarity_threshold:
            continue
        semantic_score = float(row["semantic_similarity"] or 0.0)
        scored.append({
            "content": content,
            "score": round(lexical_score, 4),
            "semantic_score": semantic_score,
            "document_title": row["title"],
            "document_id": row["document_id"],
        })
    scored.sort(key=lambda item: (item["score"], item["semantic_score"]), reverse=True)
    retrieved = scored[:max(1, top_k)]
    source_ids = list(dict.fromkeys(str(item["document_id"]) for item in retrieved))[:max(1, top_k)]
    logger.info(
        "knowledge_retrieval_completed", tenant_id=str(tenant_id), query_term_count=len(query_terms),
        candidate_chunk_count=len(rows), retrieved_chunk_count=len(retrieved), source_ids=source_ids,
        retrieval_duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
    )
    return retrieved


async def ingest_website(db: AsyncSession, tenant_id: uuid.UUID, document: KnowledgeDocument, url: str) -> KnowledgeDocument:
    """
    Fetches and ingests a website's text content, with SSRF protections:
    only http(s), no redirects to private/internal IP ranges, size and
    timeout caps.
    """
    if is_test_safety_active():
        document.status = KnowledgeStatus.FAILED.value
        document.error = "External website fetch is disabled in test safety mode."
        await db.commit()
        return document

    import httpx
    try:
        await validate_public_url(url)
    except UnsafeOutboundURL as exc:
        document.status = KnowledgeStatus.FAILED.value
        document.error = str(exc)
        await db.commit()
        return document

    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, max_redirects=0, trust_env=False) as client:
            resp = await client.get(url, headers={"User-Agent": "VoxAI-KnowledgeBot/1.0"})
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}")
            content_type = resp.headers.get("content-type", "")
            if "text/html" not in content_type and "text/plain" not in content_type:
                raise RuntimeError(f"Unsupported content-type: {content_type}")
            raw_bytes = resp.content[:2_000_000]  # 2MB cap
            html = raw_bytes.decode(errors="ignore")
            text_only = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S)
            text_only = re.sub(r"<[^>]+>", " ", text_only)
            document.raw_text = text_only
            return await ingest_document(db, tenant_id, document, text_only)
    except Exception as exc:  # noqa: BLE001
        document.status = KnowledgeStatus.FAILED.value
        document.error = str(exc)[:2000]
        await db.commit()
        return document
