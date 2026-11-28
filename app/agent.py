"""The Amtshelfer agent: message -> situation -> official sources -> sourced checklist.
Deadlines are computed here in code (never by the LLM) from the move-in date."""

from datetime import date, timedelta

from app.integrations import clickhouse, gemini, tavily
from app.integrations.tavily import Page
from app.models import AskRequest, AskResponse, ChecklistItem, FollowUpResponse, Situation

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


DEMO_IDS = ("register", "appointment", "bring", "landlord")
# Words that mark a non-demo Gemini item as a repeat of the appointment / bring step,
# e.g. id "prepare": "Prepare your documents and book an appointment".
_OVERLAP_IDS = {"prepare", "documents", "docs", "book", "booking", "termin", "id", "passport"}
_OVERLAP_WORDS = ("appointment", "termin", "document", "passport", "id card", "unterlagen")


def _overlaps_demo(item: ChecklistItem) -> bool:
    if item.id in _OVERLAP_IDS:
        return True
    text = f"{item.id} {item.title} {item.detail}".lower()
    return any(w in text for w in _OVERLAP_WORDS)


def ensure_demo_items(items: list[ChecklistItem], situation: Situation,
                      pages: list[Page]) -> list[ChecklistItem]:
    """Guarantee the 4 demo items for an Anmeldung, using the hand-checked items from
    gemini.demo_checklist (real pages, their own as_of). Gemini's items win when present."""
    if situation.service != "anmeldung":
        return items
    checked = {i.id: i for i in gemini.demo_checklist(pages)}
    by_id = {i.id: i for i in items}

    bring = by_id.get("bring")
    if bring is not None:
        text = f"{bring.title} {bring.detail}".lower()
        if "passport" not in text and "id card" not in text and "ausweis" not in text:
            items = [checked["bring"] if i is bring else i for i in items]
            by_id["bring"] = checked["bring"]

    added = [checked[i] for i in DEMO_IDS if i not in by_id]
    if any(i.id in ("appointment", "bring") for i in added):
        # The hand-checked step now covers it: drop Gemini's overlapping extra item.
        items = [i for i in items if i.id in DEMO_IDS or not _overlaps_demo(i)]
    return items + added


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
    items = ensure_demo_items(items, situation, pages)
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
