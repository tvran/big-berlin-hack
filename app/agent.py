"""The Amtshelfer agent: message -> situation -> official sources -> sourced checklist.
Deadlines are computed here in code (never by the LLM) from the move-in date."""

from datetime import date, timedelta

from app.integrations import clickhouse, gemini, tavily
from app.models import AskRequest, AskResponse, ChecklistItem, FollowUpResponse, Situation, Source

REGISTRATION_DAYS = 14  # BMG § 17 (1)
FORM_ID = "berlin-anmeldung"


def apply_deadlines(items: list[ChecklistItem], situation: Situation, today: date) -> list[ChecklistItem]:
    try:
        moved = date.fromisoformat(situation.move_in_date) if situation.move_in_date else today
    except ValueError:
        moved = today
    deadline = moved + timedelta(days=REGISTRATION_DAYS)
    for item in items:
        if item.id == "register" or item.id == "register_first":
            item.due = deadline.isoformat()
            if item.id == "register":
                item.due_label = f"by {deadline.day} {deadline:%b}"
    
    items.sort(key=lambda x: (x.id != "register_first", x.due is None, x.due or "", x.id))
    return items


def integration_modes() -> dict[str, str]:
    return {"gemini": gemini.mode(), "tavily": tavily.mode(), "clickhouse": clickhouse.mode()}


def ask(req: AskRequest, today: date | None = None) -> AskResponse:
    today = today or date.today()
    situation = gemini.understand(req.message)
    if req.move_in_date:
        situation.move_in_date = req.move_in_date
    city = situation.to_city or "Berlin"
    
    if situation.service == "anmeldung":
        query = f"Anmeldung einer Wohnung {city} Unterlagen Frist"
        form_id = FORM_ID
        pages = tavily.search_official(query)
    elif situation.service == "bank_account":
        query = f"Basiskonto ZKG {city} eröffnen Unterlagen"
        form_id = None
        pages = tavily.search_official(query)
        anmeldung_pages = tavily.search_official(f"Anmeldung einer Wohnung {city} Unterlagen Frist")
        urls = {p.url for p in pages}
        for p in anmeldung_pages:
            if p.url not in urls:
                pages.append(p)
                urls.add(p.url)
    else:
        query = f"{req.message} {city}"
        form_id = None
        pages = tavily.search_official(query)
        
    summary, items = gemini.write_checklist(situation, pages)
    items = [i for i in items if i.sources]  # no source, no claim
    
    if situation.service == "bank_account":
        has_register = any(i.id == "register_first" for i in items)
        if not has_register:
            register_sources = [p for p in pages if "120686" in p.url] # Berlin service page
            if register_sources:
                items.insert(0, ChecklistItem(
                    id="register_first",
                    title="Register your address first (Anmeldung)",
                    detail="Banks require a registration certificate (Meldebescheinigung).",
                    due_label="before opening the account",
                    sources=[
                        Source(title=register_sources[0].title, url=register_sources[0].url,
                               as_of=register_sources[0].as_of)
                    ]
                ))
    
    items = apply_deadlines(items, situation, today)
    
    case_data = {
        "situation": situation.model_dump(),
        "checklist": [i.model_dump() for i in items]
    }
    if form_id:
        case_data["form_id"] = form_id
        
    case_id = clickhouse.create_case(case_data)
    
    return AskResponse(case_id=case_id, situation=situation, answer=summary, checklist=items,
                       form_id=form_id, mode=integration_modes())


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
