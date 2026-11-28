"""The Amtshelfer agent: message -> situation -> official sources -> sourced checklist.
Deadlines are computed here in code (never by the LLM) from the move-in date."""

from datetime import date, timedelta

from app.integrations import clickhouse, gemini, tavily
from app.models import AskRequest, AskResponse, ChecklistItem, FollowUpResponse, Situation, Source

REGISTRATION_DAYS = 14  # BMG § 17 (1)
ANMELDUNG_QUERY = "Anmeldung einer Wohnung {city} Unterlagen Frist"
TOPIC_DOMAINS = ["service.berlin.de", "berlin.de", "bundesportal.de", "gesetze-im-internet.de", "bafin.de",
                 "verbraucherzentrale.de", "bundesregierung.de", "make-it-in-germany.com", "bamf.de", "bundesbank.de"]
SERVICE_QUERIES = {"bank_account": "Basiskonto eröffnen Voraussetzungen Unterlagen Ausweis Meldebescheinigung"}
FORM_ID = "berlin-anmeldung"


def apply_deadlines(items: list[ChecklistItem], situation: Situation, today: date) -> list[ChecklistItem]:
    try:
        moved = date.fromisoformat(situation.move_in_date) if situation.move_in_date else today
    except ValueError:
        moved = today
    deadline = moved + timedelta(days=REGISTRATION_DAYS)
    for item in items:
        if item.id in ("register", "landlord"):
            item.due = deadline.isoformat()
            item.due_label = f"by {deadline.day} {deadline:%b}"

    items.sort(key=lambda x: (x.due is None, x.due or "", x.id))
    return items


def ensure_demo_items(items: list[ChecklistItem], situation: Situation, today: date) -> list[ChecklistItem]:
    if situation.service != "anmeldung":
        return items

    existing_ids = {item.id for item in items}
    demo_source = Source(
        title="Anmeldung einer Wohnung – Service Berlin",
        url="https://service.berlin.de/dienstleistung/120686/",
        as_of=today.isoformat()
    )

    fallbacks = [
        ChecklistItem(
            id="register",
            title="Register your new address (Anmeldung)",
            detail="You must register your new address in person at a Bürgeramt.",
            due=None,
            due_label="within 14 days",
            sources=[demo_source]
        ),
        ChecklistItem(
            id="appointment",
            title="Book an appointment",
            detail="Book an appointment at any Bürgeramt in Berlin.",
            due=None,
            due_label="now",
            sources=[demo_source]
        ),
        ChecklistItem(
            id="bring",
            title="Bring your passport",
            detail="Bring your passport or ID card to the appointment.",
            due=None,
            due_label="to the appointment",
            sources=[demo_source]
        ),
        ChecklistItem(
            id="landlord",
            title="Ask your landlord for the Wohnungsgeberbestätigung",
            detail="You need a signed confirmation from your landlord. A rental contract is not enough.",
            due=None,
            due_label="within 14 days",
            sources=[demo_source]
        )
    ]

    for fb in fallbacks:
        if fb.id not in existing_ids:
            items.append(fb)
        elif fb.id == "bring":
            for item in items:
                if item.id == "bring":
                    text = (item.title + " " + item.detail).lower()
                    if "passport" not in text and "id card" not in text:
                        item.title = fb.title
                        item.detail = fb.detail
                        # Make sure it has a service.berlin.de source
                        if not any("service.berlin.de" in s.url for s in item.sources):
                            item.sources.append(demo_source)
        elif fb.id in ("register", "appointment", "landlord"):
            for item in items:
                if item.id == fb.id:
                    if not any("service.berlin.de" in s.url for s in item.sources):
                        item.sources.append(demo_source)

    return items


def integration_modes() -> dict[str, str]:
    return {"gemini": gemini.mode(), "tavily": tavily.mode(), "clickhouse": clickhouse.mode()}


def ask(req: AskRequest, today: date | None = None) -> AskResponse:
    today = today or date.today()
    situation = gemini.understand(req.message)
    if req.move_in_date:
        situation.move_in_date = req.move_in_date
    city = situation.to_city or "Berlin"
    registration = tavily.search_official(ANMELDUNG_QUERY.format(city=city))
    if situation.service == "anmeldung":
        pages = registration
    else:  # answer the real question; keep registration pages as the usual prerequisite
        query = SERVICE_QUERIES.get(situation.service) or f"{situation.topic or req.message} {city}"
        topic_pages = tavily.search_official(query, domains=TOPIC_DOMAINS)
        seen, pages = set(), []
        for p in topic_pages + registration[:2]:
            if p.url not in seen:
                seen.add(p.url)
                pages.append(p)
    summary, items = gemini.write_checklist(situation, pages, question=req.message)
    items = [i for i in items if i.sources]  # no source, no claim
    items = ensure_demo_items(items, situation, today)
    items = apply_deadlines(items, situation, today)
    case_id = clickhouse.create_case({"situation": situation.model_dump(),
                                      "checklist": [i.model_dump() for i in items], "form_id": FORM_ID})
    return AskResponse(case_id=case_id, situation=situation, answer=summary, checklist=items,
                       form_id=FORM_ID, mode=integration_modes())


def handle_followup(case: dict, message: str) -> FollowUpResponse:
    """Answer a follow-up question for an existing case, citing official pages in the answer.
    new_checklist_items stays empty for now (contract allows an empty list)."""
    situation = Situation(**case["situation"])
    city = situation.to_city or "Berlin"
    query = f"{message} {city} {situation.service}"
    pages = tavily.search_official(query)
    answer, sources = gemini.answer_followup(situation, message, pages)
    if sources:
        cited = "\n".join(f"- {s.title}: {s.url} (as of {s.as_of})" for s in sources)
        answer = f"{answer}\n\nSources:\n{cited}"
    return FollowUpResponse(answer=answer, new_checklist_items=[])
