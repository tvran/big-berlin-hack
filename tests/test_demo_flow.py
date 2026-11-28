"""End-to-end demo slice against the stub integrations (BRIEF.md demo steps 1-4)."""

import json
from datetime import date
from pathlib import Path

from app import agent
from app.integrations import vonage
from app.models import AskRequest

DEMO = json.loads((Path(__file__).parent.parent / "fixtures" / "demo_case.json").read_text())


def test_health_reports_modes(client, monkeypatch):
    from app.integrations import gemini

    monkeypatch.delenv("APP_SECRET", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    r = client.get("/api/health").json()
    assert r["status"] == "ok"
    assert set(r["integrations"]) == {"gemini", "tavily", "clickhouse", "vonage", "gradium"}
    assert r["gemini_model"] == gemini.MODEL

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
    res = client.get("/")
    assert "BureauCat" in res.text
    assert 'id="case-page-link"' in res.text
    case_res = client.get("/case.html")
    assert case_res.status_code == 200
    assert 'id="case-lock"' in case_res.text


def test_ask_returns_sourced_checklist_with_deadline(client):
    r = client.post("/api/ask", json={"message": DEMO["message"], "move_in_date": DEMO["move_in_date"]})
    assert r.status_code == 200
    body = r.json()
    assert body["situation"]["from_city"] == "Bonn"
    assert body["checklist"], "checklist must not be empty"
    assert all(item["sources"] and item["sources"][0]["as_of"] for item in body["checklist"])
    register = next(i for i in body["checklist"] if i["id"] == "register")
    assert register["due"] == "2026-12-04"  # 20 Nov + 14 days


def test_ask_clarifies_destination_before_search(client, monkeypatch):
    from app import agent

    def unexpected_search(*args, **kwargs):
        raise AssertionError("Intake must not search before the destination is known")

    monkeypatch.setattr(agent.tavily, "search_official", unexpected_search)
    response = client.post("/api/ask", json={"message": "How do I register my address?", "clarify": True})
    assert response.status_code == 200
    result = response.json()
    assert result["clarification"] == "destination_city"
    assert result["case_id"] == ""
    assert result["checklist"] == []


def test_ask_uses_clarified_destination(client):
    response = client.post("/api/ask", json={
        "message": "How do I register my address?", "clarify": True, "destination_city": "Berlin",
    })
    assert response.status_code == 200
    result = response.json()
    assert result["clarification"] is None
    assert result["situation"]["to_city"] == "Berlin"
    assert result["case_id"]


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
    assert (
        client.post("/api/verify/check", json={"request_id": req["request_id"], "code": "999999"}).json()["verified"]
        is False
    )
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    assert ok["verified"] and ok["token"]
    auth = {"Authorization": f"Bearer {ok['token']}"}
    r = client.post(f"/api/cases/{case_id}/secure-fields", json={"fields": {"id_number": "C01X00T47"}}, headers=auth)
    assert r.status_code == 200
    page = client.get(f"/api/cases/{case_id}", headers=auth).json()
    assert page["secure_fields_set"] == ["id_number"]
    assert "C01X00T47" not in json.dumps(page), "secure values are never echoed back"


def test_sms_reminder_is_scheduled(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    # Form submission is part of the demo flow before verification
    client.post(f"/api/cases/{case_id}/form", json={"fields": DEMO["fields"]})

    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"}).json()
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    assert ok["verified"] and ok["token"]

    auth = {"Authorization": f"Bearer {ok['token']}"}
    page = client.get(f"/api/cases/{case_id}", headers=auth).json()

    reminders = page.get("reminders", [])
    assert reminders, "a reminder should be scheduled in the case"
    assert any(r.get("status") == "scheduled" for r in reminders), "there should be a scheduled reminder"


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
    monkeypatch.setattr(
        tavily, "_live_search", lambda *a, **k: [tavily.Page(as_of="2026-11-28", **p) for p in stub_data.OFFICIAL_PAGES]
    )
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
    assert "Gradium" in r.json()["detail"]


def test_voice_endpoints_report_503_on_not_implemented(client, monkeypatch):
    def _raise_not_implemented(*args, **kwargs):
        raise NotImplementedError

    monkeypatch.setattr("app.integrations.gradium.stt", _raise_not_implemented)
    r = client.post("/api/voice/stt", content=b"\x00\x01", headers={"Content-Type": "audio/webm"})
    assert r.status_code == 503
    assert "Gradium" in r.json()["detail"]

    monkeypatch.setattr("app.integrations.gradium.tts", _raise_not_implemented)
    r = client.post("/api/voice/tts", json={"text": "Register within 14 days."})
    assert r.status_code == 503
    assert "Gradium" in r.json()["detail"]


def test_expected_503_logs_at_warning_severity(client, capsys, monkeypatch):
    import json

    # 1. Gradium STT: 503 logged as warning, not error
    r = client.post("/api/voice/stt", content=b"\x00\x01", headers={"Content-Type": "audio/webm"})
    assert r.status_code == 503
    out = capsys.readouterr().out
    stt_log = [json.loads(line) for line in out.splitlines() if line.startswith("{")][-1]
    assert stt_log["level"] == "warning"
    assert stt_log["status"] == 503
    assert stt_log["integration"] == "gradium"
    assert "Gradium STT is stub" in stt_log["detail"]

    # 2. Gradium TTS: 503 logged as warning, not error
    r = client.post("/api/voice/tts", json={"text": "Test"})
    assert r.status_code == 503
    out = capsys.readouterr().out
    tts_log = [json.loads(line) for line in out.splitlines() if line.startswith("{")][-1]
    assert tts_log["level"] == "warning"
    assert tts_log["status"] == 503
    assert tts_log["integration"] == "gradium"

    # 3. MissingKey with stubs off: 503 logged as warning, not error
    from app.integrations import gemini

    monkeypatch.setattr(gemini, "IMPLEMENTED", True)
    monkeypatch.setenv("AMTSHELFER_ALLOW_STUBS", "0")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r = client.post("/api/ask", json={"message": "hi"})
    assert r.status_code == 503
    out = capsys.readouterr().out
    mk_log = [json.loads(line) for line in out.splitlines() if line.startswith("{")][-1]
    assert mk_log["level"] == "warning"
    assert mk_log["status"] == 503
    assert "GEMINI_API_KEY" in mk_log["detail"]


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
        ("user", "Do I need my rental contract?"),
        ("assistant", answer["answer"]),
    ]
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
    from app.integrations import gemini, tavily

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask", json={"message": "I moved from Uzbekistan to Berlin. How do I open a bank account?"})
    assert r.status_code == 200
    body = r.json()
    assert body["situation"]["service"] == "bank_account"
    assert body["situation"]["from_city"] == "Uzbekistan"
    assert "Register your new address (Anmeldung)" not in [i["title"] for i in body["checklist"]]
    assert body["form_id"] == "not-supported"

    # Prerequisite registration step is present and conditional
    register_item = next(i for i in body["checklist"] if i["id"] == "register")
    assert "Register your main address" in register_item["title"]
    assert "within 14 days" == register_item["due_label"]
    assert "often" in register_item["detail"].lower() or "usually" in register_item["detail"].lower()

    # Sourced with BaFin and Berlin Anmeldung
    source_urls = [s["url"] for s in register_item["sources"]]
    assert any("service.berlin.de" in u for u in source_urls)
    assert any("bafin.de" in u for u in source_urls)
    assert all(tavily.is_official(s["url"]) for s in register_item["sources"])


def test_bank_account_question_not_moved(client, monkeypatch):
    from app.integrations import gemini, tavily

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask", json={"message": "How do I open a bank account in Berlin?"})
    assert r.status_code == 200
    body = r.json()
    assert body["situation"]["service"] == "bank_account"
    
    register_item = next(i for i in body["checklist"] if i["id"] == "register")
    assert "If your address is not registered yet: register it first" in register_item["title"]
    assert register_item["due_label"] == ""
    source_urls = [s["url"] for s in register_item["sources"]]
    assert any("service.berlin.de" in u for u in source_urls)
    assert any("bafin.de" in u for u in source_urls)
    assert all(tavily.is_official(s["url"]) for s in register_item["sources"])


def test_non_anmeldung_cases_guard_form_routes(client, monkeypatch):
    from app.integrations import gemini, vonage

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask", json={"message": "I moved from Uzbekistan to Berlin. How do I open a bank account?"})
    assert r.status_code == 200
    case_id = r.json()["case_id"]

    # Form submission returns 404
    r_form = client.post(f"/api/cases/{case_id}/form", json={"fields": {"family_name": "Smith"}})
    assert r_form.status_code == 404
    assert "no form" in r_form.json()["detail"]

    # PDF returns 404
    r_pdf = client.get(f"/api/cases/{case_id}/pdf")
    assert r_pdf.status_code == 404
    assert "no form" in r_pdf.json()["detail"]

    # Verify and check authenticated routes
    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"}).json()
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    token = ok["token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Case page returns preview=None
    page = client.get(f"/api/cases/{case_id}", headers=headers).json()
    assert page["preview"] is None

    # Secure fields returns 404
    r_sec = client.post(f"/api/cases/{case_id}/secure-fields", headers=headers, json={"fields": {"id_number": "123"}})
    assert r_sec.status_code == 404
    assert "no form" in r_sec.json()["detail"]


def test_classify_keywords():
    from app.integrations.gemini import classify

    assert classify("How do I open a bank account?") == "bank_account"
    assert classify("I moved to Berlin, how do I register?") == "anmeldung"
    assert classify("I have a new baby, how do I get kindergeld?") == "kindergeld"
    assert classify("I need help with rent") == "wohngeld"
    assert classify("Where do I get a library card?") == "other"


def test_city_domains_follow_the_city():
    from app.agent import city_domains, city_name

    assert "muenchen.de" in city_domains("Munich")
    assert city_name("Munich") == "München"


def test_official_pages_filtered():
    from app.integrations.tavily import is_official

    assert not is_official("https://blog.example.com/a")
    assert not is_official("https://buergergeld.org/anmeldung")
    assert is_official("https://service.berlin.de/dienstleistung/120686/")
    assert is_official("https://verwaltung.bund.de/leistungsverzeichnis/")


def test_out_of_scope_question_is_refused(client, monkeypatch):
    from app.integrations import gemini

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask", json={"message": "Give me a cake recipe"})
    assert r.status_code == 200
    body = r.json()
    assert body["situation"]["service"] == "out_of_scope"
    assert body["checklist"] == [] and body["form_id"] == ""
    assert "allowed bureaucratic topics" in body["answer"]


def test_gemini_timeout_is_within_budget(client, monkeypatch):
    import time

    from fastapi import HTTPException

    from app.integrations import gemini

    timeouts_requested = []
    real_monotonic = time.monotonic
    simulated_elapsed = 0.0

    def fake_call_model(key, payload, model, timeout):
        nonlocal simulated_elapsed
        timeouts_requested.append(timeout)
        simulated_elapsed += 10.0
        raise HTTPException(status_code=503, detail="Timeout")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gemini, "_call_model", fake_call_model)

    # We also mock time.monotonic to simulate time passing during the requests
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + simulated_elapsed)

    r = client.post("/api/ask", json={"message": "I moved from Bonn to Berlin. How do I register?"})
    assert r.status_code == 200
    # It should fallback
    assert "You moved from Bonn to Berlin" in r.json()["answer"]

    # No single request may exceed the overall budget (ASK_BUDGET_S, default 60 s)
    # Actually, because time is shared, we ensure none of the timeouts exceed 60.0
    assert max(timeouts_requested) <= 60.0


def test_funnel_metrics_increments(client):
    initial_metrics = client.get("/api/metrics/funnel").json()

    # 1. Create a case (total_cases should go up)
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]
    metrics_after_case = client.get("/api/metrics/funnel").json()
    assert metrics_after_case["total_cases"] == initial_metrics["total_cases"] + 1
    assert metrics_after_case["forms_started"] == initial_metrics["forms_started"]
    assert metrics_after_case["verified_users"] == initial_metrics["verified_users"]

    # 2. Start a form (forms_started should go up)
    client.post(f"/api/cases/{case_id}/form", json={"fields": {"family_name": "Koval"}})
    metrics_after_form = client.get("/api/metrics/funnel").json()
    assert metrics_after_form["total_cases"] == initial_metrics["total_cases"] + 1
    assert metrics_after_form["forms_started"] == initial_metrics["forms_started"] + 1
    assert metrics_after_form["verified_users"] == initial_metrics["verified_users"]

    # 3. Verify phone (verified_users should go up)
    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49999999999"}).json()
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    assert ok["verified"]

    metrics_after_verify = client.get("/api/metrics/funnel").json()
    assert metrics_after_verify["total_cases"] == initial_metrics["total_cases"] + 1
    assert metrics_after_verify["forms_started"] == initial_metrics["forms_started"] + 1
    assert metrics_after_verify["verified_users"] == initial_metrics["verified_users"] + 1


def test_kindergeld_and_wohngeld_fixtures(client):
    kg1_fixture = json.loads((Path(__file__).parent.parent / "fixtures" / "demo_case_kg1.json").read_text())
    r_kg1 = client.post(
        "/api/ask", json={"message": kg1_fixture["message"], "move_in_date": kg1_fixture.get("move_in_date")}
    )
    assert r_kg1.status_code == 200
    kg1_body = r_kg1.json()
    assert kg1_body["situation"]["service"] == "kindergeld"
    assert kg1_body["form_id"] == "kg1"

    wohngeld_fixture = json.loads((Path(__file__).parent.parent / "fixtures" / "demo_case_wohngeld.json").read_text())
    r_wohngeld = client.post(
        "/api/ask", json={"message": wohngeld_fixture["message"], "move_in_date": wohngeld_fixture.get("move_in_date")}
    )
    assert r_wohngeld.status_code == 200
    wohngeld_body = r_wohngeld.json()
    assert wohngeld_body["situation"]["service"] == "wohngeld"
    assert wohngeld_body["form_id"] == "wohngeld"
    
    # Wohngeld fixture message doesn't say they moved, so registration shouldn't have a due date
    register_item = next(i for i in wohngeld_body["checklist"] if i["id"] == "register")
    assert register_item["due_label"] == ""
    assert "If your address is not registered yet: register it first" in register_item["title"]

    bank_fixture = json.loads((Path(__file__).parent.parent / "fixtures" / "demo_case_bank.json").read_text())
    r_bank = client.post(
        "/api/ask", json={"message": bank_fixture["message"], "move_in_date": bank_fixture.get("move_in_date")}
    )
    assert r_bank.status_code == 200
    bank_body = r_bank.json()
    assert bank_body["situation"]["service"] == "bank_account"
    assert bank_body["form_id"] == "not-supported"


def test_official_pdf_stretch_goal(client):
    case_id = client.post("/api/ask", json={"message": DEMO["message"]}).json()["case_id"]

    # Bind phone number so verification is required for PDF
    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"}).json()

    # Verify sensitive data guard prevents access without token
    res_no_token = client.get(f"/api/cases/{case_id}/pdf?type=official")
    assert res_no_token.status_code == 401

    # Complete verification to get token
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    assert ok["verified"] is True
    token = ok["token"]

    # Access official PDF with token and validate content type
    res_with_token = client.get(f"/api/cases/{case_id}/pdf?type=official", headers={"Authorization": f"Bearer {token}"})
    assert res_with_token.status_code == 200
    assert res_with_token.headers["content-type"] == "application/pdf"
    assert res_with_token.content.startswith(b"%PDF")


def test_ask_stream_sends_steps_then_result(client, monkeypatch):
    import json as _json

    from app.integrations import gemini

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask/stream", json={"message": "I moved from Bonn to Berlin. How do I register?"})
    assert r.status_code == 200
    events = [_json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
    kinds = [e.get("kind") for e in events if e["type"] == "step"]
    assert "understand" in kinds and "write" in kinds
    assert events[-1]["type"] == "result" and events[-1]["data"]["checklist"]


def test_voice_endpoints_graceful_degradation_on_timeout(client, monkeypatch):
    def _raise_timeout(*args, **kwargs):
        raise TimeoutError("connection timed out")

    monkeypatch.setattr("app.integrations.gradium.stt", _raise_timeout)
    r = client.post("/api/voice/stt", content=b"\x00\x01", headers={"Content-Type": "audio/webm"})
    assert r.status_code == 503
    assert "Gradium STT is not available" in r.json()["detail"]

    monkeypatch.setattr("app.integrations.gradium.tts", _raise_timeout)
    r = client.post("/api/voice/tts", json={"text": "Register within 14 days."})
    assert r.status_code == 503
    assert "Gradium TTS is not available" in r.json()["detail"]


def test_repeated_simple_question_is_cached(client, monkeypatch):
    import json as _json

    from app.agent import clear_cache
    from app.integrations import gemini, tavily
    from app.models import ChecklistItem, Situation, Source

    clear_cache()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")

    gemini_calls = 0

    def fake_understand(msg, timeout=None):
        nonlocal gemini_calls
        gemini_calls += 1
        return Situation(service="anmeldung", from_city="Bonn", to_city="Berlin")

    def fake_write(situation, pages, question=None, timeout=None):
        nonlocal gemini_calls
        gemini_calls += 1
        return "Checklist for your move to Berlin", [
            ChecklistItem(
                id="register",
                title="Register your new address (Anmeldung)",
                detail="Within 14 days",
                due_label="within 14 days",
                sources=[
                    Source(
                        title="Anmeldung",
                        url="https://service.berlin.de/dienstleistung/120686/",
                        as_of="2026-11-20",
                    )
                ],
            )
        ]

    tavily_calls = 0

    def fake_search(query, domains=None):
        nonlocal tavily_calls
        tavily_calls += 1
        return [
            tavily.Page(
                title="Anmeldung",
                url="https://service.berlin.de/dienstleistung/120686/",
                content="Official info",
                as_of="2026-11-20",
            )
        ]

    monkeypatch.setattr(gemini, "understand", fake_understand)
    monkeypatch.setattr(gemini, "write_checklist", fake_write)
    monkeypatch.setattr(tavily, "search_official", fake_search)

    # First request: live pipeline runs and populates cache
    req1 = {"message": "I moved from Bonn to Berlin. How do I register?", "move_in_date": "2026-11-20"}
    r1 = client.post("/api/ask", json=req1)
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["mode"]["gemini"] == "live"
    assert b1["mode"]["tavily"] == "live"
    assert gemini_calls == 2
    assert tavily_calls >= 1
    reg1 = next(i for i in b1["checklist"] if i["id"] == "register")
    assert reg1["due"] == "2026-12-04"

    # Second request: repeated simple question with new move_in_date hits cache
    req2 = {"message": "  i moved from bonn to berlin. how do i register?  ", "move_in_date": "2026-11-25"}
    r2 = client.post("/api/ask", json=req2)
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["mode"]["gemini"] == "cached"
    assert b2["mode"]["tavily"] == "cached"

    # Gemini and Tavily call counts must NOT increase on cache hit
    assert gemini_calls == 2
    assert tavily_calls == 1

    # Unique case_id generated per request to avoid cross-request data collisions
    assert b2["case_id"] != b1["case_id"]

    # Dynamic deadline calculation: recalculated for new move_in_date (25 Nov + 14 days = 9 Dec)
    reg2 = next(i for i in b2["checklist"] if i["id"] == "register")
    assert reg2["due"] == "2026-12-09"
    # Source as_of is preserved from the original live result
    assert reg2["sources"][0]["as_of"] == "2026-11-20"

    # Demo path: streaming endpoint /api/ask/stream also benefits from cache
    r_stream = client.post("/api/ask/stream", json={"message": "I moved from Bonn to Berlin. How do I register?"})
    assert r_stream.status_code == 200
    assert gemini_calls == 2

    events = [_json.loads(line[6:]) for line in r_stream.text.splitlines() if line.startswith("data: ")]
    assert events[-1]["type"] == "result"
    assert events[-1]["data"]["mode"]["gemini"] == "cached"
    assert events[-1]["data"]["mode"]["tavily"] == "cached"


def test_form_field_pre_filling_from_ask(client, monkeypatch):
    from app.integrations import clickhouse, gemini

    def mock_map_fields(message, form_id):
        return {"family_name": "PrefilledName", "move_in_date": "2026-11-28"}

    monkeypatch.setattr(gemini, "map_fields", mock_map_fields)

    res = client.post("/api/ask", json={"message": "I moved to Berlin", "move_in_date": "2026-11-28"})
    assert res.status_code == 200
    case_id = res.json()["case_id"]

    case = clickhouse.get_case(case_id)
    assert case is not None
    assert case["form"].get("family_name") == "PrefilledName"
    assert case["form"].get("move_in_date") == "2026-11-28"

    p = client.post(f"/api/cases/{case_id}/form", json={"fields": {}}).json()
    statuses = {f["key"]: f["status"] for f in p["fields"]}
    values = {f["key"]: f["value"] for f in p["fields"]}
    
    assert statuses.get("family_name") == "filled"
    assert values.get("family_name") == "PrefilledName"


def test_map_fields_wiring(client, monkeypatch):
    from app.integrations import gemini, vonage

    def mock_map_fields(message, form_id):
        if "Bonn" in message:
            return {"prev_city": "Bonn", "family_name": "MappedSurname"}
        return {"family_name": "Testuser", "first_names": "Mapped"}

    monkeypatch.setattr(gemini, "map_fields", mock_map_fields)

    # Test 1: /api/ask should invoke map_fields and merge
    r = client.post("/api/ask", json={"message": "I am Testuser Mapped and I moved to Berlin."})
    assert r.status_code == 200
    case_id = r.json()["case_id"]

    req = client.post("/api/verify/start", json={"case_id": case_id, "phone": "+49000000000"}).json()
    ok = client.post("/api/verify/check", json={"request_id": req["request_id"], "code": vonage.STUB_CODE}).json()
    token = ok["token"]

    page = client.get(f"/api/cases/{case_id}", headers={"Authorization": f"Bearer {token}"})
    assert page.status_code == 200
    form_preview = page.json().get("preview")
    assert form_preview is not None
    fields = {f["key"]: f["value"] for f in form_preview["fields"] if f.get("value")}
    assert fields.get("family_name") == "Testuser"
    assert fields.get("first_names") == "Mapped"

    # Test 2: /api/cases/{case_id}/followup should invoke map_fields and merge new fields
    r2 = client.post(f"/api/cases/{case_id}/followup", json={"message": "I moved from Bonn."})
    assert r2.status_code == 200

    page2 = client.get(f"/api/cases/{case_id}", headers={"Authorization": f"Bearer {token}"})
    form_preview2 = page2.json().get("preview")
    fields2 = {f["key"]: f["value"] for f in form_preview2["fields"] if f.get("value")}

    assert fields2.get("prev_city") == "Bonn"
    assert fields2.get("family_name") == "MappedSurname"


def test_ui_language_overrides_detected_language(client, monkeypatch):
    from app.integrations import gemini

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "IMPLEMENTED", False)
    r = client.post("/api/ask", json={"message": "I moved from Bonn to Berlin. How do I register?", "language": "uk"})
    assert r.status_code == 200
    assert r.json()["situation"]["language"] == "uk"


def test_i18n_dictionaries_cover_the_same_keys():
    import json
    from pathlib import Path

    d = Path(__file__).resolve().parent.parent / "web" / "i18n"
    sets = {f.stem: set(json.loads(f.read_text(encoding="utf-8"))) for f in d.glob("*.json")}
    assert {"de", "uk", "ar", "ru", "tr", "es", "fr"} <= set(sets)
    assert "Enter your goal." in sets["ar"]
