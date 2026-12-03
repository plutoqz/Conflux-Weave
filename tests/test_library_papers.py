import asyncio
import io
import json
from types import SimpleNamespace

from pypdf import PdfWriter

from conflux_weave.documents import DocumentSegment, LocalDocumentImporter
from conflux_weave.library_papers import (
    HttpResponse,
    OpenAccessPdfFetcher,
    OpenAlexSearchAdapter,
    PaperRecord,
    PdfCandidate,
    PdfFetchResult,
    SourceSearchResult,
    UnpaywallResolver,
    arxiv_record,
    merge_and_rank,
)
from conflux_weave.paper_discovery import ArxivPaper
from conflux_weave.runtime import LocalArtifactStore, SQLiteRuntimeRepository
from conflux_weave.server import LibraryBatchRequest, LibraryPaperRequest, LibraryRestoreRequest, WorkerLoop, create_app


class StaticTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, *, headers, timeout_seconds):
        self.urls.append(url)
        return self.responses.pop(0)


class PassiveRuntime:
    executor_id = "passive@v1"
    task_kinds = ("paper_discovery",)

    def work_once(self, **kwargs):
        return None


def route(app, path):
    return next(item.endpoint for item in app.routes if item.path == path)


def paper(**overrides):
    values = {
        "paper_id": "paper-1",
        "title": "Geospatial Agents for Disaster Response",
        "summary": "Agents use geospatial tools for disaster response.",
        "authors": ("A. Researcher",),
        "year": 2025,
        "published": "2025-01-01",
        "updated": None,
        "venue": "GIScience",
        "doi": "10.1000/example",
        "arxiv_id": None,
        "openalex_id": "W1",
        "sources": ("openalex",),
        "landing_urls": ("https://openalex.org/W1",),
        "pdf_candidates": (PdfCandidate("https://example.org/paper.pdf", "openalex_best_oa"),),
        "topics": ("Geospatial Artificial Intelligence",),
        "cited_by_count": 8,
        "is_oa": True,
    }
    values.update(overrides)
    return PaperRecord(**values)


def test_openalex_maps_metadata_oa_and_abstract(tmp_path):
    payload = {
        "results": [{
            "id": "https://openalex.org/W1",
            "doi": "https://doi.org/10.1000/EXAMPLE",
            "title": "Geospatial Agents",
            "publication_year": 2025,
            "publication_date": "2025-02-03",
            "authorships": [{"author": {"display_name": "A. Researcher"}}],
            "abstract_inverted_index": {"Agent": [0], "mapping": [1]},
            "primary_location": {"landing_page_url": "https://example.org/article", "source": {"display_name": "GIScience"}},
            "best_oa_location": {"pdf_url": "https://example.org/paper.pdf", "license": "cc-by"},
            "open_access": {"is_oa": True},
            "primary_topic": {"display_name": "Geospatial AI"},
            "topics": [],
            "cited_by_count": 12,
            "ids": {"arxiv": "https://arxiv.org/abs/2501.00001"},
        }]
    }
    transport = StaticTransport([HttpResponse(200, json.dumps(payload).encode(), {"Content-Type": "application/json"}, "https://api.openalex.org/works")])
    result = OpenAlexSearchAdapter(LocalArtifactStore(tmp_path / "artifacts"), transport=transport).search("geospatial agents")

    assert len(result.papers) == 1
    item = result.papers[0]
    assert item.doi == "10.1000/example"
    assert item.arxiv_id == "2501.00001"
    assert item.summary == "Agent mapping"
    assert item.pdf_candidates[0].license == "cc-by"


def test_openalex_retries_only_retryable_http_status(tmp_path):
    payload = {"results": []}
    transport = StaticTransport([
        HttpResponse(503, b"busy", {"Content-Type": "text/plain", "Retry-After": "0"}, "https://api.openalex.org/works"),
        HttpResponse(200, json.dumps(payload).encode(), {"Content-Type": "application/json"}, "https://api.openalex.org/works"),
    ])
    delays = []

    result = OpenAlexSearchAdapter(LocalArtifactStore(tmp_path / "artifacts"), transport=transport, sleep=delays.append).search("geospatial agents")

    assert result.papers == ()
    assert len(transport.urls) == 2
    assert delays == [0.0]


def test_openalex_uses_deterministic_doi_filter(tmp_path):
    transport = StaticTransport([HttpResponse(200, b'{"results":[]}', {"Content-Type": "application/json"}, "https://api.openalex.org/works")])

    OpenAlexSearchAdapter(LocalArtifactStore(tmp_path / "artifacts"), transport=transport).search("10.1000/example")

    assert "filter=doi%3A10.1000%2Fexample" in transport.urls[0]
    assert "search=" not in transport.urls[0]


def test_unpaywall_returns_only_pdf_locations(tmp_path):
    payload = {"best_oa_location": {"url_for_pdf": "https://repo.example/paper.pdf", "license": "cc-by"}, "oa_locations": [{"url": "https://example.org/landing"}]}
    transport = StaticTransport([HttpResponse(200, json.dumps(payload).encode(), {"Content-Type": "application/json"}, "https://api.unpaywall.org/v2/10.1000/example")])

    candidates = UnpaywallResolver(LocalArtifactStore(tmp_path / "artifacts"), email="researcher@example.org", transport=transport).resolve("10.1000/example")

    assert candidates == (PdfCandidate("https://repo.example/paper.pdf", "unpaywall", "cc-by"),)


def test_merge_uses_doi_and_keeps_all_sources():
    openalex = paper()
    arxiv = paper(paper_id="paper-2", doi="10.1000/example", openalex_id=None, arxiv_id="2501.00001v2", sources=("arxiv",), venue="arXiv", cited_by_count=0)

    result = merge_and_rank([openalex, arxiv], query_terms=("geospatial", "agents"), max_results=10)

    assert len(result) == 1
    assert result[0].sources == ("openalex", "arxiv")
    assert result[0].arxiv_id == "2501.00001v2"
    assert result[0].openalex_id == "W1"


def test_search_returns_partial_when_one_source_fails(tmp_path, monkeypatch):
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)

    class GoodOpenAlex:
        def __init__(self, *args, **kwargs):
            pass

        def search(self, query, **kwargs):
            return SourceSearchResult("openalex", query, (paper(),), False, "artifact-1")

    class BadArxiv:
        def __init__(self, *args, **kwargs):
            pass

        def search(self, query, **kwargs):
            raise RuntimeError("arXiv unavailable")

    monkeypatch.setattr("conflux_weave.server.OpenAlexSearchAdapter", GoodOpenAlex)
    monkeypatch.setattr("conflux_weave.server.ArxivSearchAdapter", BadArxiv)
    runtime = PassiveRuntime()
    app = create_app(repository, runtime, worker=WorkerLoop(runtime, interval_seconds=10))
    response = asyncio.run(route(app, "/api/v1/library/papers/search")("geospatial agents", 10, "openalex,arxiv", None, None, False, "relevance"))

    assert response["status"] == "partial"
    assert len(response["items"]) == 1
    assert {item["source"]: item["status"] for item in response["sources"]} == {"openalex": "success", "arxiv": "failed"}


def test_blank_pdf_is_retained_as_parse_failed(tmp_path, monkeypatch):
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(buffer)
    content = buffer.getvalue()
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)

    class BlankFetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, candidates):
            return PdfFetchResult(content, "https://example.org/paper.pdf", "fixture", "artifact-fixture", 1)

    monkeypatch.setattr("conflux_weave.server.OpenAccessPdfFetcher", BlankFetcher)
    runtime = PassiveRuntime()
    app = create_app(repository, runtime, worker=WorkerLoop(runtime, interval_seconds=10))
    response = asyncio.run(route(app, "/api/v1/library/papers")(LibraryPaperRequest(action="fulltext", paper=paper().as_dict())))

    assert response.status_code == 422
    registry = json.loads((tmp_path / "db" / "library-registry.json").read_text(encoding="utf-8"))
    assert registry[0]["status"] == "parse_failed"
    assert registry[0]["document_id"].startswith("document-sha256-")


def test_arxiv_record_preserves_version_but_identity_uses_base_id():
    item = arxiv_record(ArxivPaper("2501.00001v3", "Title", "Summary", ("A",), "2025-01-01", "2025-02-01", "https://arxiv.org/abs/2501.00001v3", "https://arxiv.org/pdf/2501.00001v3", ("cs.AI",)))

    assert item.arxiv_id == "2501.00001v3"
    assert item.paper_id.startswith("paper-arxiv-2501.00001")


def test_pdf_redirect_to_private_network_is_rejected_before_following(tmp_path):
    transport = StaticTransport([HttpResponse(302, b"", {"Location": "http://127.0.0.1/private.pdf"}, "https://1.1.1.1/paper.pdf")])
    fetcher = OpenAccessPdfFetcher(LocalArtifactStore(tmp_path / "artifacts"), transport=transport)

    try:
        fetcher.fetch((PdfCandidate("https://1.1.1.1/paper.pdf", "fixture"),))
    except Exception as exc:
        assert "所有合法开放全文地址均获取失败" in str(exc)
        assert exc.artifact_id.startswith("artifact-sha256-")
        assert exc.details[0]["source"] == "fixture"
    else:
        raise AssertionError("private redirect was followed")
    assert transport.urls == ["https://1.1.1.1/paper.pdf"]


def test_ranker_rejects_weak_matches_for_multi_concept_query():
    unrelated = paper(title="Navigating the Future", summary="A general editorial.", topics=("Editorial",))

    result = merge_and_rank([unrelated], query_terms=("quantum", "banana", "cadastral", "agents"), max_results=10)

    assert result == ()


def test_required_concept_anchors_reject_partial_topic_match():
    partial = paper(title="Geospatial Semantics", summary="Spatial information systems.", topics=("Geospatial AI",))
    relevant = paper(paper_id="paper-2", doi="10.1000/relevant", openalex_id="W2", title="An Autonomous Geospatial Agent", summary="An agent for GIS tasks.")

    result = merge_and_rank([partial, relevant], query_terms=("geospatial", "agent", "spatial"), required_terms=("geospatial", "agent"), max_results=10)

    assert [item.paper_id for item in result] == ["paper-2"]


def test_concept_groups_accept_synonyms_but_require_every_concept():
    partial = paper(title="Geospatial Semantics", summary="Spatial information systems.", topics=("Geospatial AI",))
    relevant = paper(paper_id="paper-2", doi="10.1000/relevant", openalex_id="W2", title="An Autonomous GIS Agent", summary="An agent for spatial analysis.")

    result = merge_and_rank([partial, relevant], query_terms=("geospatial", "agent"), required_concepts=(("geographic", "geospatial", "gis"), ("agent", "agentic", "autonomous")), max_results=10)

    assert [item.paper_id for item in result] == ["paper-2"]


def test_concept_groups_normalize_singular_and_plural_terms():
    relevant = paper(title="An Autonomous GIS Agent", summary="A framework for mapping tasks.")

    result = merge_and_rank([relevant], query_terms=("gis", "agent"), required_concepts=(("geospatial ai", "gis"), ("autonomous agents",)), max_results=10)

    assert result == (relevant,)


def test_library_search_uses_latin_word_boundaries_and_returns_snippet(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)
    importer = LocalDocumentImporter(store)
    rows = []
    for name, text in (
        ("actual.md", "UReCoM is a user-relayed context manipulation attack."),
        ("nature.md", "Published in Nature Communications."),
        ("compute.md", "We ensure computational efficiency."),
    ):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        document = importer.import_path(path)
        rows.append({"relative_path": name, "document_id": document.document_id, "source_snapshot_id": document.source_snapshot.source_id, "segments_artifact_id": document.segments_artifact.artifact_id, "status": "knowledge_ready", "segment_count": len(document.segments)})
    rows.extend((
        {"relative_path": "indexing.pdf", "document_id": "document-indexing", "status": "indexing"},
        {"relative_path": "index-failed.pdf", "document_id": "document-index-failed", "status": "index_failed"},
    ))
    registry = tmp_path / "db" / "library-registry.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps(rows), encoding="utf-8")
    runtime = PassiveRuntime()
    app = create_app(repository, runtime, worker=WorkerLoop(runtime, interval_seconds=10))

    response = asyncio.run(route(app, "/api/v1/library/search")("UReCoM", "", 0, 30))

    assert response["total"] == 1
    assert response["items"][0]["title"] == "actual"
    assert "UReCoM" in response["items"][0]["match_snippet"]
    overview = asyncio.run(route(app, "/api/v1/library")())
    assert all("searchable_text" not in item for item in overview["items"])
    assert overview["imported"] == 0
    assert overview["index_available"] is False
    assert next(item for item in overview["items"] if item["title"] == "actual")["status"] == "index_unavailable"
    assert overview["processing"] == 1
    assert overview["failed"] == 1


def test_fulltext_import_becomes_knowledge_ready_only_after_incremental_index(tmp_path, monkeypatch):
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)
    artifact = SimpleNamespace(artifact_id="artifact-fixture")
    segment = DocumentSegment("document-sha256-fixture:segment-0001", "document-sha256-fixture", 1, "UReCoM agent safety content. " * 20, {"page": 1})
    imported = SimpleNamespace(document_id="document-sha256-fixture", source_snapshot=SimpleNamespace(source_id="document-sha256-fixture"), source_artifact=artifact, segments_artifact=artifact, segments=(segment,))

    class FixtureFetcher:
        def __init__(self, *args, **kwargs):
            pass

        def fetch(self, candidates):
            return PdfFetchResult(b"%PDF fixture", "https://example.org/paper.pdf", "fixture", "artifact-fetch", 1)

    class FixtureImporter:
        def __init__(self, *args, **kwargs):
            pass

        def import_path(self, path, **kwargs):
            return imported

    class FixturePipeline:
        def __init__(self):
            self.documents = ()

        def add_documents(self, documents, **kwargs):
            self.documents = documents
            return {"status": "published", "added_count": len(documents), "embedding_artifacts": [{"request": "a", "response": "b"}]}

    monkeypatch.setattr("conflux_weave.server.OpenAccessPdfFetcher", FixtureFetcher)
    monkeypatch.setattr("conflux_weave.server.LocalDocumentImporter", FixtureImporter)
    pipeline = FixturePipeline()
    runtime = PassiveRuntime()
    app = create_app(repository, runtime, worker=WorkerLoop(runtime, interval_seconds=10), retrieval_pipeline=pipeline)

    response = asyncio.run(route(app, "/api/v1/library/papers")(LibraryPaperRequest(action="fulltext", paper=paper().as_dict())))

    assert response["status"] == "knowledge_ready"
    assert pipeline.documents[0].document_id.endswith("segment-0001")
    registry = json.loads((tmp_path / "db" / "library-registry.json").read_text(encoding="utf-8"))
    assert registry[0]["status"] == "knowledge_ready"


def test_library_restore_exposes_version_recovery_action(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)
    registry = tmp_path / "db" / "library-registry.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps([{
        "document_id": "document-1",
        "relative_path": "paper.pdf",
        "status": "index_failed",
        "versions": [{"status": "knowledge_ready", "segments_artifact_id": "artifact-sha256-old"}],
    }]), encoding="utf-8")
    app = create_app(repository, PassiveRuntime(), worker=WorkerLoop(PassiveRuntime(), interval_seconds=10))
    restore = next(item.endpoint for item in app.routes if item.path == "/api/v1/library/documents/{document_id}/restore")
    result = asyncio.run(restore("document-1", LibraryRestoreRequest(version_index=0)))
    assert result["status"] == "knowledge_ready"
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert saved[0]["segments_artifact_id"] == "artifact-sha256-old"


def test_library_batch_remove_calls_pipeline_and_marks_rows(tmp_path):
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)
    registry = tmp_path / "db" / "library-registry.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps([{"document_id": "document-1", "status": "knowledge_ready", "segments_artifact_id": ""}]), encoding="utf-8")

    class Pipeline:
        def remove_documents(self, ids):
            return {"deleted_count": len(ids)}

    pipeline = Pipeline()
    app = create_app(repository, PassiveRuntime(), worker=WorkerLoop(PassiveRuntime(), interval_seconds=10), retrieval_pipeline=pipeline)
    batch = next(item.endpoint for item in app.routes if item.path == "/api/v1/library/documents/batch")
    result = asyncio.run(batch(LibraryBatchRequest(action="remove", document_ids=["document-1"])))
    assert result["status"] == "parsed"
    saved = json.loads(registry.read_text(encoding="utf-8"))
    assert saved[0]["removed_from_knowledge_base"] is True


def test_search_library_papers_respects_limit_and_natural_language(tmp_path, monkeypatch):
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "db" / "runtime.sqlite3", store)

    sample_papers = tuple(
        paper(paper_id=f"paper-{i}", doi=f"10.1000/example-{i}", openalex_id=f"W{i}", title=f"Quantum Error Correction in Superconducting Circuits {i}", summary=f"Research on fault tolerance and quantum codes {i}.")
        for i in range(15)
    )

    class MockOpenAlex:
        def __init__(self, *args, **kwargs):
            pass

        def search(self, query, *, max_results=20, **kwargs):
            return SourceSearchResult("openalex", query, sample_papers[:max_results], False, "artifact-openalex")

    class MockArxiv:
        def __init__(self, *args, **kwargs):
            pass

        def search(self, query, *, max_results=20, **kwargs):
            return SourceSearchResult("arxiv", query, (), False, "artifact-arxiv")

    monkeypatch.setattr("conflux_weave.server.OpenAlexSearchAdapter", MockOpenAlex)
    monkeypatch.setattr("conflux_weave.server.ArxivSearchAdapter", MockArxiv)
    runtime = PassiveRuntime()
    app = create_app(repository, runtime, worker=WorkerLoop(runtime, interval_seconds=10))

    # Test limit=5
    response = asyncio.run(route(app, "/api/v1/library/papers/search")(
        "quantum error correction in superconducting circuits",
        max_results=None,
        sources="openalex,arxiv",
        year_from=None,
        year_to=None,
        oa_only=False,
        sort="relevance",
        limit=5,
    ))
    assert response["returned_count"] == 5
    assert len(response["items"]) == 5

    # Test natural language Chinese query without chat service doesn't 503 and uses heuristic fallback
    cjk_response = asyncio.run(route(app, "/api/v1/library/papers/search")(
        "我想了解超导量子比特中的容错量子纠错码研究进展",
        max_results=None,
        sources="openalex,arxiv",
        year_from=None,
        year_to=None,
        oa_only=False,
        sort="relevance",
        limit=10,
    ))
    assert cjk_response["status"] in {"success", "partial", "no_results"}
    assert cjk_response["query_understanding"]["status"] == "heuristic_fallback"


def test_arxiv_search_caps_provider_request_without_rejecting_display_limit(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from conflux_weave.paper_discovery import ARXIV_MAX_RESULTS

    requested = []
    item = ArxivPaper("2501.00001", "Quantum error correction", "Results on quantum error correction.", ("A",), "2025-01-01", "2025-01-02", "https://arxiv.org/abs/2501.00001", "https://arxiv.org/pdf/2501.00001", ("quant-ph",))

    class CappedArxiv:
        def __init__(self, store):
            pass

        def search(self, query, *, max_results):
            requested.append(max_results)
            if max_results > ARXIV_MAX_RESULTS:
                raise ValueError("max_results exceeds provider limit")
            return SimpleNamespace(papers=(item,), cache_hit=False)

    from types import SimpleNamespace
    monkeypatch.setattr("conflux_weave.server.ArxivSearchAdapter", CappedArxiv)
    repository = SQLiteRuntimeRepository(tmp_path / "runtime.sqlite3", LocalArtifactStore(tmp_path / "artifacts"))
    client = TestClient(create_app(repository, PassiveRuntime(), enable_worker=False))
    response = client.post("/api/v1/library/papers/search", params={"query": "2501.00001", "sources": "arxiv", "limit": 100})
    assert response.status_code == 200, response.text
    assert requested == [ARXIV_MAX_RESULTS]
    assert response.json()["items"][0]["arxiv_id"] == "2501.00001"


def test_first_document_is_indexed_without_a_seed_manifest(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from conflux_weave.indexing import LanceDBDenseIndex
    from conflux_weave.provider import ProviderHttpResponse, UrllibProviderTransport
    from conflux_weave.server import build_local_app

    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_BASE_URL", "https://fixture.example/v1")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_API_KEY", "fixture")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_MODEL", "fixture")
    calls = []

    def simulated_post(self, url, *, headers, body, timeout_seconds):
        calls.append(url)
        request = json.loads(body)
        if url.endswith("/embeddings"):
            result = {"data": [{"index": index, "embedding": [1.0, 0.0]} for index in range(len(request["input"]))]}
        else:
            assert url.endswith("/rerank")
            result = {"results": [{"index": 0, "relevance_score": 1.0}]}
        return ProviderHttpResponse(200, json.dumps(result).encode(), {})

    monkeypatch.setattr(UrllibProviderTransport, "post", simulated_post)

    def client():
        return TestClient(build_local_app(
            database=tmp_path / "runtime.sqlite3",
            artifact_root=tmp_path / "artifacts",
            workspace_root=tmp_path / "workspace",
            corpus_manifest=tmp_path / "missing-manifest.json",
            lancedb_root=tmp_path / "lancedb",
            dotenv_path=None,
            enable_worker=False,
        ))

    first = client()
    empty = first.post("/api/v1/library/search", params={"query": "soil moisture"})
    assert empty.status_code == 200, empty.text
    assert empty.json()["text_hits_count"] == 0
    assert not calls

    uploaded = first.post(
        "/api/v1/library/documents",
        params={"filename": "observations.md"},
        headers={"Content-Type": "text/markdown"},
        content=b"# Field observations\n\nMaize yield was higher with greater soil moisture.",
    )
    assert uploaded.status_code == 200, uploaded.text
    document = uploaded.json()
    assert document["status"] == "knowledge_ready"

    reopened = client()
    hit = reopened.post("/api/v1/library/search", params={"query": "soil moisture"})
    assert hit.status_code == 200, hit.text
    assert hit.json()["text_hits_count"] == 1
    assert hit.json()["fused_hits"][0]["source_snapshot_id"] == document["source_snapshot_id"]

    index_route = f"/api/v1/library/documents/{document['document_id']}/index"
    before = len(calls)
    assert reopened.post(index_route).json()["added_count"] == 0
    assert len(calls) == before

    detail = reopened.get(f"/api/v1/library/documents/{document['document_id']}").json()
    segment_id = detail["segments"][0]["segment_id"]
    index = LanceDBDenseIndex(tmp_path / "lancedb", table_name="paper_chunks")
    index.delete((segment_id,))
    repairing = client()
    overview = repairing.get("/api/v1/library").json()
    assert overview["imported"] == 0
    assert overview["items"][0]["status"] == "index_incomplete"
    assert overview["items"][0]["indexed_chunk_count"] == 0
    assert repairing.get("/api/v1/library/search", params={"status": "ready"}).json()["total"] == 0
    repair = repairing.post(index_route)
    assert repair.status_code == 200, repair.text
    assert repair.json()["added_count"] == 1
    assert repairing.get("/api/v1/library").json()["imported"] == 1


def test_seed_document_repair_embeds_only_missing_chunks_and_respects_removal(tmp_path):
    from starlette.testclient import TestClient
    from conflux_weave.hybrid_retrieval import HybridRetrievalPipeline
    from conflux_weave.indexing import LanceDBDenseIndex, load_chunks
    from conflux_weave.provider import ProviderPortError

    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(tmp_path / "runtime.sqlite3", store)
    segments = store.put_json(
        {"segments": [
            {"segment_id": "seed:1", "text": "A vector is already present.", "locator": {"page": 1}},
            {"segment_id": "seed:2", "text": "A vector is missing.", "locator": {"page": 2}},
        ]},
        producer_step_id="test",
        schema_version="conflux-weave.document-segments.v1",
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"files": [{
        "document_id": "seed",
        "relative_path": "seed.md",
        "status": "imported",
        "segments_artifact_id": segments.artifact_id,
    }]}), encoding="utf-8")
    documents = load_chunks(manifest_path, store)
    index = LanceDBDenseIndex(tmp_path / "lancedb")
    index.publish(documents[:1], ((0.0, 1.0),))
    calls = []

    def embed(texts, **kwargs):
        calls.append(texts)
        if len(calls) == 1:
            raise ProviderPortError(
                code="provider_network_failed", message="Fixture offline", retryable=True,
                recovery_action="Retry the fixture request.",
            )
        return SimpleNamespace(vectors=((1.0, 0.0),), request_artifact=segments, response_artifact=segments)

    pipeline = HybridRetrievalPipeline(documents, index, SimpleNamespace(embed=embed), None)
    client = TestClient(create_app(
        repository, PassiveRuntime(), enable_worker=False, retrieval_pipeline=pipeline,
        config_paths={"corpus_manifest": str(manifest_path)},
    ))
    route_path = "/api/v1/library/documents/seed"
    detail = client.get(route_path).json()
    assert detail["metadata"]["status"] == "index_incomplete"
    assert detail["metadata"]["indexed_chunk_count"] == 1
    assert len(detail["segments"]) == 2

    failure = client.post(route_path + "/index")
    assert failure.status_code == 502
    assert "Fixture offline" in failure.json()["message"]
    assert client.get(route_path).json()["metadata"]["status"] == "index_incomplete"
    assert client.post(route_path + "/index").json()["added_count"] == 1
    assert client.post(route_path + "/index").json()["added_count"] == 0
    assert calls == [["A vector is missing."]] * 2
    assert client.get("/api/v1/library/search", params={"status": "ready"}).json()["total"] == 1
    assert index.table.search().where("chunk_id = 'seed:1'").to_list()[0]["vector"] == [0.0, 1.0]

    removed = client.post("/api/v1/library/documents/batch", json={"action": "remove", "document_ids": ["seed"]})
    assert removed.json()["deleted_count"] == 2
    assert client.get(route_path).json()["metadata"]["status"] == "parsed"
    assert load_chunks(manifest_path, store, tmp_path / "library-registry.json") == ()

