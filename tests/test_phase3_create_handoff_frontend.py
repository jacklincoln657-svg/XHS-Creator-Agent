"""Phase 3: create_mode / handoff frontend contracts + API error shapes (no LLM)."""
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.services.research import handoff_store, session_store


STATIC = Path(__file__).resolve().parents[1] / "static"


def _read(name: str) -> str:
    return (STATIC / name).read_text(encoding="utf-8")


def test_index_has_exactly_two_core_step_links_before_advanced():
    html = _read("index.html")
    head = html.split("<details")[0]
    assert head.count('class="step"') == 2
    assert "homeQuickCreate" in head
    assert "homeAlignCreate" in head
    assert "自动化写稿" in head
    assert "创作者内容研究与社区洞察" in head
    assert "auto.html" not in head
    # 「开始创作」直达 Writer，不依赖研究流程
    assert "/static/generate.html?create_mode=direct" in head


def test_generate_url_param_priority_documented_in_script():
    html = _read("generate.html")
    # URL create_mode / mode / handoff_id decide; empty → choose
    assert "function resolveCreateMode()" in html
    assert "if (handoffIdFromUrl) return 'assisted'" in html
    assert "if (qCreateMode === 'choose'" in html
    assert "if (qMode === 'direct') return 'direct'" in html
    assert "isResearchishMode(qMode)" in html
    assert "return 'assisted'" in html
    assert "return 'choose'" in html


def test_generate_results_return_preserves_handoff_query():
    html = _read("generate_results.html")
    assert "qs.set('handoff_id', handoffId)" in html
    assert "payload.handoff_id" in html
    assert "create_mode" in html


def test_creation_handoff_not_found_error_format(tmp_path, monkeypatch):
    hdir = tmp_path / "creation_handoffs"
    hdir.mkdir()
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    client = TestClient(app)
    # valid hex id shape, missing file → 404
    missing = "a" * 32
    r = client.get(f"/creation-handoffs/{missing}")
    assert r.status_code == 404
    body = r.json()
    assert "detail" in body
    assert "not found" in str(body["detail"]).lower() or "handoff" in str(body["detail"]).lower()


def test_creation_handoff_invalid_id_error_format(tmp_path, monkeypatch):
    hdir = tmp_path / "creation_handoffs"
    hdir.mkdir()
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    client = TestClient(app)
    r = client.get("/creation-handoffs/not-a-valid-id")
    assert r.status_code == 400
    assert r.json()["detail"] == "invalid handoff_id"


def test_sessions_a_b_do_not_share_material_refs(tmp_path, monkeypatch):
    sdir = tmp_path / "research_sessions"
    hdir = tmp_path / "creation_handoffs"
    sdir.mkdir()
    hdir.mkdir()
    monkeypatch.setattr(session_store, "SESSIONS_DIR", sdir)
    monkeypatch.setattr(handoff_store, "HANDOFFS_DIR", hdir)
    client = TestClient(app)
    a = client.post("/research-sessions", json={"user_goal_raw": "session A"}).json()
    b = client.post("/research-sessions", json={"user_goal_raw": "session B"}).json()
    assert a["research_session_id"] != b["research_session_id"]
    ra = client.get(f"/research-sessions/{a['research_session_id']}").json()
    rb = client.get(f"/research-sessions/{b['research_session_id']}").json()
    assert ra["user_goal_raw"] == "session A"
    assert rb["user_goal_raw"] == "session B"
    assert (ra.get("material_refs") or {}).get("run_ids") in (None, [], {})
    assert (rb.get("material_refs") or {}).get("run_ids") in (None, [], {})
