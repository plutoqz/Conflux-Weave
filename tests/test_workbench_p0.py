import json

from starlette.testclient import TestClient

from conflux_weave.indexing import LanceDBDenseIndex
from conflux_weave.provider import ProviderHttpResponse, ProviderPortError, UrllibProviderTransport
from conflux_weave.runtime import LocalArtifactStore
from conflux_weave.server import build_local_app


def local_client(tmp_path):
    return TestClient(build_local_app(
        database=tmp_path / "runtime.sqlite3",
        artifact_root=tmp_path / "artifacts",
        workspace_root=tmp_path / "workspace",
        dotenv_path=None,
        corpus_manifest=tmp_path / "manifest.json",
        lancedb_root=tmp_path / "lancedb",
        enable_worker=False,
    ))


def upload(client, name, text):
    response = client.post("/api/v1/library/documents", params={"filename": name}, content=text.encode())
    assert response.status_code == 200, response.text
    return response.json()["document_id"]


def test_model_outage_updates_readiness_and_returns_cited_original_text(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_BASE_URL", "https://fixture.example/v1")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_API_KEY", "fixture")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_MODEL", "fixture")
    requests = []
    outage = False

    def post(self, url, *, headers, body, timeout_seconds):
        endpoint = url.rsplit("/", 1)[-1]
        requests.append(endpoint)
        if outage:
            raise ProviderPortError(
                code="provider_network_failed", message="Service unavailable", retryable=True,
                recovery_action="Retry when reachable.",
            )
        if endpoint == "completions":
            return ProviderHttpResponse(200, json.dumps({
                "id": "fixture-response", "model": "fixture",
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode(), {})
        assert endpoint == "embeddings"
        data = [{"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(json.loads(body)["input"])]
        return ProviderHttpResponse(200, json.dumps({"data": data}).encode(), {})

    monkeypatch.setattr(UrllibProviderTransport, "post", post)
    client = local_client(tmp_path)
    before = client.get("/api/v1/health/ready").json()
    assert before["status"] == "not_ready"
    assert {row["status"] for row in before["model_services"].values()} == {"untested"}
    assert requests == []
    document_id = upload(client, "findings.md", "# Field notes\n\nThe soil moisture sensor measured rainfall retention.")
    assert client.get("/api/v1/health/ready").json()["model_services"]["embedding"]["status"] == "reachable"
    probe = client.post("/api/v1/config/provider/test", json={}).json()
    assert probe["ok"] and probe["embedding"]["ok"], probe
    assert client.get("/api/v1/health/ready").json()["status"] == "ready"
    outage = True

    search = client.post("/api/v1/library/search", params={"query": "rainfall retention", "image_k": 0})
    assert search.status_code == 200, search.text
    local = search.json()
    assert local["dense_unavailable_reason"] == "provider_network_failed"
    assert "soil moisture sensor" in local["fused_hits"][0]["text"]
    status = client.get("/api/v1/health/ready").json()
    assert status["model_services"]["embedding"]["status"] == "failed"
    assert status["model_services"]["embedding"]["checked_at"]

    answer = client.post("/api/v1/chat", json={"question": "rainfall retention", "mode": "rag", "document_ids": [document_id]})
    assert answer.status_code == 200, answer.text
    result = answer.json()
    assert result["checks"]["status"] == "degraded"
    assert "soil moisture sensor" in result["content"]
    detail = client.get(f"/api/v1/library/documents/{document_id}").json()
    assert result["citations"][0]["chunk_id"] == detail["segments"][0]["segment_id"]
    assert client.get("/api/v1/health/ready").json()["model_services"]["chat"]["status"] == "failed"
    assert "rerank" not in requests


def test_reader_refreshes_newly_imported_documents_and_excludes_archived_or_deleted_sources(tmp_path, monkeypatch):
    for name in ("BASE_URL", "API_KEY", "MODEL"):
        monkeypatch.delenv(f"CONFLUX_WEAVE_PROVIDER_{name}", raising=False)
    reader = local_client(tmp_path)
    writer = local_client(tmp_path)
    first = upload(writer, "observations.md", "# Field notebook\n\nRainfall retention depends on soil moisture.")
    second = upload(writer, "measurements.md", "# Lab results\n\nRainfall retention varies among surface types.")

    def results():
        response = reader.post("/api/v1/library/search", params={"query": "rainfall retention"})
        assert response.status_code == 200, response.text
        return {item["source_snapshot_id"] for item in response.json()["fused_hits"]}

    assert results() == {first, second}
    assert writer.post(f"/api/v1/library/documents/{first}/lifecycle", json={"action": "delete"}).status_code == 200
    assert results() == {second}
    assert writer.post(f"/api/v1/library/documents/{second}/lifecycle", json={"action": "archive"}).status_code == 200
    assert results() == set()
    assert reader.get(f"/api/v1/library/documents/{first}").json()["segments"]
    assert writer.post(f"/api/v1/library/documents/{first}/lifecycle", json={"action": "restore"}).status_code == 200
    assert results() == {first}


def test_scoped_research_and_follow_up_persist_same_document_ids(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_BASE_URL", "https://fixture.example/v1")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_API_KEY", "fixture")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_MODEL", "fixture")

    def post(self, url, *, headers, body, timeout_seconds):
        assert url.endswith("/embeddings")
        data = [{"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(json.loads(body)["input"])]
        return ProviderHttpResponse(200, json.dumps({"data": data}).encode(), {})

    monkeypatch.setattr(UrllibProviderTransport, "post", post)
    client = local_client(tmp_path)
    ids = [
        upload(client, "a.md", "# Report A\n\nRainfall records."),
        upload(client, "b.md", "# Report B\n\nMoisture records."),
    ]
    empty = client.post("/api/v1/tasks/verified-research", json={
        "objective": "Compare rainfall and soil moisture.", "mode": "managed", "document_ids": [],
    })
    assert empty.status_code == 422
    submitted = client.post("/api/v1/tasks/verified-research", json={
        "objective": "Compare rainfall and soil moisture.", "mode": "managed",
        "max_subquestions": 2, "document_ids": ids,
    })
    assert submitted.status_code == 200, submitted.text
    run_id = submitted.json()["run_id"]
    runs = [run_id]
    follow_up = client.post(f"/api/v1/runs/{run_id}/follow-up", json={"question": "What is the study design?"})
    assert follow_up.status_code == 200, follow_up.text
    runs.append(follow_up.json()["run_id"])
    for run in runs:
        details = client.get(f"/api/v1/runs/{run}").json()
        assert details["research_context"]["document_ids"] == ids

    single = client.post(f"/api/v1/library/documents/{ids[0]}/research", json={"objective": "Describe the measurements."})
    assert single.status_code == 200, single.text
    details = client.get(f"/api/v1/runs/{single.json()['run_id']}").json()
    assert details["task_family"] == "verified_paper_research"
    assert details["research_context"]["document_ids"] == ids[:1]


def test_index_retry_after_restart_only_requests_chunks_not_already_committed(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_BASE_URL", "https://fixture.example/v1")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_API_KEY", "fixture")
    monkeypatch.setenv("CONFLUX_WEAVE_PROVIDER_MODEL", "fixture")
    store = LocalArtifactStore(tmp_path / "artifacts")
    segments = [
        {"segment_id": f"chapter:{page}", "text": f"Content on page {page}.", "locator": {"page": page}}
        for page in range(1, 22)
    ]
    manifest = store.put_json(
        {"segments": segments}, producer_step_id="fixture", schema_version="conflux-weave.document-segments.v1",
    )
    registry = tmp_path / "library-registry.json"
    registry.write_text(json.dumps([{
        "document_id": "chapter",
        "relative_path": "chapter.pdf",
        "status": "knowledge_ready",
        "segments_artifact_id": manifest.artifact_id,
    }]), encoding="utf-8")
    calls = []

    def post(self, url, *, headers, body, timeout_seconds):
        assert url.endswith("/embeddings")
        inputs = json.loads(body)["input"]
        calls.append(inputs)
        if len(calls) == 2:
            raise ProviderPortError(
                code="provider_network_failed", message="Fixture outage", retryable=True,
                recovery_action="Retry the remaining batch.",
            )
        data = [{"index": index, "embedding": [1.0, 0.0]} for index, _ in enumerate(inputs)]
        return ProviderHttpResponse(200, json.dumps({"data": data}).encode(), {})

    monkeypatch.setattr(UrllibProviderTransport, "post", post)
    client = local_client(tmp_path)
    route = "/api/v1/library/documents/chapter"
    interrupted = client.post(f"{route}/index")
    assert interrupted.status_code == 502, interrupted.text
    assert interrupted.json()["added_count"] == 10
    detail = client.get(route).json()["metadata"]
    assert detail["status"] == "index_incomplete"
    assert detail["indexed_chunk_count"] == 10
    assert len(json.loads(registry.read_text(encoding="utf-8"))[0]["embedding_artifacts"]) == 1
    index = LanceDBDenseIndex(tmp_path / "lancedb", table_name="paper_chunks")
    assert index.existing_chunk_ids() == {row["segment_id"] for row in segments[:10]}

    restarted = local_client(tmp_path)
    repaired = restarted.post(f"{route}/index")
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["added_count"] == 11
    assert restarted.get(route).json()["metadata"]["indexed_chunk_count"] == 21
    assert restarted.post(f"{route}/index").json()["added_count"] == 0
    texts = [row["text"] for row in segments]
    assert calls == [texts[:10], texts[10:20], texts[10:20], texts[20:]]
    index.refresh()
    assert index.existing_chunk_ids() == {row["segment_id"] for row in segments}
    assert index.table.count_rows() == len(segments)
    receipts = json.loads(registry.read_text(encoding="utf-8"))[0]["embedding_artifacts"]
    assert [json.loads(store.read_bytes_by_id(row["request"]))["request"]["input"] for row in receipts] == [texts[:10], texts[10:20], texts[20:]]
