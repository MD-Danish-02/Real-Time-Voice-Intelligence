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
from html.parser import HTMLParser
import json
import math
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections import deque
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
WEBSITE_CRAWL_MAX_PAGES = 12
WEBSITE_CRAWL_MAX_DEPTH = 2
WEBSITE_CRAWL_MAX_SITEMAPS = 4
WEBSITE_REQUEST_TIMEOUT_SECONDS = 10.0
WEBSITE_MAX_RESPONSE_BYTES = 1_000_000
WEBSITE_MAX_TOTAL_BYTES = 8_000_000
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


def format_structured_knowledge(source_type: str, title: str, content: str) -> str:
    """Keep submitted FAQ/product/service labels adjacent to their content."""
    source_type = (source_type or "custom_text").strip().lower()
    title = re.sub(r"\s+", " ", title or "").strip()
    content = normalize_extracted_text(content)
    if not content:
        return ""
    labels = {
        "faq": ("FAQ question", "FAQ answer"),
        "product": ("Product", "Product details"),
        "service": ("Service", "Service details"),
        "custom_text": ("Knowledge source", "Content"),
    }
    title_label, content_label = labels.get(source_type, labels["custom_text"])
    parts = []
    if title:
        parts.append(f"{title_label}: {title}")
    if content:
        parts.append(f"{content_label}: {content}")
    return "\n".join(parts)


def normalize_extracted_text(value: str) -> str:
    """Normalize extraction whitespace while preserving paragraph boundaries."""
    value = (value or "").replace("\x00", "")
    lines = [re.sub(r"[\t\u00a0 ]+", " ", line).strip() for line in value.splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines).strip()


def extract_uploaded_document(ext: str, data: bytes) -> tuple[str, list[dict]]:
    """Extract supported upload formats and retain page/section boundaries."""
    ext = ext.lower()
    segments: list[dict] = []
    if ext == ".txt":
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text_value = data.decode("utf-16")
        else:
            text_value = data.decode("utf-8-sig")
        text_value = normalize_extracted_text(text_value)
        segments = [{"text": text_value, "metadata": {"format": "txt"}}]
    elif ext == ".pdf":
        import io
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("Password-protected PDFs are not supported.")
        for page_number, page in enumerate(reader.pages, start=1):
            page_text = normalize_extracted_text(page.extract_text() or "")
            if page_text:
                segments.append({
                    "text": page_text,
                    "metadata": {"format": "pdf", "page_number": page_number},
                })
        text_value = "\n\n".join(
            f"[Page {segment['metadata']['page_number']}]\n{segment['text']}"
            for segment in segments
        )
    elif ext == ".docx":
        import io
        from docx import Document
        from docx.oxml.text.paragraph import Paragraph
        from docx.table import Table

        document = Document(io.BytesIO(data))
        blocks: list[str] = []
        body = document.element.body
        for child in body.iterchildren():
            if child.tag.endswith("}p"):
                paragraph = Paragraph(child, document)
                text_value = normalize_extracted_text(paragraph.text)
                if not text_value:
                    continue
                style_name = getattr(paragraph.style, "name", "") or ""
                if style_name.lower().startswith("heading"):
                    blocks.append(f"\n{style_name}: {text_value}")
                elif "List" in style_name:
                    blocks.append(f"- {text_value}")
                else:
                    blocks.append(text_value)
            elif child.tag.endswith("}tbl"):
                table = Table(child, document)
                for row in table.rows:
                    cells = [normalize_extracted_text(cell.text) for cell in row.cells]
                    if any(cells):
                        blocks.append(" | ".join(cells))
        text_value = normalize_extracted_text("\n".join(blocks))
        segments = [{"text": text_value, "metadata": {"format": "docx"}}]
    else:
        raise ValueError("Unsupported document format.")
    return text_value, segments


class _KnowledgeHTMLParser(HTMLParser):
    """Extract readable HTML text/title and links while dropping boilerplate."""

    _DROP_TAGS = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form", "iframe"}
    _BLOCK_TAGS = {"p", "div", "main", "article", "section", "h1", "h2", "h3", "h4", "li", "tr", "br"}

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.links: list[str] = []
        self._drop_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in self._DROP_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth:
            return
        if tag == "title":
            self._in_title = True
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(urljoin(self.base_url, href.strip()))
        if tag == "td" or tag == "th":
            self.parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._DROP_TAGS and self._drop_depth:
            self._drop_depth -= 1
            return
        if self._drop_depth:
            return
        if tag == "title":
            self._in_title = False
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._drop_depth:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.parts.append(data)

    def extracted(self) -> tuple[str, str, list[str]]:
        title = re.sub(r"\s+", " ", " ".join(self.title_parts)).strip()
        text_value = normalize_extracted_text("\n".join(self.parts))
        return title, text_value, self.links


def _normalized_crawl_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise UnsafeOutboundURL("Discovered URL is not HTTP(S).")
    host = parts.hostname.lower().rstrip(".")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeOutboundURL("Discovered URL has an invalid port.") from exc
    scheme = parts.scheme.lower()
    default_port = 443 if scheme == "https" else 80
    host_literal = f"[{host}]" if ":" in host else host
    netloc = host_literal if port is None or port == default_port else f"{host_literal}:{port}"
    path = parts.path or "/"
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return urlunsplit((scheme, netloc, path, query, ""))


def _same_origin(left: str, right: str) -> bool:
    first, second = urlsplit(left), urlsplit(right)
    first_port = first.port or (443 if first.scheme.lower() == "https" else 80)
    second_port = second.port or (443 if second.scheme.lower() == "https" else 80)
    return (
        first.scheme.lower(), (first.hostname or "").lower(), first_port
    ) == (
        second.scheme.lower(), (second.hostname or "").lower(), second_port
    )


def _sitemap_depth(url: str) -> int:
    return len([part for part in urlsplit(url).path.split("/") if part])


def _sitemap_urls(xml_content: bytes) -> tuple[list[str], list[str]]:
    """Return sitemap locations and page locations from a size-capped XML body."""
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError:
        return [], []
    tag = root.tag.rsplit("}", 1)[-1].lower()
    locations = [node.text.strip() for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "loc" and node.text and node.text.strip()]
    if tag == "sitemapindex":
        return locations, []
    if tag == "urlset":
        return [], locations
    return [], []


async def _read_limited_response(client, url: str, *, max_bytes: int, accept: str) -> tuple[int, dict, bytes]:
    """Stream a response and abort as soon as the configured byte cap is exceeded."""
    async with client.stream("GET", url, headers={"User-Agent": "VoxAI-KnowledgeBot/1.0", "Accept": accept}) as response:
        content_length = response.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            raise ValueError("Website response exceeds the configured size limit.")
        body = bytearray()
        async for block in response.aiter_bytes():
            body.extend(block)
            if len(body) > max_bytes:
                raise ValueError("Website response exceeds the configured size limit.")
        return response.status_code, dict(response.headers), bytes(body)


async def _crawl_website(client, submitted_url: str) -> list[dict]:
    """Fetch a bounded same-origin set of HTML pages and sitemap entries."""
    start_url = _normalized_crawl_url(submitted_url)
    origin = start_url
    queue = deque([(start_url, 0)])
    queued = {start_url}
    fetched: set[str] = set()
    sitemap_queue = deque([urljoin(start_url, "/sitemap.xml")])
    seen_sitemaps: set[str] = set()
    sitemap_pages: deque[str] = deque()
    pages: list[dict] = []
    total_bytes = 0

    while (queue or sitemap_queue or sitemap_pages) and len(pages) < WEBSITE_CRAWL_MAX_PAGES:
        if start_url not in fetched and queue:
            candidate, depth = queue.popleft()
        elif sitemap_queue:
            if len(seen_sitemaps) >= WEBSITE_CRAWL_MAX_SITEMAPS:
                sitemap_queue.clear()
                continue
            sitemap_url = _normalized_crawl_url(sitemap_queue.popleft())
            if sitemap_url in seen_sitemaps or not _same_origin(origin, sitemap_url):
                continue
            seen_sitemaps.add(sitemap_url)
            try:
                await validate_public_url(sitemap_url)
                status, headers, body = await _read_limited_response(
                    client, sitemap_url, max_bytes=WEBSITE_MAX_RESPONSE_BYTES, accept="application/xml,text/xml,*/*"
                )
            except (UnsafeOutboundURL, ValueError):
                continue
            if not 200 <= status < 300 or "xml" not in headers.get("content-type", "").lower():
                continue
            total_bytes += len(body)
            if total_bytes > WEBSITE_MAX_TOTAL_BYTES:
                break
            child_sitemaps, locs = _sitemap_urls(body)
            for child in child_sitemaps:
                try:
                    normalized = _normalized_crawl_url(urljoin(sitemap_url, child))
                except UnsafeOutboundURL:
                    continue
                if (
                    _same_origin(origin, normalized)
                    and normalized not in seen_sitemaps
                    and normalized not in sitemap_queue
                ):
                    sitemap_queue.append(normalized)
            for location in locs:
                if len(sitemap_pages) + len(pages) >= WEBSITE_CRAWL_MAX_PAGES:
                    break
                try:
                    normalized = _normalized_crawl_url(urljoin(sitemap_url, location))
                except UnsafeOutboundURL:
                    continue
                if (
                    _same_origin(origin, normalized)
                    and _sitemap_depth(normalized) <= WEBSITE_CRAWL_MAX_DEPTH
                    and normalized not in fetched
                    and normalized not in queued
                ):
                    queued.add(normalized)
                    sitemap_pages.append(normalized)
            continue

        elif sitemap_pages:
            candidate = sitemap_pages.popleft()
            depth = 1
        else:
            candidate, depth = queue.popleft()
        if candidate in fetched or len(pages) >= WEBSITE_CRAWL_MAX_PAGES:
            continue
        fetched.add(candidate)
        if not _same_origin(origin, candidate) or depth > WEBSITE_CRAWL_MAX_DEPTH:
            continue
        try:
            await validate_public_url(candidate)
            status, headers, body = await _read_limited_response(
                client, candidate, max_bytes=WEBSITE_MAX_RESPONSE_BYTES, accept="text/html,text/plain"
            )
        except (UnsafeOutboundURL, ValueError):
            continue
        if not 200 <= status < 300:
            continue
        content_type = headers.get("content-type", "").lower()
        if "text/html" not in content_type and "text/plain" not in content_type:
            continue
        total_bytes += len(body)
        if total_bytes > WEBSITE_MAX_TOTAL_BYTES:
            break
        if "text/html" in content_type:
            parser = _KnowledgeHTMLParser(candidate)
            parser.feed(body.decode("utf-8", errors="replace"))
            page_title, page_text, links = parser.extracted()
        else:
            page_title = ""
            page_text = normalize_extracted_text(body.decode("utf-8", errors="replace"))
            links = []
        if page_text:
            pages.append({"text": page_text, "metadata": {
                "source_url": _safe_source_url(candidate) or candidate,
                "page_title": page_title,
                "crawl_depth": depth,
            }})
        if depth < WEBSITE_CRAWL_MAX_DEPTH:
            for link in links:
                if len(queued) >= WEBSITE_CRAWL_MAX_PAGES * 3:
                    break
                try:
                    normalized = _normalized_crawl_url(link)
                except UnsafeOutboundURL:
                    continue
                if _same_origin(origin, normalized) and normalized not in fetched and normalized not in queued:
                    queued.add(normalized)
                    queue.append((normalized, depth + 1))
    return pages


async def ingest_document(
    db: AsyncSession, tenant_id: uuid.UUID, document: KnowledgeDocument, raw_text: str,
    *, chunk_segments: list[dict] | None = None,
) -> KnowledgeDocument:
    document.status = KnowledgeStatus.PROCESSING.value
    await db.commit()

    try:
        # remove any previous chunks (reprocess case)
        await db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.document_id == document.id))

        chunks_with_metadata: list[tuple[str, dict]] = []
        if chunk_segments is not None:
            for segment in chunk_segments:
                segment_text = str(segment.get("text") or "")
                metadata = segment.get("metadata") if isinstance(segment.get("metadata"), dict) else {}
                chunks_with_metadata.extend((chunk, metadata) for chunk in chunk_text(segment_text))
        else:
            chunks_with_metadata = [(chunk, {}) for chunk in chunk_text(raw_text)]
        chunks = [chunk for chunk, _ in chunks_with_metadata]
        if not chunks:
            document.chunk_count = 0
            document.status = KnowledgeStatus.FAILED.value
            document.error = "No searchable text was extracted from this source."
            await db.commit()
            await db.refresh(document)
            return document
        for index, (chunk_content, segment_metadata) in enumerate(chunks_with_metadata):
            embedding = embed_text(chunk_content)
            metadata = {"title": document.title, "source_type": document.source_type}
            if document.source_url:
                metadata["source_url"] = document.source_url
            metadata.update(segment_metadata)
            db.add(KnowledgeChunk(
                tenant_id=tenant_id, document_id=document.id, chunk_index=index,
                content=chunk_content, metadata_json=json.dumps(metadata, ensure_ascii=False),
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
    Crawl a bounded set of same-origin pages and sitemap entries. Every URL
    is independently resolved/validated, redirects are disabled, and bodies
    are streamed under fixed per-page and aggregate limits.
    """
    if is_test_safety_active():
        document.status = KnowledgeStatus.FAILED.value
        document.error = "External website fetch is disabled in test safety mode."
        await db.commit()
        return document

    try:
        start_url = _normalized_crawl_url(url)
        await validate_public_url(start_url)
    except UnsafeOutboundURL as exc:
        document.status = KnowledgeStatus.FAILED.value
        document.error = str(exc)
        await db.commit()
        return document

    try:
        import httpx
        async with httpx.AsyncClient(
            timeout=WEBSITE_REQUEST_TIMEOUT_SECONDS,
            follow_redirects=False,
            max_redirects=0,
            trust_env=False,
        ) as client:
            pages = await _crawl_website(client, start_url)
        if not pages:
            raise ValueError("No readable same-origin website pages were found.")
        document.title = pages[0]["metadata"].get("page_title") or document.title
        document.source_url = start_url
        document.raw_text = "\n\n".join(
            f"{segment['metadata'].get('page_title') or 'Website page'}\n"
            f"Source URL: {segment['metadata']['source_url']}\n{segment['text']}"
            for segment in pages
        )
        return await ingest_document(db, tenant_id, document, document.raw_text, chunk_segments=pages)
    except Exception as exc:  # noqa: BLE001
        document.status = KnowledgeStatus.FAILED.value
        document.error = str(exc)[:2000]
        await db.commit()
        return document
