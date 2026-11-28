from datetime import date

from app.agent import apply_deadlines, ensure_demo_items
from app.integrations import stub_data
from app.integrations.tavily import Page
from app.models import ChecklistItem, Situation, Source


def test_apply_deadlines_sorts_dated_items_first():
    sources = [Source(title="Test", url="http://test.com", as_of="2026-11-28")]
    items = [
        ChecklistItem(id="landlord", title="Landlord", detail="x", due_label="within 14 days", sources=sources),
        ChecklistItem(id="appointment", title="Appointment", detail="x", due_label="now", sources=sources),
        ChecklistItem(id="register", title="Register", detail="x", due_label="placeholder", sources=sources),
        ChecklistItem(id="bring", title="Bring", detail="x", due_label="before appointment", sources=sources),
    ]
    situation = Situation(move_in_date="2026-11-20")
    
    sorted_items = apply_deadlines(items, situation, date(2026, 11, 28))
    
    # landlord and register both have due date, so they should be first and second (alphabetically)
    assert sorted_items[0].id == "landlord"
    assert sorted_items[0].due == "2026-12-04"
    assert sorted_items[1].id == "register"
    assert sorted_items[1].due == "2026-12-04"
    
    # Check that the rest are sorted alphabetically by id since they have no due date
    ids = [item.id for item in sorted_items]
    assert ids == ["landlord", "register", "appointment", "bring"]


LIVE = [Page(title="Anmeldung einer Wohnung", url="https://service.berlin.de/dienstleistung/120686/",
             content="x", as_of="2026-11-27")]


def _gemini_item(id_, title, detail, url="https://service.berlin.de/dienstleistung/120686/"):
    return ChecklistItem(id=id_, title=title, detail=detail, due_label="now",
                         sources=[Source(title="t", url=url, as_of="2026-11-27")])


def test_ensure_demo_items_reported_run_has_no_duplicates():
    # The QA run: Gemini returned register, landlord and a combined "prepare" item.
    items = [
        _gemini_item("register", "Register", "Within 14 days."),
        _gemini_item("landlord", "Landlord confirmation", "Get the Wohnungsgeberbestaetigung."),
        _gemini_item("prepare", "Prepare", "Prepare your documents and book an appointment."),
    ]
    out = ensure_demo_items(items, Situation(service="anmeldung"), LIVE)

    assert sorted(i.id for i in out) == ["appointment", "bring", "landlord", "register"]
    appt = next(i for i in out if i.id == "appointment")
    assert [s.url for s in appt.sources] == ["https://service.berlin.de/terminvereinbarung/"]


def test_ensure_demo_items_uses_checked_sources_and_wording():
    out = ensure_demo_items([], Situation(service="anmeldung"), LIVE)

    by_id = {i.id: i for i in out}
    assert set(by_id) == {"register", "appointment", "bring", "landlord"}
    # as_of is when the page was checked, never "today"
    reg_src = by_id["register"].sources[0]
    assert reg_src.url == LIVE[0].url and reg_src.as_of == "2026-11-27"
    assert by_id["appointment"].sources[0].as_of == stub_data.AS_OF
    assert "in person" not in by_id["register"].detail
    assert "passport" in by_id["bring"].title.lower()


def test_ensure_demo_items_replaces_bring_without_passport_and_keeps_others():
    items = [
        _gemini_item("register", "Register", "x"),
        _gemini_item("appointment", "Book an appointment", "Online."),
        _gemini_item("bring", "Bring documents", "Bring proof of identity"),
        _gemini_item("tv", "Register for the broadcasting fee", "Rundfunkbeitrag."),
        _gemini_item("landlord", "Landlord", "x"),
    ]
    out = ensure_demo_items(items, Situation(service="anmeldung"), LIVE)

    assert [i.id for i in out] == ["register", "appointment", "bring", "tv", "landlord"]
    assert "passport" in next(i for i in out if i.id == "bring").title.lower()



def test_ensure_demo_items_ignores_other_services():
    items = [_gemini_item("x", "Open a Basiskonto", "Bring your passport.")]
    assert ensure_demo_items(items, Situation(service="bank_account"), LIVE) == items
