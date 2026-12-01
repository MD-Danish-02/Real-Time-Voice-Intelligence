import json
import sys
from types import ModuleType
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services import knowledge_service as knowledge


class _Response:
    def __init__(self, body: bytes, *, content_type: str = "text/html", status_code: int = 200):
        self.body = body
        self.status_code = status_code
        self.headers = {"content-type": content_type, "content-length": str(len(body))}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def aiter_bytes(self):
        for offset in range(0, len(self.body), 13):
            yield self.body[offset:offset + 13]


class _MockClient:
    def __init__(self, responses):
        self.responses = responses
        self.requested = []

    def stream(self, method, url, headers):
        assert method == "GET"
        self.requested.append(url)
        return self.responses.get(url, _Response(b"missing", status_code=404))


@pytest.mark.asyncio
async def test_bounded_crawl_uses_sitemap_and_same_origin_links(monkeypatch):
    async def allow_public(_url):
        return _url

    monkeypatch.setattr(knowledge, "validate_public_url", allow_public)
    root = "https://example.com/"
    sitemap = "https://example.com/sitemap.xml"
    pricing = "https://example.com/pricing"
    about = "https://example.com/about"
    external = "https://outside.example/private"
    client = _MockClient({
        root: _Response(b"""<html><head><title>Example Home</title><script>secret()</script></head>
          <body><nav>Navigation noise</nav><main><h1>Welcome</h1><p>We provide cloud support.</p>
          <a href='/about'>About</a><a href='https://outside.example/private'>External</a></main></body></html>"""),
        sitemap: _Response(
            f"<urlset><url><loc>{pricing}</loc></url><url><loc>{external}</loc></url></urlset>".encode(),
            content_type="application/xml",
        ),
        pricing: _Response(b"<html><title>Pricing</title><body><p>Contact us for a quote.</p></body></html>"),
        about: _Response(b"<html><title>About</title><body><p>Our team helps customers.</p></body></html>"),
    })

    pages = await knowledge._crawl_website(client, root)

    assert [page["metadata"]["source_url"] for page in pages] == [root, pricing, about]
    assert pages[0]["metadata"]["page_title"] == "Example Home"
    assert "Navigation noise" not in pages[0]["text"]
    assert "secret()" not in pages[0]["text"]
    assert "Welcome" in pages[0]["text"]
    assert external not in client.requested
    assert len(pages) <= knowledge.WEBSITE_CRAWL_MAX_PAGES


@pytest.mark.asyncio
async def test_private_or_local_website_is_blocked_before_http_request():
    client = _MockClient({})

    pages = await knowledge._crawl_website(client, "http://127.0.0.1/")

    assert pages == []
    assert client.requested == []


def test_url_normalization_deduplicates_fragments_and_rejects_non_http():
    assert knowledge._normalized_crawl_url("https://Example.com/path#section") == "https://example.com/path"
    with pytest.raises(knowledge.UnsafeOutboundURL):
        knowledge._normalized_crawl_url("file:///etc/passwd")


def test_upload_extraction_preserves_txt_unicode_and_pdf_page_provenance(monkeypatch):
    txt, txt_segments = knowledge.extract_uploaded_document(".txt", b"\xef\xbb\xbfHeading\r\n\r\nHindi: namaste")
    assert txt == "Heading\nHindi: namaste"
    assert txt_segments[0]["metadata"] == {"format": "txt"}

    class _FakeReader:
        def __init__(self, _stream):
            self.is_encrypted = False
            self.pages = [
                SimpleNamespace(extract_text=lambda: "Services\nCloud support"),
                SimpleNamespace(extract_text=lambda: "Pricing\nContact sales"),
            ]

    fake_pypdf = ModuleType("pypdf")
    fake_pypdf.PdfReader = _FakeReader
    monkeypatch.setitem(sys.modules, "pypdf", fake_pypdf)
    pdf_text, pdf_segments = knowledge.extract_uploaded_document(".pdf", b"%PDF synthetic fixture")
    assert "[Page 1]" in pdf_text and "[Page 2]" in pdf_text
    assert [segment["metadata"]["page_number"] for segment in pdf_segments] == [1, 2]
    assert "Cloud support" in pdf_segments[0]["text"]


def test_docx_extraction_preserves_headings_bullets_and_table_rows(monkeypatch):
    class _Body:
        def iterchildren(self):
            return [SimpleNamespace(tag="{w}p", kind="heading"),
                    SimpleNamespace(tag="{w}p", kind="bullet"),
                    SimpleNamespace(tag="{w}tbl", kind="table")]

    fake_document = SimpleNamespace(element=SimpleNamespace(body=_Body()))
    fake_docx = ModuleType("docx")
    fake_docx.Document = lambda _stream: fake_document
    paragraph_module = ModuleType("docx.oxml.text.paragraph")
    paragraph_module.Paragraph = lambda child, _document: SimpleNamespace(
        text="Capabilities" if child.kind == "heading" else "Cloud security",
        style=SimpleNamespace(name="Heading 1" if child.kind == "heading" else "List Bullet"),
    )
    table_module = ModuleType("docx.table")
    table_module.Table = lambda _child, _document: SimpleNamespace(
        rows=[SimpleNamespace(cells=[SimpleNamespace(text="Plan"), SimpleNamespace(text="Availability")])]
    )
    for module_name in ("docx.oxml", "docx.oxml.text"):
        monkeypatch.setitem(sys.modules, module_name, ModuleType(module_name))
    monkeypatch.setitem(sys.modules, "docx", fake_docx)
    monkeypatch.setitem(sys.modules, "docx.oxml.text.paragraph", paragraph_module)
    monkeypatch.setitem(sys.modules, "docx.table", table_module)

    text, segments = knowledge.extract_uploaded_document(".docx", b"synthetic docx bytes")

    assert "Heading 1: Capabilities" in text
    assert "- Cloud security" in text
    assert "Plan | Availability" in text
    assert segments[0]["metadata"] == {"format": "docx"}


@pytest.mark.parametrize(
    ("source_type", "title", "content", "expected"),
    [
        ("faq", "Support availability?", "Monday to Friday.", "FAQ question: Support availability?\nFAQ answer: Monday to Friday."),
        ("product", "Secure Gateway", "SKU: SG-2; price: INR 500.", "Product: Secure Gateway\nProduct details: SKU: SG-2; price: INR 500."),
        ("service", "Cloud migration", "Includes planning and rollout.", "Service: Cloud migration\nService details: Includes planning and rollout."),
    ],
)
def test_structured_knowledge_labels_stay_attached_to_content(source_type, title, content, expected):
    formatted = knowledge.format_structured_knowledge(source_type, title, content)
    assert formatted == expected
    assert knowledge.chunk_text(formatted)


def test_empty_structured_content_remains_empty_for_failed_ingestion():
    assert knowledge.format_structured_knowledge("faq", "Question without answer", " \n ") == ""


@pytest.mark.asyncio
async def test_ingestion_chunk_metadata_keeps_page_title_and_source_url(monkeypatch):
    class _Session:
        def __init__(self):
            self.added = []

        async def commit(self):
            return None

        async def refresh(self, _document):
            return None

        async def execute(self, *_args, **_kwargs):
            return None

        def add(self, item):
            self.added.append(item)

    monkeypatch.setattr(knowledge, "embed_text", lambda _text: [0.0] * 384)
    session = _Session()
    document = SimpleNamespace(
        id=uuid4(), status="pending", chunk_count=0, error=None,
        title="Example", source_type="website", source_url="https://example.com/",
    )
    await knowledge.ingest_document(
        session,
        uuid4(),
        document,
        "Contact us for details.",
        chunk_segments=[{
            "text": "Contact us for details.",
            "metadata": {"source_url": "https://example.com/pricing", "page_title": "Pricing"},
        }],
    )

    metadata = json.loads(session.added[0].metadata_json)
    assert metadata["page_title"] == "Pricing"
    assert metadata["source_url"] == "https://example.com/pricing"
    assert metadata["title"] == "Example"
