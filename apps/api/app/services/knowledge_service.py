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
from difflib import SequenceMatcher
from html.parser import HTMLParser
import json
import math
import re
import time
import traceback
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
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

# Keep Latin words for English/Hinglish and preserve Devanagari word runs
# while excluding sentence punctuation (such as Devanagari danda U+0964/U+0965).
# A shared deterministic tokenizer keeps ingestion and query vectors compatible.
_WORD_RE = re.compile(
    r"[a-zA-Z0-9']+|[\u0900-\u0963\u0966-\u097F]+|[\u0600-\u06FF\u0750-\u077F]+",
    re.UNICODE,
)


def sanitized_exception_diagnostics(exc: Exception) -> dict[str, str]:
    """Expose exception structure and code location without message or payload."""
    details = {"error_type": type(exc).__name__, "error_class": type(exc).__name__}
    missing = getattr(exc, "name", None) if isinstance(exc, AttributeError) else None
    if isinstance(missing, str) and missing in {
        "get", "mappings", "all", "execute", "scalar_one", "scalar_one_or_none",
        "perf_counter", "tenant_id", "lead_id", "content", "score",
    }:
        details["missing_attribute"] = missing
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        frame = frames[-1]
        details["error_detail"] = f"{frame.name}:{frame.lineno}"
    return details


def _repair_legacy_utf8(value: str) -> str:
    """Recover UTF-8 Hindi that was decoded as Latin-1/Windows-1252."""
    if not value or not any(marker in value for marker in ("à¤", "à¥", "Ã", "Â")):
        return value
    raw = bytearray()
    try:
        for character in value:
            codepoint = ord(character)
            if codepoint <= 0xFF:
                raw.append(codepoint)
            else:
                raw.extend(character.encode("cp1252"))
        candidate = raw.decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value
    if "\ufffd" in candidate or any(marker in candidate for marker in ("à¤", "à¥", "Ã", "Â")):
        return value
    return candidate


_RETRIEVAL_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "for", "from", "have",
    "how", "i", "in", "is", "it", "me", "my", "of", "on", "or", "our", "please", "the",
    "to", "was", "we", "what", "when", "where", "which", "who", "with", "you", "your",
    "yes", "sure", "certainly", "actually", "basically", "currently", "also", "only",
    "here", "there", "well", "ok", "okay",
    "hai", "hain", "ho", "hoga", "ka", "ki", "ke", "kya", "main", "mein", "mera", "meri",
    "mere", "mujhe", "par", "se", "tha", "thi", "the", "aur", "kaise", "bataye", "batao",
    "aap", "aapki", "aapka", "aapke", "log", "dete", "deti", "deta", "ho", "hain", "kya", "koi", "kaun", "si",
    "ji", "haan", "han", "bilkul", "ne", "tak", "ye", "yeh", "woh", "vah", "kun",
    "ek", "jo", "ko", "karne", "karke", "hone", "wala", "wali", "wale", "saath", "dwara",
    "jaise", "tatha", "agar", "toh", "lekin", "magar", "kyunki", "isliye", "tab", "jab",
    "phir", "fir", "bhi", "hi", "kuch", "bahut", "tarah", "apne", "apni", "apna", "sab", "sabhi",
    "about", "tell", "much", "get", "can", "that", "this", "it", "uske", "iske", "iska", "iski",
    "hamari", "hamara", "hamare", "ki", "ke", "does", "how", "work",
    "mere", "liye", "kar", "sakte", "padega", "padegi", "kaisa", "kaisi",
    "what's", "whats", "would", "should", "could", "about", "something",
    "\u0939\u092e\u093e\u0930\u0940", "\u0939\u092e\u093e\u0930\u093e", "\u0939\u092e\u093e\u0930\u0947",
    "\u0915\u0940", "\u0915\u093e", "\u0915\u0947", "\u0915\u094d\u092f\u093e", "\u0939\u0948", "\u0939\u0948\u0902",
    "\u0915\u0943\u092a\u092f\u093e", "\u092c\u0924\u093e\u0907\u090f", "\u092e\u0941\u091d\u0947", "\u0906\u092a",
    "\u06a9\u06cc", "\u06a9\u06d2", "\u06a9\u0627", "\u06a9\u0648\u0646", "\u06c1\u06d2", "\u06c1\u06cc\u06ba",
    "\u0645\u062c\u06be\u06d2", "\u0645\u06cc\u06ba", "\u0627\u0648\u0631", "\u06a9\u06cc\u0627",
    "क्या", "है", "हैं", "का", "की", "के", "में", "और", "मुझे", "आप", "यह", "वह", "इस", "उस", "को", "से",
    "ने", "पर", "तक", "जी", "हाँ", "हां", "बिल्कुल", "अच्छा", "ठीक", "ये", "वे", "कुण",
    "एक", "जो", "करने", "करके", "होने", "वाला", "वाली", "वाले", "साथ", "द्वारा", "लिए",
    "अपने", "अपनी", "अपना", "सब", "सभी", "जैसे", "तथा", "अगर", "तो", "लेकिन", "मगर",
    "क्योंकि", "इसलिए", "तब", "जब", "फिर", "भी", "ही", "कुछ", "बहुत", "तरह",
    "सकता", "सकती", "सकते", "रहा", "रही", "रहे", "चाहिए",
    "कौन", "सी", "आपकी", "आपका", "आपके", "देते", "देती", "देता", "कोई", "लोग", "हो", "हूँ", "था", "थी", "थे",
})
_sentence_transformer_model = None
logger = get_logger("knowledge.service")
WEBSITE_CRAWL_MAX_PAGES = 40
WEBSITE_CRAWL_MAX_DEPTH = 4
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
    "product": {"products", "item", "items", "plan", "plans", "offering", "offerings"},
    "faq": {"question", "questions", "answer", "answers", "common", "doubt"},
    "warranty": {"guarantee", "replacement", "repair", "return"},
    "delivery": {"shipping", "ship", "deliver", "dispatch"},
    "kya": {"क्या"}, "hai": {"है"}, "hain": {"हैं"}, "kaise": {"कैसे"},
    "baare": {"बारे"}, "mein": {"में"}, "batao": {"बताओ"}, "bataiye": {"बताइए"},
}
_QUERY_TERM_ALIASES.setdefault("services", set()).update({"service", "seva", "sevaayein"})
_QUERY_TERM_ALIASES.setdefault("service", set()).update({"services", "seva", "sevaayein"})
_QUERY_TERM_ALIASES.setdefault("offer", set()).update({"offers", "offering", "offerings"})
_QUERY_TERM_ALIASES.setdefault("included", set()).update({"include", "includes"})
_QUERY_TERM_ALIASES.setdefault("faq", set()).update({"faq", "faqs"})
_QUERY_TERM_ALIASES.setdefault("delivery", set()).update({"happen", "ship", "shipping"})
_QUERY_TERM_ALIASES.setdefault("pricing", set()).update({
    "fee", "fees", "charge", "charges", "rate", "amount", "pay", "paid", "expensive",
    "kitna", "kitne", "kitni", "keemat", "daam", "lagat", "paise", "rupaye",
    "\u0915\u093f\u0924\u0928\u093e", "\u0915\u093f\u0924\u0928\u0947", "\u0915\u093f\u0924\u0928\u0940",
    "\u0926\u093e\u092e", "\u0932\u093e\u0917\u0924", "\u092a\u0948\u0938\u0947", "\u0930\u0941\u092a\u092f\u0947",
})
_QUERY_TERM_ALIASES.setdefault("price", set()).update(_QUERY_TERM_ALIASES["pricing"])
_QUERY_TERM_ALIASES.setdefault("cost", set()).update(_QUERY_TERM_ALIASES["pricing"])
_QUERY_TERM_ALIASES.setdefault("service", set()).update({
    "help", "assistance", "solve", "solves", "solving", "handle", "handling", "kaam",
    "madad", "\u0915\u093e\u092e", "\u092e\u0926\u0926", "\u0938\u0939\u093e\u092f\u0924\u093e",
})
_QUERY_TERM_ALIASES.setdefault("services", set()).update(_QUERY_TERM_ALIASES["service"])
_QUERY_TERM_ALIASES.setdefault("support", set()).update({"madad", "helpdesk", "customer-care"})
_QUERY_TERM_ALIASES.setdefault("product", set()).update({
    "package", "packages", "item", "items", "cheez", "cheezein", "\u091a\u0940\u091c\u093c", "\u0938\u093e\u092e\u093e\u0928",
})
_QUERY_TERM_ALIASES.setdefault("available", set()).update({
    "milta", "milti", "milega", "milegi", "milenge", "\u092e\u093f\u0932\u0924\u093e", "\u092e\u093f\u0932\u0924\u0940", "\u092e\u093f\u0932\u0947\u0917\u093e",
})
_QUERY_TERM_ALIASES.setdefault("included", set()).update({
    "comes-with", "comes", "contains", "include", "includes", "\u0936\u093e\u092e\u093f\u0932", "\u092e\u093f\u0932\u0924\u093e",
})
for _verb in ("karta", "karte", "karti", "karata", "karate", "karati"):
    _QUERY_TERM_ALIASES.setdefault(_verb, set()).update({
        "does", "do", "provide", "provides", "offer", "offers", "work", "works", "service", "services",
        "\u0915\u0930\u0924\u093e", "\u0915\u0930\u0924\u0947", "\u0915\u0930\u0924\u0940",
    })
for _verb in ("\u0915\u0930\u0924\u093e", "\u0915\u0930\u0924\u0947", "\u0915\u0930\u0924\u0940"):
    _QUERY_TERM_ALIASES.setdefault(_verb, set()).update({
        "does", "do", "provide", "provides", "offer", "offers", "work", "works", "service", "services",
        "karta", "karte", "karti",
    })
# Query-only linguistic equivalents broaden retrieval without adding any
# organization-specific aliases or changing tenant/status filters.
_SERVICE_QUERY_TERMS = {
    "service", "services", "offer", "offers", "offered", "offering", "offerings",
    "provide", "provides", "provided", "providing", "supported", "supports", "supporting",
    "process", "processes", "provision", "provisions", "pravees", "pravis",
    "\u0938\u0947\u0935\u093e", "\u0938\u0947\u0935\u093e\u090f\u0901", "\u0938\u0947\u0935\u093e\u0913\u0902",
    "\u0938\u0941\u0935\u093f\u0927\u093e", "\u0938\u0941\u0935\u093f\u0927\u093e\u090f\u0901", "\u0938\u0941\u0935\u093f\u0927\u093e\u090f\u0902",
    "\u0938\u0930\u094d\u0935\u093f\u0938", "\u0938\u0930\u094d\u0935\u0940\u0938", "\u0938\u0930\u094d\u0935\u093f\u0938\u0947\u091c\u093c",
    "\u092a\u094d\u0930\u094b\u0935\u093e\u0907\u0921", "\u0915\u0930\u093e\u0924\u0940", "\u0915\u0930\u0924\u0947", "\u0915\u0930\u0924\u093e",
    "\u092a\u094d\u0930\u0935\u0940\u0938\u0947\u0938", "\u092a\u094d\u0930\u0935\u0940\u0938", "\u0938\u0930\u094d\u0935\u093f\u0938\u0947\u091c",
    "seva", "sevaayein", "sevaon", "sarvis", "servis", "services", "suvidha", "suvidhaen", "suvidhayein",
    "\u0633\u0631\u0648\u0633", "\u0633\u0631\u0648\u0633\u0632", "\u062e\u062f\u0645\u0627\u062a",
}
_FOUNDER_QUERY_TERMS = {
    "founder", "founders", "founded", "founding", "established", "started",
    "cofounder", "co-founder", "owner", "owners", "ceo", "director", "directors",
    "leadership", "leader", "leaders", "leads", "head", "chief",
    "sansthapak", "sansthapika", "sthapak", "sthapna", "sthaapna", "sthapit", "shuru", "shuruat", "shuruaat",
    "malik", "founder-kaun",
    "\u0938\u0902\u0938\u094d\u0925\u093e\u092a\u0915", "\u0938\u0902\u0938\u094d\u0925\u093e\u092a\u093f\u0915\u093e",
    "\u0938\u0902\u0938\u094d\u0925\u093e\u092a\u0915\u094b\u0902", "\u0915\u093f\u0938\u0928\u0947", "\u0938\u094d\u0925\u093e\u092a\u0928\u093e",
    "\u0938\u094d\u0925\u093e\u092a\u093f\u0924", "\u0936\u0941\u0930\u0942", "\u0936\u0941\u0930\u0941\u0906\u0924", "\u092c\u0928\u093e\u092f\u093e", "\u092c\u0928\u093e\u0908",
    "\u092e\u093e\u0932\u093f\u0915", "\u092a\u094d\u0930\u092e\u0941\u0916", "\u0905\u0927\u094d\u092f\u0915\u094d\u0937",
    "\u0628\u0627\u0646\u06cc", "\u0645\u0624\u0633\u0633", "\u0628\u0627\u0646\u06cc\u0627\u0646",
}
_PLATFORM_QUERY_TERMS = {
    "platform", "platforms", "website", "websites", "site", "sites", "webpage", "webpages",
    "\u092a\u094d\u0932\u0947\u091f\u092b\u0949\u0930\u094d\u092e",
    "\u092a\u094d\u0932\u0947\u091f\u092b\u093c\u0949\u0930\u094d\u092e",
    "\u092a\u094d\u0932\u0947\u091f\u092b\u0949\u0930\u094d\u092e\u094d\u0938",
    "\u092a\u094d\u0932\u0947\u0915\u094d\u0938\u092b\u0949\u0930\u094d\u092e", "\u092a\u094d\u0932\u0947\u0915\u094d\u0938\u092b\u0949\u0930\u094d\u092e\u094d\u0938",
    "\u092e\u0902\u091a",
}
_SOLUTION_QUERY_TERMS = {
    "solution", "solutions", "\u0938\u0949\u0932\u094d\u092f\u0942\u0936\u0928", "\u0938\u0949\u0932\u094d\u092f\u0942\u0936\u0902\u0938", "\u0938\u092e\u093e\u0927\u093e\u0928",
}
_WEBSITE_QUERY_TERMS = {
    "website", "websites", "site", "sites", "webpage", "webpages", "platform", "platforms",
    "reach", "location", "\u0935\u0947\u092c\u0938\u093e\u0907\u091f", "\u0938\u093e\u0907\u091f",
}
_INFO_QUERY_TERMS = {
    "info", "information", "detail", "details", "overview", "jaankari", "jankari", "\u091c\u093e\u0928\u0915\u093e\u0930\u0940",
}
_LOCATION_QUERY_TERMS = {
    "location", "locations", "address", "office", "branch", "situated", "located", "based", "city", "headquarters",
    "reach", "reaching", "where",
    "\u092a\u0924\u093e", "\u0932\u094b\u0915\u0947\u0936\u0928", "\u0911\u092b\u093c\u093f\u0938",
    "\u0915\u0939\u093e\u0901", "\u0936\u093e\u0916\u093e", "kahan", "pata",
}
for _term in _SERVICE_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_SERVICE_QUERY_TERMS)
for _term in _FOUNDER_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_FOUNDER_QUERY_TERMS)
for _term in _PLATFORM_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_PLATFORM_QUERY_TERMS)
for _term in _SOLUTION_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_SOLUTION_QUERY_TERMS)
for _term in _WEBSITE_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_WEBSITE_QUERY_TERMS)
for _term in _INFO_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_INFO_QUERY_TERMS)
for _term in _LOCATION_QUERY_TERMS:
    _QUERY_TERM_ALIASES.setdefault(_term, set()).update(_LOCATION_QUERY_TERMS)
_RETRIEVAL_STOPWORDS = frozenset(_repair_legacy_utf8(term) for term in _RETRIEVAL_STOPWORDS)
_QUERY_TERM_ALIASES = {
    _repair_legacy_utf8(term): {_repair_legacy_utf8(alias) for alias in aliases}
    for term, aliases in _QUERY_TERM_ALIASES.items()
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
_GENERIC_RETRIEVAL_TERMS = frozenset(
    _repair_legacy_utf8(term) for term in (
        *_GENERIC_RETRIEVAL_TERMS,
        *_SERVICE_QUERY_TERMS,
        *_FOUNDER_QUERY_TERMS,
        *_PLATFORM_QUERY_TERMS,
        *_SOLUTION_QUERY_TERMS,
        *_WEBSITE_QUERY_TERMS,
        *_INFO_QUERY_TERMS,
        *_LOCATION_QUERY_TERMS,
        "organization", "organizations", "about", "tell", "describe", "overview",
        "leadership", "leader", "leaders", "started", "founded", "founder",
        "company", "business", "who", "what", "which", "kaun", "kya", "about",
        "name", "naam", "\u0928\u093e\u092e", "team", "product", "products",
        "\u0909\u0924\u094d\u092a\u093e\u0926", "\u092a\u094d\u0930\u094b\u0921\u0915\u094d\u091f", "\u092a\u094d\u0930\u094b\u0921\u0915\u094d\u091f\u094d\u0938",
        "offering", "offerings", "page", "webpage", "menu", "list", "options",
        "supported", "supports", "supporting", "includes", "including", "works", "working",
        "meaning", "mean", "explain", "definition", "matlab", "\u092e\u0924\u0932\u092c", "\u0905\u0930\u094d\u0925",
        "reach", "\u092a\u0939\u0941\u0902\u091a", "\u092a\u0939\u0941\u0901\u091a",
        "bata", "batao", "bataiye", "bare", "baare", "please", "kindly",
        "\u092c\u0924\u093e", "\u092c\u0924\u093e\u0913", "\u092c\u0924\u093e\u0907\u090f", "\u092a\u0947\u091c",
        "\u0915\u094c\u0928", "\u0915\u093f\u0938\u0928\u0947", "\u0938\u0902\u0938\u094d\u0925\u093e\u092a\u0915",
        "\u0628\u0627\u0646\u06cc", "\u06a9\u0648\u0646", "\u06a9\u06d2", "\u06c1\u06d2",
    )
)


_DEVANAGARI_SKELETON_MAP = {
    "\u0915": "k", "\u0916": "k", "\u0917": "g", "\u0918": "g", "\u0919": "n",
    "\u091a": "c", "\u091b": "c", "\u091c": "j", "\u091d": "j", "\u091e": "n",
    "\u091f": "t", "\u0920": "t", "\u0921": "d", "\u0922": "d", "\u0923": "n",
    "\u0924": "t", "\u0925": "t", "\u0926": "d", "\u0927": "d", "\u0928": "n",
    "\u092a": "p", "\u092b": "f", "\u092c": "b", "\u092d": "b", "\u092e": "m",
    "\u092f": "y", "\u0930": "r", "\u0932": "l", "\u0935": "v",
    "\u0936": "s", "\u0937": "s", "\u0938": "s", "\u0939": "h",
    "\u0902": "n",
    "\u095c": "r", "\u095d": "r", "\u0958": "k", "\u0959": "k", "\u095a": "g",
    "\u095b": "j", "\u095e": "f",
}


def phonetic_skeleton(term: str) -> str:
    """Reduce a Devanagari or Latin token to a script-independent consonant skeleton."""
    lowered = (term or "").casefold()
    if any("\u0900" <= ch <= "\u097f" for ch in lowered):
        out = []
        idx = 0
        while idx < len(lowered):
            pair = lowered[idx : idx + 2]
            if pair in _DEVANAGARI_SKELETON_MAP:
                out.append(_DEVANAGARI_SKELETON_MAP[pair])
                idx += 2
                continue
            ch = lowered[idx]
            if ch in _DEVANAGARI_SKELETON_MAP:
                out.append(_DEVANAGARI_SKELETON_MAP[ch])
            elif not ("\u0900" <= ch <= "\u097f") and ch.isalnum():
                out.append(ch)
            idx += 1
        skeleton = "".join(out)
    else:
        skeleton = re.sub(r"[ts]ion", "sn", lowered)
        skeleton = skeleton.replace("ph", "f").replace("sh", "s").replace("ch", "c")
        skeleton = skeleton.replace("th", "t").replace("dh", "d")
        skeleton = re.sub(r"c(?=[eiy])", "s", skeleton)
        skeleton = re.sub(r"g(?=[ei])", "j", skeleton)
        skeleton = skeleton.replace("c", "k").replace("q", "k").replace("w", "v")
        skeleton = skeleton.replace("x", "ks").replace("z", "j")
        skeleton = "".join(ch for ch in skeleton if ch not in "aeiou")
    return re.sub(r"(.)\1+", r"\1", skeleton)


def cross_script_phonetic_match(
    term: str, candidates: set[str], *, allow_same_script_exact: bool = False
) -> bool:
    """Match noisy/cross-script ASR tokens to candidate KB terms via phonetic skeletons."""
    term_is_dev = any("\u0900" <= ch <= "\u097f" for ch in term)
    term_skel = phonetic_skeleton(term)
    if len(term_skel) < 2:
        return False
    for candidate in candidates:
        cand_is_dev = any("\u0900" <= ch <= "\u097f" for ch in candidate)
        if term_is_dev == cand_is_dev and not allow_same_script_exact:
            continue
        cand_skel = phonetic_skeleton(candidate)
        if len(cand_skel) < 2:
            continue
        if len(term_skel) >= (3 if term_is_dev == cand_is_dev else 2) and term_skel == cand_skel:
            return True
        if term_is_dev != cand_is_dev and len(term_skel) >= 4 and len(cand_skel) >= 4:
            if SequenceMatcher(None, term_skel, cand_skel).ratio() >= 0.74:
                return True
    return False


def query_mentions_phonetic_identity(query: str, identity: str) -> bool:
    """Detect a spoken/transliterated form of a runtime tenant identity.

    Compare short contiguous token windows rather than embedding any company
    aliases in code. This catches ASR forms that split one spoken name into
    multiple Devanagari words while keeping the match bounded to the tenant
    identity supplied by the caller.
    """
    query_words = _WORD_RE.findall(_repair_legacy_utf8(str(query or "").casefold()))
    identity_words = _WORD_RE.findall(_repair_legacy_utf8(str(identity or "").casefold()))
    if not query_words or not identity_words:
        return False
    identity_skeleton = phonetic_skeleton(" ".join(identity_words))
    if len(identity_skeleton) < 5:
        return False
    min_width = max(1, len(identity_words) - 1)
    max_width = min(len(query_words), len(identity_words) + 2)
    for width in range(min_width, max_width + 1):
        for start in range(0, len(query_words) - width + 1):
            candidate = " ".join(query_words[start : start + width])
            candidate_skeleton = phonetic_skeleton(candidate)
            if len(candidate_skeleton) < 5:
                continue
            if candidate_skeleton == identity_skeleton:
                return True
            if SequenceMatcher(None, candidate_skeleton, identity_skeleton).ratio() >= 0.76:
                return True
    return False


def _knowledge_terms(value: str) -> set[str]:
    """Return informative Latin/Hinglish, numeric, and Devanagari terms."""
    terms = set()
    value = _repair_legacy_utf8(value or "")
    for raw in _WORD_RE.findall(value.casefold()):
        term = raw.strip("'")
        if len(term) > 1 and term not in _RETRIEVAL_STOPWORDS:
            terms.add(term)
    return terms


def query_needs_tenant_identity_context(value: str) -> bool:
    """Identify organization-fact queries that benefit from the resolved tenant name."""
    terms = _knowledge_terms(value)
    identity_fact_terms = _FOUNDER_QUERY_TERMS | _LOCATION_QUERY_TERMS
    return bool(terms.intersection(identity_fact_terms))


def query_is_leadership_question(value: str) -> bool:
    """Identify leadership queries so separately chunked verified identities are retained."""
    return bool(_knowledge_terms(value).intersection(_FOUNDER_QUERY_TERMS))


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
_FOLLOW_UP_MARKERS |= frozenset({
    "kitna", "kitne", "kitni", "milta", "milti", "milega", "milegi", "kaam", "madad",
    "what", "about", "same", "else", "also", "and", "bhi", "phir", "aur",
    "\u0915\u093f\u0924\u0928\u093e", "\u0915\u093f\u0924\u0928\u0947", "\u0915\u093f\u0924\u0928\u0940",
    "\u092e\u093f\u0932\u0924\u093e", "\u092e\u093f\u0932\u0924\u0940", "\u092e\u093f\u0932\u0947\u0917\u093e",
    "\u0915\u093e\u092e", "\u092e\u0926\u0926", "\u0906\u092a\u0915\u0947", "\u0906\u092a\u0915\u0940",
})
_SOCIAL_ONLY_TURNS = frozenset(_repair_legacy_utf8(term) for term in _SOCIAL_ONLY_TURNS)
_FOLLOW_UP_MARKERS = frozenset(_repair_legacy_utf8(term) for term in _FOLLOW_UP_MARKERS)


def should_skip_knowledge_retrieval(query: str) -> bool:
    """Skip database retrieval only for exact social turns, never for business questions."""
    normalized = re.sub(r"[^\w\s]", " ", _repair_legacy_utf8(query or "").casefold(), flags=re.UNICODE)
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
    latest = _repair_legacy_utf8(str(messages[latest_index].get("content") or "")).strip()
    terms = _knowledge_terms(latest)
    marker_present = bool(terms.intersection(_FOLLOW_UP_MARKERS))
    short_referential_turn = len(terms) <= 2 and bool(terms)
    if len(terms) > 10 or not (marker_present or short_referential_turn):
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
    """Chunk at paragraph/FAQ boundaries where possible, with bounded overlap."""
    normalized = re.sub(r"\s+", " ", normalize_extracted_text(raw_text or "")).strip()
    if not normalized:
        return []
    # Keep Q/A records and headed sections intact when they fit. Only split an
    # individual oversized section with the sliding-window fallback.
    sections = re.split(r"(?=(?:FAQ question:|Question:|Q:|Heading\s*\d*:|Section:))", normalized, flags=re.I)
    if len(sections) > 1:
        chunks = []
        current = ""
        for section in sections:
            section = section.strip()
            if not section:
                continue
            if len(section) > chunk_size:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.extend(chunk_text(section, chunk_size=chunk_size, overlap=overlap))
            elif current and len(current) + 1 + len(section) <= chunk_size:
                current = f"{current} {section}"
            else:
                if current:
                    chunks.append(current)
                current = section
        if current:
            chunks.append(current)
        return chunks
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
    value = _repair_legacy_utf8((value or "").replace("\x00", ""))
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
            # Keep an explicit segment for every physical page (including
            # image-only pages) so page numbering and coverage are auditable.
            segments.append({
                "text": page_text,
                "metadata": {"format": "pdf", "page_number": page_number,
                             "empty_page": not bool(page_text)},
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
        document.chunk_count = 0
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
    query = _repair_legacy_utf8(query or "")
    contextual_match = re.search(
        r"Recent conversation context:\s*(.*?)\s*Follow-up question:\s*(.*)$",
        query,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if contextual_match:
        context_text, latest_question = contextual_match.groups()
        latest_terms = _knowledge_terms(latest_question)
        context_tokens = [
            token.casefold().strip("'")
            for token in _WORD_RE.findall(_repair_legacy_utf8(context_text))
            if len(token.strip("'")) > 1 and token.casefold().strip("'") not in _RETRIEVAL_STOPWORDS
        ]
        # Recent turns help resolve short references; cap their contribution so
        # an older conversational topic cannot swamp the caller's new question.
        context_terms = list(dict.fromkeys(reversed(context_tokens[-6:])))
        context_term_set = set(context_terms)
        query_terms = latest_terms | context_term_set if len(latest_terms) <= 5 else latest_terms
        query = " ".join([latest_question, *context_terms])
    else:
        latest_terms = set()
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
    # Include document metadata in candidate selection too: FAQ/Product labels
    # and page titles can carry the caller's terms even when chunk prose does not.
    lexical_conditions = [
        f"(kc.content ILIKE :term_{index} OR kd.title ILIKE :term_{index} "
        f"OR kd.source_type ILIKE :term_{index})"
        for index, _ in enumerate(sorted(search_terms))
    ]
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
                # Retrieve a wider candidate pool for noisy/colloquial speech
                # spelling drift; lexical/fuzzy scoring below still gates hits.
                "max_vector_distance": max(0.0, min(1.0, 1.0 - min(similarity_threshold, 0.15))),
                "candidate_limit": candidate_limit,
                **lexical_params,
            },
        )
        mappings = getattr(result, "mappings", None)
        if not callable(mappings):
            raise TypeError("database execute result does not expose mappings()")
        mapped_result = mappings()
        all_rows = getattr(mapped_result, "all", None)
        if not callable(all_rows):
            raise TypeError("database mapping result does not expose all()")
        rows = all_rows()
        if not isinstance(rows, (list, tuple)) or any(not isinstance(row, Mapping) for row in rows):
            raise TypeError("database result rows are not mapping objects")
        if not rows:
            try:
                fallback_result = await db.execute(
                    text(
                        """
                        SELECT kc.content, kc.metadata_json, kc.document_id, kd.title,
                               kd.source_type, kd.source_url,
                               1 - (kc.embedding <=> :embedding) AS semantic_similarity
                        FROM knowledge_chunks kc
                        JOIN knowledge_documents kd ON kd.id = kc.document_id
                        WHERE kc.tenant_id = :tenant_id
                          AND kd.tenant_id = :tenant_id
                          AND kd.status = :processed_status
                        ORDER BY kc.embedding <=> :embedding
                        LIMIT :candidate_limit
                        """
                    ),
                    {
                        "embedding": embedding_literal,
                        "tenant_id": str(tenant_id),
                        "processed_status": KnowledgeStatus.PROCESSED.value,
                        "candidate_limit": candidate_limit,
                    },
                )
                fb_mappings = getattr(fallback_result, "mappings", None)
                fb_all = getattr(fb_mappings(), "all", None) if callable(fb_mappings) else None
                fb_rows = fb_all() if callable(fb_all) else []
                if isinstance(fb_rows, (list, tuple)) and all(isinstance(r, Mapping) for r in fb_rows):
                    rows = fb_rows
            except Exception:
                pass
    except Exception as exc:
        logger.warning(
            "knowledge_retrieval_failed", tenant_id=str(tenant_id),
            **sanitized_exception_diagnostics(exc), stage="execute_or_result_mapping",
            query_term_count=len(query_terms), candidate_chunk_count=0, retrieved_chunk_count=0,
            source_ids=[], retrieval_duration_ms=round((time.perf_counter() - started_at) * 1000, 1),
        )
        raise
    scored = []
    for row in rows:
        content = str(row.get("content") or "")
        content_words = [
            raw.strip("'") for raw in _WORD_RE.findall(_repair_legacy_utf8(content).casefold()) if raw.strip("'")
        ]
        content_terms = _knowledge_terms(content)
        title_terms = _knowledge_terms(str(row.get("title") or ""))
        source_type_term = str(row.get("source_type") or "").strip().casefold()
        matchable_terms = set(content_terms) | title_terms
        matchable_terms.update(
            content_words[idx] + content_words[idx + 1]
            for idx in range(len(content_words) - 1)
            if len(content_words[idx]) >= 2 and len(content_words[idx + 1]) >= 2
        )
        if source_type_term:
            matchable_terms.add(source_type_term)
        matchable_stems = {
            cand[:-1] if len(cand) >= 4 and cand.endswith("s") else cand
            for cand in matchable_terms
        }
        matched_terms = {
            term for term, aliases in expanded_terms.items()
            if aliases.intersection(matchable_terms)
        }
        if matchable_terms:
            for term in query_terms.difference(matched_terms):
                # Dynamic fuzzy + phonetic token matching catches ASR/cross-script
                # spelling variants without embedding any hardcoded business aliases.
                term_stem = term[:-1] if len(term) >= 4 and term.endswith("s") else term
                if term_stem in matchable_stems or (
                    len(term) >= 4 and any(
                        SequenceMatcher(None, term, candidate).ratio() >= 0.72
                        for candidate in matchable_terms if len(candidate) >= 4
                    )
                ) or cross_script_phonetic_match(term, matchable_terms, allow_same_script_exact=True):
                    matched_terms.add(term)
        combined_score = len(matched_terms) / len(query_terms)
        matched_latest = matched_terms.intersection(latest_terms) if latest_terms else matched_terms
        latest_score = (len(matched_latest) / len(latest_terms)) if latest_terms else combined_score
        lexical_score = max(combined_score, latest_score)
        latest_specific = latest_terms.difference(_GENERIC_RETRIEVAL_TERMS) if latest_terms else set()
        query_specific = query_terms.difference(_GENERIC_RETRIEVAL_TERMS)
        # For scoped company questions the subject name may be omitted from
        # KB prose (or split/misheard by ASR). Require evidence for the intent
        # category, not an exact repetition of the tenant name in every chunk.
        intent_terms = query_terms.intersection(
            _SERVICE_QUERY_TERMS | _FOUNDER_QUERY_TERMS | _PLATFORM_QUERY_TERMS
            | _SOLUTION_QUERY_TERMS | _WEBSITE_QUERY_TERMS | _INFO_QUERY_TERMS
            | _LOCATION_QUERY_TERMS
        )
        specific_terms = latest_specific or intent_terms or query_specific
        # ASR-heavy service/founder questions often contain several dynamic
        # organization tokens that are absent from descriptive KB prose.
        # Require at least one informative overlap, not half of every entity
        # token; tenant/status scoping and the lexical/vector gates still apply.
        minimum_specific_matches = 1 if specific_terms else 0
        semantic_score = float(row.get("semantic_similarity") or 0.0)
        lexical_supported = (
            bool(matched_terms)
            # Cross-script/noisy questions often retain only one strong
            # founder/location/product cue after tokenization. Keep the
            # informative-overlap requirement above, but don't reject that
            # cue solely because unrelated transliterated filler lowered the
            # whole-query ratio.
            and lexical_score >= min(similarity_threshold, 0.15)
            and len(matched_terms.intersection(specific_terms)) >= minimum_specific_matches
        )
        semantic_supported = semantic_score >= max(0.66, similarity_threshold + 0.25)
        if not lexical_supported and not semantic_supported:
            continue
        scored.append({
            "content": content,
            "score": round(max(lexical_score, semantic_score * 0.75), 4),
            "semantic_score": semantic_score,
            "document_title": row.get("title"),
            "document_id": row.get("document_id"),
            "source_type": row.get("source_type"),
            "source_url": _safe_source_url(row.get("source_url")),
            "source_metadata": _source_metadata(row.get("metadata_json")),
        })
    scored.sort(key=lambda item: (item["score"], item["semantic_score"]), reverse=True)
    retrieved = scored[:max(1, top_k)]
    if not retrieved:
        try:
            empty_processed_result = await db.execute(
                select(func.count(KnowledgeDocument.id)).where(
                    KnowledgeDocument.tenant_id == tenant_id,
                    KnowledgeDocument.status == KnowledgeStatus.PROCESSED.value,
                    KnowledgeDocument.chunk_count == 0,
                )
            )
            scalar_one = getattr(empty_processed_result, "scalar_one", None)
            empty_processed_count = int((scalar_one() if callable(scalar_one) else 0) or 0)
        except Exception as exc:
            logger.warning(
                "knowledge_empty_document_diagnostic_failed", tenant_id=str(tenant_id),
                **sanitized_exception_diagnostics(exc), stage="empty_chunk_count",
            )
            empty_processed_count = 0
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
