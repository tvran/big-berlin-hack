from datetime import date

from app.agent import apply_deadlines, ensure_demo_items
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


def test_ensure_demo_items_fills_missing_and_enforces_passport():
    sources = [Source(title="Non-berlin", url="http://example.com", as_of="2026-11-28")]
    items = [
        ChecklistItem(id="register", title="Register", detail="x", due_label="placeholder", sources=sources),
        ChecklistItem(id="bring", title="Bring documents", detail="Bring proof of identity",
                      due_label="placeholder", sources=sources),
    ]
    situation = Situation(service="anmeldung")
    today = date(2026, 11, 28)

    updated_items = ensure_demo_items(items, situation, today)

    ids = {item.id for item in updated_items}
    # Should have all 4 demo items
    assert {"register", "appointment", "bring", "landlord"}.issubset(ids)

    bring_item = next(i for i in updated_items if i.id == "bring")
    assert "passport" in bring_item.title.lower()
    
    # Should have added the demo source to existing ones that don't have it
    register_item = next(i for i in updated_items if i.id == "register")
    assert any("service.berlin.de" in s.url for s in register_item.sources)

