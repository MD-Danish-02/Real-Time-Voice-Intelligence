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

from sqlalchemy import delete, func, select, text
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
    "aap", "aapki", "aapka", "aapke", "log", "dete", "deti", "deta", "ho", "hain", "kya", "koi", "kaun", "si",
    "about", "tell", "much", "get", "can", "that", "this", "it", "uske", "iske", "iska", "iski",
    "क्या", "है", "हैं", "का", "की", "के", "में", "और", "मुझे", "आप", "यह", "इस", "को", "से",
    "कौन", "सी", "आपकी", "आपका", "आपके", "देते", "देती", "देता", "कोई", "लोग", "हो", "हूँ", "था", "थी", "थे",
})
_sentence_transformer_model = None
logger = get_logger("knowledge.service")
_QUERY_TERM_ALIASES = {
    "pricing": {"कीमत", "दाम", "लागत", "keemat", "kimat", "daam", "lagat", "price", "cost"},
    "price": {"कीमत", "दाम", "मूल्य", "keemat", "kimat", "daam", "pricing", "cost"},
    "cost": {"लागत", "कीमत", "lagat", "keemat", "kimat", "price", "pricing"},
    "services": {"सेवा", "सेवाएँ", "सेवाओं", "seva", "sevaayein", "offerings", "solutions", "solution"},
    "service": {"सेवा", "सेवाएँ", "seva", "offerings", "solutions", "solution"},
    "offer": {"provide", "offerings", "सेवा", "सेवाएँ", "dete", "deti", "देते", "देती"},
    "provide": {"offer", "offerings", "सेवा", "सेवाएँ", "dete", "deti", "देते", "देती"},
    "business": {"व्यवसाय", "कारोबार", "vyavsay", "karobar", "company"},
    "company": {"कंपनी", "business"},
    "support": {"सहायता", "मदद", "sahayata", "madad", "help", "assistance"},
    "help": {"सहायता", "मदद", "sahayata", "madad", "support", "assistance"},
    "assistance": {"सहायता", "मदद", "sahayata", "madad", "support", "help"},
    "features": {"सुविधाएँ", "फीचर", "feature", "capabilities"},
    "feature": {"सुविधा", "फीचर", "features", "capability"},
    "included": {"शामिल", "included", "cover", "covered"},
    "available": {"उपलब्ध", "availability", "milta", "milti", "मिलता", "मिलती"},
    "availability": {"उपलब्ध", "available", "milta", "milti", "मिलता", "मिलती"},
    "get": {"receive", "available", "मिलता", "मिलती", "milta", "milti"},
    "customers": {"customer", "clients", "client", "users"},
    "customer": {"customers", "clients", "client", "users"},
    "kya": {"क्या"}, "hai": {"है"}, "hain": {"हैं"}, "kaise": {"कैसे"},
    "baare": {"बारे"}, "mein": {"में"}, "batao": {"बताओ"}, "bataiye": {"बताइए"},
}
_QUERY_TERM_EQUIVALENTS: dict[str, set[str]] = {}
for _term, _aliases in _QUERY_TERM_ALIASES.items():
    _QUERY_TERM_EQUIVALENTS.setdefault(_term, {_term}).update(_aliases)
    for _alias in _aliases:
        _QUERY_TERM_EQUIVALENTS.setdefault(_alias, {_alias}).add(_term)

_GENERIC_RETRIEVAL_TERMS = frozenset({
    "service", "services", "solution", "solutions", "offer", "provide", "support", "help", "assistance", "feature",
    "features", "included", "available", "availability", "price", "pricing", "cost", "company",
    "business", "get", "tell", "more", "that", "this", "it", "कंपनी", "सेवा", "सेवाएँ",
    "सेवाओं", "सहायता", "मदद", "शामिल", "उपलब्ध", "मिलता", "मिलती", "और", "बारे",
})


def _knowledge_terms(value: str) -> set[str]:
    """Return informative Latin/Hinglish, numeric, and Devanagari terms."""
    terms = set()
    for raw in _WORD_RE.findall((value or "").casefold()):
        term = raw.strip("'")
        if len(term) > 1 and term not in _RETRIEVAL_STOPWORDS:
            terms.add(term)
    return terms


_SOCIAL_ONLY_TURNS = frozenset({
    "hi", "hello", "hey", "namaste", "namaskar", "good morning", "good afternoon",
    "good evening", "haan", "ji", "theek hai", "achha", "thanks", "thank you",
    "नमस्ते", "नमस्कार", "हाँ", "जी", "ठीक है", "अच्छा", "धन्यवाद", "शुक्रिया",
})
_FOLLOW_UP_MARKERS = frozenset({
    "it", "that", "this", "they", "them", "one", "more", "cost", "price", "pricing", "baare", "bataiye", "batao",
    "included", "support", "uske", "iske", "iska", "iski", "uski", "unka", "unke",
    "उसके", "उसकी", "उसका", "इसके", "इसकी", "इसका", "उनके", "उसमें", "इसमें",
    "कीमत", "लागत", "मूल्य", "और", "बारे", "बताइए", "शामिल",
})


def should_skip_knowledge_retrieval(query: str) -> bool:
    """Skip database retrieval only for exact social turns, never for business questions."""
    normalized = re.sub(r"[^\w\s]", " ", (query or "").casefold(), flags=re.UNICODE)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized in _SOCIAL_ONLY_TURNS


def build_contextual_retrieval_query(messages: list[dict], *, max_context_chars: int = 700) -> str:
    """Add a small recent-turn window only for short, clearly referential follow-ups."""
    latest_index = next(
        (index for index in range(len(messages) - 1, -1, -1) if messages[index].get("role") == "user"),
        None,
    )
    if latest_index is None:
        return ""
    latest = str(messages[latest_index].get("content") or "").strip()
    terms = _knowledge_terms(latest)
    marker_present = bool(terms.intersection(_FOLLOW_UP_MARKERS))
    if len(terms) > 10 or not marker_present:
        return latest
    recent = [
        str(message.get("content") or "").strip()
        for message in messages[max(1, latest_index - 3):latest_index]
        if message.get("role") in {"user", "assistant"} and str(message.get("content") or "").strip()
    ]
    if not recent:
        return latest
    context = " ".join(recent)[-max_context_chars:]
    return f"Recent conversation context: {context}\nFollow-up question: {latest}"


def _source_metadata(value: object) -> dict:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _safe_source_url(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    host = parts.hostname.lower()
    try:
        port = parts.port
    except ValueError:
        return None
    if port:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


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
        if not chunks:
            document.chunk_count = 0
            document.status = KnowledgeStatus.FAILED.value
            document.error = "No searchable text was extracted from this source."
            await db.commit()
            await db.refresh(document)
            return document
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
                   kd.source_type, kd.source_url,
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
        specific_terms = query_terms.difference(_GENERIC_RETRIEVAL_TERMS)
        minimum_specific_matches = math.ceil(len(specific_terms) * 0.75)
        if (
            not matched_terms
            or lexical_score < similarity_threshold
            or len(matched_terms.intersection(specific_terms)) < minimum_specific_matches
        ):
            continue
        semantic_score = float(row["semantic_similarity"] or 0.0)
        scored.append({
            "content": content,
            "score": round(lexical_score, 4),
            "semantic_score": semantic_score,
            "document_title": row["title"],
            "document_id": row["document_id"],
            "source_type": row.get("source_type"),
            "source_url": _safe_source_url(row.get("source_url")),
            "source_metadata": _source_metadata(row.get("metadata_json")),
        })
    scored.sort(key=lambda item: (item["score"], item["semantic_score"]), reverse=True)
    retrieved = scored[:max(1, top_k)]
    if not retrieved:
        empty_processed_result = await db.execute(
            select(func.count(KnowledgeDocument.id)).where(
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.status == KnowledgeStatus.PROCESSED.value,
                KnowledgeDocument.chunk_count == 0,
            )
        )
        empty_processed_count = int(empty_processed_result.scalar_one() or 0)
        if empty_processed_count:
            logger.warning(
                "knowledge_processed_documents_without_chunks",
                tenant_id=str(tenant_id),
                document_count=empty_processed_count,
            )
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
