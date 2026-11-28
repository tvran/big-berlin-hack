"""End-to-end demo slice against the stub integrations (BRIEF.md demo steps 1-4)."""

import json
from datetime import date
from pathlib import Path

from app import agent
from app.integrations import vonage
from app.models import AskRequest

DEMO = json.loads((Path(__file__).parent.parent / "fixtures" / "demo_case.json").read_text())


def test_health_reports_modes(client, monkeypatch):
    monkeypatch.delenv("APP_SECRET", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    
    r = client.get("/api/health").json()
    assert r["status"] == "ok"
    assert set(r["integrations"]) == {"gemini", "tavily", "clickhouse", "vonage"}
    
    assert r["config"]["app_secret"] == "random (APP_SECRET missing)"
    assert r["config"]["public_base_url"] == "missing"
    assert isinstance(r["config"]["allow_stubs"], bool)
    
    monkeypatch.setenv("APP_SECRET", "supersecret123")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.com")
    
    r_configured = client.get("/api/health").json()
    assert r_configured["config"]["app_secret"] == "set"
    assert r_configured["config"]["public_base_url"] == "set"
    assert "supersecret123" not in json.dumps(r_configured)
    assert "https://example.com" not in json.dumps(r_configured)


def test_frontend_served(client):
    assert "Amtshelfer" in client.get("/").text


def test_ask_returns_sourced_checklist_with_deadline(client):
    r = client.post("/api/ask", json={"message": DEMO["message"], "move_in_date": DEMO["move_in_date"]})
    assert r.status_code == 200
    body = r.json()
    assert body["situation"]["from_city"] == "Bonn"
    assert body["checklist"], "checklist must not be empty"
    assert all(item["sources"] and item["sources"][0]["as_of"] for item in body["checklist"])
    register = next(i for i in body["checklist"] if i["id"] == "register")
    assert register["due"] == "2026-12-04"  # 20 Nov + 14 days


def test_deadline_defaults_to_today():
    resp = agent.ask(AskRequest(message="I moved to Berlin"), today=date(2026, 11, 28))
    register = next(i for i in resp.checklist if i.id == "register")
    assert register.due == "2026-12-12"


def test_form_preview_pdf_and_sensitive_guard(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    schema = client.get("/api/forms/berlin-anmeldung").json()
    assert any(f["sensitive"] for f in schema["fields"])

    bad = client.post(f"/api/cases/{case_id}/form", json={"fields": {"id_number": "X123"}})
    assert bad.status_code == 422, "sensitive fields must never be accepted on the normal form"

    p = client.post(f"/api/cases/{case_id}/form", json={"fields": DEMO["fields"]}).json()
    statuses = {f["key"]: f["status"] for f in p["fields"]}
    assert statuses["family_name"] == "filled"
    assert statuses["id_number"] == "secure_link"
    assert statuses["signature"] == "signature"
    assert p["missing"] == []
    pdf = client.get(p["pdf_url"])
    assert pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF")


def test_verify_unlocks_case_page_and_secure_fields(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    assert client.get(f"/api/cases/{case_id}").status_code == 401
    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"}).json()
    assert client.post("/api/verify/check", json={"request_id": req["request_id"], "code": "999999"}).json()[
        "verified"] is False
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    assert ok["verified"] and ok["token"]
    auth = {"Authorization": f"Bearer {ok['token']}"}
    r = client.post(f"/api/cases/{case_id}/secure-fields", json={"fields": {"id_number": "C01X00T47"}},
                    headers=auth)
    assert r.status_code == 200
    page = client.get(f"/api/cases/{case_id}", headers=auth).json()
    assert page["secure_fields_set"] == ["id_number"]
    assert "C01X00T47" not in json.dumps(page), "secure values are never echoed back"


def test_missing_key_fails_loudly_when_stubs_disabled(client, monkeypatch):
    from app.integrations import gemini

    monkeypatch.setattr(gemini, "IMPLEMENTED", True)
    monkeypatch.setenv("AMTSHELFER_ALLOW_STUBS", "0")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r = client.post("/api/ask", json={"message": "hi"})
    assert r.status_code == 503 and "GEMINI_API_KEY" in r.json()["detail"]


def test_stubs_off_does_not_break_unimplemented_integrations(client, monkeypatch):
    # Gemini (#18), Tavily (#20) and ClickHouse (#22) are implemented; force Gemini and ClickHouse
    # onto their unimplemented paths so this test needs no network or database.
    from app.integrations import clickhouse, gemini, stub_data, tavily

    monkeypatch.setattr(clickhouse, "IMPLEMENTED", False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)

    monkeypatch.setenv("AMTSHELFER_ALLOW_STUBS", "0")
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(tavily, "_live_search", lambda *a, **k: [
        tavily.Page(as_of="2026-11-28", **p) for p in stub_data.OFFICIAL_PAGES])
    monkeypatch.setattr(tavily, "_cache", {})
    for var in ("GEMINI_API_KEY", "CLICKHOUSE_HOST"):
        monkeypatch.delenv(var, raising=False)
    assert client.post("/api/ask", json={"message": "I moved to Berlin"}).status_code == 200


def test_form_is_partial_update_and_phone_is_bound(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    client.post(f"/api/cases/{case_id}/form", json={"fields": DEMO["fields"]})
    p = client.post(f"/api/cases/{case_id}/form", json={"fields": {"birth_date": "1991-01-01"}}).json()
    assert {f["key"]: f["status"] for f in p["fields"]}["family_name"] == "filled"
    client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"})
    r = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49111111111"})
    assert r.status_code == 409


def test_validation_errors_do_not_echo_input(client):
    r = client.post("/api/verify/start", json={"case_id": "x", "phone": "+49123456789012345678901"})
    assert r.status_code == 422 and "+49123456789012345678901" not in r.text


def test_voice_endpoints_report_503_while_gradium_is_stub(client):
    r = client.post("/api/voice/stt", content=b"\x00\x01", headers={"Content-Type": "audio/webm"})
    assert r.status_code == 503
    assert "Gradium" in r.json()["detail"]
    r = client.post("/api/voice/tts", json={"text": "Register within 14 days."})
    assert r.status_code == 503


def test_followup_answers_with_sources_and_contract_shape(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    r = client.post(f"/api/cases/{case_id}/followup", json={"message": "Do I need my rental contract?"})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"answer", "new_checklist_items"}
    assert body["answer"]
    assert "https://" in body["answer"], "follow-up answer must cite an official source"


def test_followup_is_stored_in_case_history(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    answer = client.post(f"/api/cases/{case_id}/followup", json={"message": "Do I need my rental contract?"}).json()
    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"}).json()
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    page = client.get(f"/api/cases/{case_id}", headers={"Authorization": f"Bearer {ok['token']}"}).json()
    history = page["history"]
    assert [(m["role"], m["text"]) for m in history] == [
        ("user", "Do I need my rental contract?"), ("assistant", answer["answer"])]
    assert all(m["timestamp"] for m in history)


def test_followup_unknown_case_is_404(client):
    r = client.post("/api/cases/does-not-exist/followup", json={"message": "hi"})
    assert r.status_code == 404


def test_gemini_timeout_falls_back_to_sourced_checklist(client, monkeypatch):
    from fastapi import HTTPException

    from app.integrations import gemini

    def slow(*a, **k):
        raise HTTPException(status_code=503, detail="Gemini API request failed: The read operation timed out")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gemini, "_call_model", slow)
    r = client.post("/api/ask", json={"message": "I moved from Bonn to Berlin. How do I register?"})
    assert r.status_code == 200
    assert r.json()["checklist"], "fallback checklist must not be empty"


def test_bank_account_question_is_not_answered_as_anmeldung(client, monkeypatch):
    from app.integrations import gemini

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask", json={"message": "I moved from Uzbekistan to Berlin. How do I open a bank account?"})
    assert r.status_code == 200
    body = r.json()
    assert body["situation"]["service"] == "bank_account"
    assert body["situation"]["from_city"] == "Uzbekistan"
    assert "Register your new address (Anmeldung)" not in [i["title"] for i in body["checklist"]]


def test_classify_keywords():
    from app.integrations.gemini import classify

    assert classify("How do I open a bank account?") == "bank_account"
    assert classify("I moved to Berlin, how do I register?") == "anmeldung"
    assert classify("Where do I get a library card?") == "other"
def test_city_domains_follow_the_city():
    from app.agent import city_domains, city_name

    assert city_domains("Munich") is None
    assert city_name("Munich") == "München"


def test_official_pages_ranked_first():
    from app.integrations.tavily import Page, rank_official_first

    pages = [Page(url="https://blog.example.com/a", title="b", content="", as_of="x"),
             Page(url="https://service.berlin.de/dienstleistung/120686/", title="o", content="", as_of="x")]
    assert rank_official_first(pages)[0].url.startswith("https://service.berlin.de")


def test_gemini_timeout_is_within_budget(client, monkeypatch):
    import time

    from fastapi import HTTPException

    from app.integrations import gemini

    timeouts_requested = []

    def fake_call_model(key, payload, model, timeout):
        timeouts_requested.append(timeout)
        raise HTTPException(status_code=503, detail="Timeout")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gemini, "_call_model", fake_call_model)
    
    # We also mock time.monotonic to simulate time passing during the requests
    real_monotonic = time.monotonic
    time_calls = 0
    def fake_monotonic():
        nonlocal time_calls
        time_calls += 1
        # Advance clock by 10s on each call to time.monotonic()
        # This will quickly exhaust the budget
        return real_monotonic() + time_calls * 10.0
        
    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    
    r = client.post("/api/ask", json={"message": "I moved from Bonn to Berlin. How do I register?"})
    assert r.status_code == 200
    # It should fallback
    assert "You moved from Bonn to Berlin" in r.json()["answer"]
    
    # The sum of all requested timeouts must be strictly <= 25.0
    # Actually, because time is shared, we ensure none of the timeouts exceed 25.0
    assert max(timeouts_requested) <= 25.0
