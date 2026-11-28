from datetime import date
from unittest.mock import Mock, patch

from app.agent import apply_deadlines, ask, dedupe_sources, determine_form_id
from app.models import AskRequest, ChecklistItem, Situation, Source


def test_dedupe_sources_normalises_and_deduplicates():
    items = [
        ChecklistItem(
            id="register",
            title="Register",
            detail="x",
            due_label="within 14 days",
            sources=[
                Source(
                    title="Berlin Anmeldung",
                    url="https://service.berlin.de/dienstleistung/120686",
                    as_of="2026-11-28"
                ),
                Source(
                    title="Berlin Anmeldung 2",
                    url="https://service.berlin.de/dienstleistung/120686/de_plain",
                    as_of="2026-11-28"
                ),
                Source(
                    title="Berlin Anmeldung 3",
                    url="https://service.berlin.de/dienstleistung/120686/standort/122274",
                    as_of="2026-11-28"
                ),
                Source(
                    title="Other source",
                    url="https://gesetze-im-internet.de/bmg/__17.html",
                    as_of="2026-11-28"
                )
            ]
        )
    ]

    deduped = dedupe_sources(items)
    
    assert len(deduped) == 1
    assert len(deduped[0].sources) == 2
    assert deduped[0].sources[0].url == "https://service.berlin.de/dienstleistung/120686"
    assert deduped[0].sources[0].title == "Berlin Anmeldung"
    assert deduped[0].sources[1].url == "https://gesetze-im-internet.de/bmg/__17.html"


def test_apply_deadlines_keeps_logical_order():
    sources = [Source(title="Test", url="http://test.com", as_of="2026-11-28")]
    items = [
        ChecklistItem(id="landlord", title="Landlord", detail="x", due_label="within 14 days", sources=sources),
        ChecklistItem(id="appointment", title="Appointment", detail="x", due_label="now", sources=sources),
        ChecklistItem(id="register", title="Register", detail="x", due_label="placeholder", sources=sources),
        ChecklistItem(id="bring", title="Bring", detail="x", due_label="before appointment", sources=sources),
    ]
    situation = Situation(service="anmeldung", move_in_date="2026-11-20")
    
    sorted_items = apply_deadlines(items, situation, date(2026, 11, 28))
    
    # Steps stay in the order the user must do them (prerequisites first); only the deadline is filled in.
    ids = [item.id for item in sorted_items]
    assert ids == ["landlord", "appointment", "register", "bring"]
    assert next(i for i in sorted_items if i.id == "register").due == "2026-12-04"


def test_apply_deadlines_ignores_other_services():
    sources = [Source(title="Test", url="http://test.com", as_of="2026-11-28")]
    items = [
        ChecklistItem(id="register", title="Register", detail="x", due_label="placeholder", sources=sources)
    ]
    situation = Situation(service="bank_account", move_in_date="2026-11-20")
    
    sorted_items = apply_deadlines(items, situation, date(2026, 11, 28))
    
    assert sorted_items[0].due is None
    assert sorted_items[0].due_label == "placeholder"


def test_determine_form_id():
    assert determine_form_id("Berlin", "anmeldung") == "berlin-anmeldung"
    assert determine_form_id("Berlin", "kg1") == "kg1"
    assert determine_form_id("Munich", "kg1") == "kg1"
    assert determine_form_id("Munich", "anmeldung") == "not-supported"
    assert determine_form_id("Berlin", "other", topic="kindergeld") == "kg1"
    assert determine_form_id("Munich", "other", message="I need wohngeld") == "wohngeld"


@patch("app.agent.tavily")
@patch("app.agent.gemini")
@patch("app.agent.clickhouse")
@patch("app.agent.get_city_documents")
def test_ask_berlin_anmeldung(mock_get_city_documents, mock_clickhouse, mock_gemini, mock_tavily):
    mock_gemini.understand.return_value = Situation(service="anmeldung", to_city="Berlin")
    mock_get_city_documents.return_value = []
    mock_tavily.search_official.return_value = []
    mock_gemini.write_checklist.return_value = ("You moved from Bonn to Berlin...", [])
    mock_clickhouse.create_case.return_value = "case123"
    mock_gemini.mode.return_value = "stub"
    mock_tavily.mode.return_value = "stub"
    mock_clickhouse.mode.return_value = "stub"
    
    req = AskRequest(message="I moved from Bonn to Berlin. How do I register?")
    resp = ask(req, date(2026, 11, 28))
    
    assert resp.form_id == "berlin-anmeldung"
    assert "Only the Berlin form is supported yet" not in resp.answer
    mock_tavily.search_official.assert_called_with(
        "Anmeldung Wohnung Berlin Bürgeramt Unterlagen Frist offizielle Seite", domains=None
    )
    mock_get_city_documents.assert_called_with("Berlin", "anmeldung")


@patch("app.agent.tavily")
@patch("app.agent.gemini")
@patch("app.agent.clickhouse")
@patch("app.agent.get_city_documents")
def test_ask_munich_anmeldung(mock_get_city_documents, mock_clickhouse, mock_gemini, mock_tavily):
    mock_gemini.understand.return_value = Situation(service="anmeldung", to_city="Munich")
    mock_get_city_documents.return_value = []
    mock_tavily.search_official.return_value = []
    mock_gemini.write_checklist.return_value = ("You moved from Berlin to Munich...", [])
    mock_clickhouse.create_case.return_value = "case456"
    mock_gemini.mode.return_value = "stub"
    mock_tavily.mode.return_value = "stub"
    mock_clickhouse.mode.return_value = "stub"
    
    req = AskRequest(message="I moved from Berlin to Munich. How do I register?")
    resp = ask(req, date(2026, 11, 28))
    
    assert resp.form_id == "not-supported"
    assert "Only the Berlin form is supported yet" in resp.answer
    mock_tavily.search_official.assert_called_with(
        "Anmeldung Wohnung München Bürgeramt Unterlagen Frist offizielle Seite", domains=None
    )
    mock_get_city_documents.assert_called_with("Munich", "anmeldung")


@patch("app.agent.tavily")
@patch("app.agent.gemini")
@patch("app.agent.clickhouse")
@patch("app.agent.get_city_documents")
def test_ask_uses_local_data_when_available(mock_get_city_documents, mock_clickhouse, mock_gemini, mock_tavily):
    mock_page = Mock(url="http://mock-bank.com")
    mock_reg_page = Mock(url="http://mock-reg.com")
    
    mock_gemini.understand.return_value = Situation(service="bank_account", to_city="Berlin")
    mock_get_city_documents.side_effect = lambda city, srv: [mock_page] if srv == "bank_account" else [mock_reg_page]
    mock_gemini.write_checklist.return_value = ("Bank account checklist...", [])
    mock_clickhouse.create_case.return_value = "case789"
    mock_gemini.mode.return_value = "stub"
    mock_tavily.mode.return_value = "stub"
    mock_clickhouse.mode.return_value = "stub"
    
    req = AskRequest(message="I need a bank account")
    resp = ask(req, date(2026, 11, 28))
    
    mock_tavily.search_official.assert_not_called()
    assert resp.form_id == "not-supported"
    mock_gemini.write_checklist.assert_called_with(
        mock_gemini.understand.return_value, [mock_page, mock_reg_page], question="I need a bank account"
    )

