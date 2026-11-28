"""The Amtshelfer agent: message -> situation -> official sources -> sourced checklist.
Deadlines are computed here in code (never by the LLM) from the move-in date."""

import re
import time
from datetime import date, timedelta

from app.integrations import clickhouse, gemini, tavily
from app.models import AskRequest, AskResponse, ChecklistItem, FollowUpResponse, Situation

REGISTRATION_DAYS = 14  # BMG § 17 (1)
ANMELDUNG_QUERY = "Anmeldung Wohnung {city} Bürgeramt Unterlagen Frist offizielle Seite"
FEDERAL_DOMAINS = ["bundesportal.de", "gesetze-im-internet.de", "bundesregierung.de", "make-it-in-germany.com",
                   "bamf.de", "verbraucherzentrale.de", "bafin.de", "bundesbank.de"]
CITY_DOMAINS = {  # official city portals; other cities fall back to federal sources
    "berlin": ["service.berlin.de", "berlin.de"],
    "münchen": ["muenchen.de", "stadt.muenchen.de"],
    "hamburg": ["hamburg.de"],
    "köln": ["stadt-koeln.de"],
    "frankfurt": ["frankfurt.de"],
    "stuttgart": ["stuttgart.de"],
    "düsseldorf": ["duesseldorf.de"],
    "leipzig": ["leipzig.de"],
    "dresden": ["dresden.de"],
    "bonn": ["bonn.de"],
}
CITY_ALIASES = {"munich": "münchen", "muenchen": "münchen", "cologne": "köln", "koeln": "köln",
                "frankfurt am main": "frankfurt", "duesseldorf": "düsseldorf", "dusseldorf": "düsseldorf"}


def city_key(city: str) -> str:
    c = (city or "Berlin").strip().lower()
    return CITY_ALIASES.get(c, c)


def city_domains(city: str) -> list[str] | None:
    """No domain limits: the whole web is searched; official pages are ranked first by tavily."""
    return None


def city_name(city: str) -> str:
    """German spelling for search queries (Munich -> München)."""
    k = city_key(city)
    return k.title() if k in CITY_DOMAINS else (city or "Berlin")
SERVICE_QUERIES = {"bank_account": "Bankkonto eröffnen als Neuzuwanderer Basiskonto Voraussetzungen Unterlagen"}
FORM_ID = "berlin-anmeldung"


def dedupe_sources(items: list[ChecklistItem]) -> list[ChecklistItem]:
    for item in items:
        seen = set()
        unique_sources = []
        for src in item.sources:
            url = src.url
            if "service.berlin.de" in url:
                url = re.sub(r'/standort/\d+', '', url.replace('/de_plain', '')).rstrip('/')
            
            if url not in seen:
                seen.add(url)
                src.url = url
                unique_sources.append(src)
        item.sources = unique_sources
    return items


def apply_deadlines(items: list[ChecklistItem], situation: Situation, today: date) -> list[ChecklistItem]:
    try:
        moved = date.fromisoformat(situation.move_in_date) if situation.move_in_date else today
    except ValueError:
        moved = today
    deadline = moved + timedelta(days=REGISTRATION_DAYS)
    for item in items:
        if item.id == "register":
            item.due = deadline.isoformat()
            item.due_label = f"by {deadline.day} {deadline:%b}"
    
    return items


def integration_modes() -> dict[str, str]:
    return {"gemini": gemini.mode(), "tavily": tavily.mode(), "clickhouse": clickhouse.mode()}


def ask(req: AskRequest, today: date | None = None) -> AskResponse:
    start_time = time.monotonic()
    budget_s = 25.0
    
    def rem() -> float:
        return max(1.0, budget_s - (time.monotonic() - start_time))

    today = today or date.today()
    situation = gemini.understand(req.message, timeout=rem())
    if req.move_in_date:
        situation.move_in_date = req.move_in_date
    city = situation.to_city or "Berlin"
    domains = city_domains(city)
    registration = tavily.search_official(ANMELDUNG_QUERY.format(city=city_name(city)), domains=domains)
    if situation.service == "anmeldung":
        pages = registration
    else:  # answer the real question; keep registration pages as the usual prerequisite
        query = SERVICE_QUERIES.get(situation.service) or f"{situation.topic or req.message} {city_name(city)}"
        topic_pages = tavily.search_official(f"{query} {city_name(city)}", domains=domains)
        seen, pages = set(), []
        for p in topic_pages + registration[:2]:
            if p.url not in seen:
                seen.add(p.url)
                pages.append(p)
    summary, items = gemini.write_checklist(situation, pages, question=req.message, timeout=rem())
    items = [i for i in items if i.sources]  # no source, no claim
    items = dedupe_sources(items)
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
    pages = tavily.search_official(query, domains=city_domains(city))
    answer, sources = gemini.answer_followup(situation, message, pages)
    if sources:
        cited = "\n".join(f"- {s.title}: {s.url} (as of {s.as_of})" for s in sources)
        answer = f"{answer}\n\nSources:\n{cited}"
    return FollowUpResponse(answer=answer, new_checklist_items=[])
