"""REST API endpoint and end-to-end workflow tests for Project Dissection V2 & Tutor."""

from __future__ import annotations

from pathlib import Path
import tempfile
from types import SimpleNamespace

from starlette.testclient import TestClient

from conflux_weave.project_tutor.workflow import run_project_dissection_v2
from conflux_weave.runtime import LocalArtifactStore
from conflux_weave.runtime.sqlite import SQLiteRuntimeRepository
from conflux_weave.server import create_app


def test_project_dissection_v2_workflow_e2e(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "artifacts")
    project_root = tmp_path / "sample_project"
    project_root.mkdir()
    (project_root / "pyproject.toml").write_text("[project]\nname='sample-pkg'\ndependencies=['fastapi']\n", encoding="utf-8")
    (project_root / "app.py").write_text("def run():\n    return 'running'\n", encoding="utf-8")

    report = run_project_dissection_v2(
        root_path=project_root,
        project_name="Sample Project",
        artifact_store=store,
    )

    assert report.project_name == "Sample Project"
    assert report.motivations is not None
    assert len(report.dependency_cards) >= 1
    assert len(report.walkthrough_stages) == 4
    assert report.hygiene_report.hygiene_score > 50
    assert "## 一、架构设计动机逆向工程" in report.full_markdown
    assert "## 二、系统分层拓扑与核心数据流图谱" in report.full_markdown
    assert "## 三、技术栈通识教学与核心依赖原理剖析" in report.full_markdown
    assert "## 四、“自顶向下”保姆级源码精读路线导航" in report.full_markdown
    assert "## 五、“AI 编程恶习与官僚防御过当”专项深度体检诊断书" in report.full_markdown


def test_project_tutor_api_endpoints(tmp_path: Path) -> None:
    db_file = tmp_path / "tutor_api.sqlite3"
    store = LocalArtifactStore(tmp_path / "artifacts")
    repository = SQLiteRuntimeRepository(db_file, store)
    orchestrator = SimpleNamespace()
    app = create_app(repository, orchestrator)
    client = TestClient(app)

    project_root = tmp_path / "demo_project"
    project_root.mkdir()
    (project_root / "main.py").write_text("import fastapi\ndef start():\n    pass\n", encoding="utf-8")

    # 1. Test /api/v1/projects/tutor/dissect endpoint
    resp_dissect = client.post(
        "/api/v1/projects/tutor/dissect",
        json={
            "project_path": str(project_root),
            "project_name": "Demo Project",
        },
    )
    assert resp_dissect.status_code == 409, resp_dissect.text
    assert resp_dissect.json()["code"] == "project_dissection_unavailable"

    # 2. Test /api/v1/projects/tutor/hygiene-audit endpoint
    resp_audit = client.post(
        "/api/v1/projects/tutor/hygiene-audit",
        json={
            "project_path": str(project_root),
            "max_files": 50,
        },
    )
    assert resp_audit.status_code == 200, resp_audit.text
    data_audit = resp_audit.json()
    assert "hygiene_score" in data_audit
    assert "findings_by_category" in data_audit
    assert "executive_verdict" in data_audit


def test_source_guide_resolves_relative_import_and_keeps_source_locations(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    source = root / "src" / "demo"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "cli.py").write_text(
        "from .worker import run as execute\n\n"
        "def main():\n    execute()\n\n"
        "def shadowed(execute):\n    execute()\n",
        encoding="utf-8",
    )
    (source / "worker.py").write_text("\ndef run():\n    return 'done'\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project.scripts]\ndemo = 'demo.cli:main'\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_cli.py").write_text("from demo.cli import main\nmain()\n", encoding="utf-8")
    repository = SQLiteRuntimeRepository(tmp_path / "state.sqlite3", LocalArtifactStore(tmp_path / "artifacts"))
    client = TestClient(create_app(repository, SimpleNamespace(), enable_worker=False))
    registration = client.post("/api/v1/projects", json={"name": "Demo", "root_path": str(root)})
    assert registration.status_code == 200, registration.text
    project_id = registration.json()["project_id"]
    response = client.get(f"/api/v1/projects/{project_id}/source-guide")
    assert response.status_code == 200, response.text
    guide = response.json()
    assert guide["parsed_files"] == 3
    assert guide["support_files"] == 1
    assert guide["entries"] == [{"label": "demo", "location": {"path": "src/demo/cli.py", "line": 3, "symbol": "main"}}]
    assert guide["calls"] == [{
        "caller": {"path": "src/demo/cli.py", "line": 4, "symbol": "main"},
        "target": {"path": "src/demo/worker.py", "line": 2, "symbol": "run"},
        "reachable": True,
    }]
    source_file = client.get(f"/api/v1/projects/{project_id}/file", params={"path": guide["calls"][0]["target"]["path"]})
    assert source_file.json()["content"].splitlines()[1] == "def run():"
