"""The BureauCat agent: message -> situation -> official sources -> sourced checklist.
Deadlines are computed here in code (never by the LLM) from the move-in date."""

import hashlib
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from app import forms, metrics, providers, safety, singleflight, store
from app.config import allow_stubs, require
from app.domains import FEDERAL_DOMAINS, official_domains
from app.forms import FORM_FILES
from app.forms import preview as fp
from app.integrations import clickhouse, gemini, tavily
from app.integrations.data_loader import get_city_documents
from app.integrations.gemini import classify, demo_checklist
from app.integrations.tavily import Page
from app.models import AskRequest, AskResponse, ChecklistItem, FollowUpResponse, SearchTransparency, Situation, Source

log = logging.getLogger(__name__)
REGISTRATION_DAYS = 14  # BMG § 17 (1)
ANMELDUNG_QUERY = "Anmeldung Wohnung {city} Bürgeramt Unterlagen Frist offizielle Seite"
CITY_DOMAINS = {  # official city portals; other cities fall back to federal sources
    "berlin": ["service.berlin.de", "berlin.de"],
    "münchen": ["stadt.muenchen.de", "muenchen.de"],
    "hamburg": ["hamburg.de", "fhh1.hamburg.de"],
    "köln": ["stadt-koeln.de"],
    "frankfurt": ["frankfurt.de"],
    "bonn": ["bonn.de"],
    "dortmund": ["dortmund.de"],
    "karlsruhe": ["karlsruhe.de"],
    "münster": ["stadt-muenster.de"],
    "dresden": ["dresden.de"],
    "bremen": ["buergerservice.bremen.de"],
    "bielefeld": ["bielefeld.de"],
}
CITY_ALIASES = {"munich": "münchen", "muenchen": "münchen", "cologne": "köln", "koeln": "köln",
                "frankfurt am main": "frankfurt", "duesseldorf": "düsseldorf", "dusseldorf": "düsseldorf"}


def city_key(city: str) -> str:
    c = (city or "Berlin").strip().lower()
    return CITY_ALIASES.get(c, c)


def city_domains(city: str) -> list[str]:
    """Return official city and federal domains to restrict search to official sources only."""
    allowed = CITY_DOMAINS.get(city_key(city), []) + FEDERAL_DOMAINS
    off = set(official_domains())
    return [d for d in allowed if d in off]


def city_name(city: str) -> str:
    """German spelling for search queries (Munich -> München)."""
    k = city_key(city)
    return k.title() if k in CITY_DOMAINS else (city or "Berlin")
SERVICE_QUERIES = {
    "bank_account": "Bankkonto eröffnen als Neuzuwanderer Basiskonto Voraussetzungen Unterlagen {city}",
    "kindergeld": "Kindergeld beantragen Neugeborene Geburt Familienkasse Voraussetzungen {city}",
    "wohngeld": "Wohngeld beantragen Mietzuschuss Voraussetzungen Unterlagen {city}"
}
FORM_ID = "berlin-anmeldung"
OUT_OF_SCOPE = ("I can help with many different things related to German bureaucracy (allowed bureaucratic topics "
                "include Anmeldung, taxes, child benefit, residence permits, housing benefit, etc.), "
                "but I don't answer random questions. "
                "Try for example: “I moved from Bonn to Berlin. How do I register?”")


def dedupe_sources(items: list[ChecklistItem]) -> list[ChecklistItem]:
    for item in items:
        seen = set()
        unique_sources = []
        for src in item.sources:
            url = src.url
            if "service.berlin.de" in url:
                url = url.replace('/de_plain', '').rstrip('/')
                url = re.sub(r'/(standort/\d+|en|uk|tr|ru)$', '', url)
            
            if url not in seen:
                seen.add(url)
                src.url = url
                unique_sources.append(src)
        item.sources = unique_sources
    return items


def is_application_step(item: ChecklistItem) -> bool:
    text = f"{item.id} {item.title}".lower()
    return any(w in text for w in ("apply", "submit", "application", "antrag", "beantragen"))


def apply_deadlines(items: list[ChecklistItem], situation: Situation, today: date) -> list[ChecklistItem]:
    service = situation.service.lower()
    if service == "other" and situation.topic:
        topic = situation.topic.lower()
        if "elterngeld" in topic:
            service = "elterngeld"
        elif "kinderzuschlag" in topic or "kiz" in topic:
            service = "kinderzuschlag"
        elif "kindergeld" in topic:
            service = "kindergeld"
        elif "wohngeld" in topic:
            service = "wohngeld"

    if service == "anmeldung":
        try:
            moved = date.fromisoformat(situation.move_in_date) if situation.move_in_date else today
        except ValueError:
            moved = today
        deadline = moved + timedelta(days=REGISTRATION_DAYS)
        for item in items:
            if item.id in ("register", "landlord"):
                item.due = deadline.isoformat()
                item.due_label = f"by {deadline.day} {deadline:%b}"
    elif service == "wohngeld":
        for item in items:
            if is_application_step(item):
                item.due_label = "this month"
                item.detail = f"paid only from the month you apply (not retroactively). {item.detail}".strip()
    elif service == "kindergeld":
        for item in items:
            if is_application_step(item):
                item.due_label = "within 6 months"
                detail = f"paid retroactively only 6 months before the month the application arrives. {item.detail}"
                item.detail = detail.strip()
    elif service == "elterngeld":
        for item in items:
            if is_application_step(item):
                item.due_label = "within 3 months"
                item.detail = f"paid retroactively at most 3 months before application. {item.detail}".strip()
    elif service == "kinderzuschlag":
        for item in items:
            if is_application_step(item):
                item.due_label = "this month"
                item.detail = f"paid from the month of application, granted for 6 months. {item.detail}".strip()
    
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
    checked = {i.id: i for i in demo_checklist(pages)}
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


def determine_form_id(city: str, service: str, topic: str | None = None, message: str = "") -> str:
    """Official library form for the city (forms.determine_form_id), else a federal demo form, else not-supported."""
    service_lower = service.lower()
    official = forms.determine_form_id(city, service_lower, f"{topic or ''} {message}")
    if official:
        return official

    if service_lower in FORM_FILES:
        return service_lower

    if service_lower == "kindergeld":
        return "kg1"

    if service_lower == "other":
        text = f"{topic or ''} {message}".lower()
        if "kindergeld" in text or "kg1" in text:
            return "kg1"
        if "wohngeld" in text:
            return "wohngeld"
        
    return "not-supported"


@dataclass
class _CacheEntry:
    situation: Situation
    summary: str
    items: list[ChecklistItem]
    form_id: str
    created_at: float
    search_transparency: list[SearchTransparency] | None = None


# Answer caches (live results only; stubs and fallback responses are never cached):
# 1. exact message (normalised) -> answer, checked BEFORE understand (no Gemini call at all), CACHE_TTL_S;
# 2. situation (service, city, origin type, people, language[, topic]) -> answer, checked right AFTER
#    understand, so a differently worded question about the same situation skips search + checklist, SITUATION_TTL_S.
# Each worker keeps an in-memory copy; the shared SQLite store (app/store.py) makes hits work across workers.
_cache: dict[str, _CacheEntry] = {}
CACHE_TTL_S = float(os.environ.get("AGENT_CACHE_TTL_S", "86400"))  # 24 hours
SITUATION_TTL_S = float(os.environ.get("AGENT_SITUATION_CACHE_TTL_S", str(6 * 3600)))  # 6 hours
MAX_CACHED_MESSAGE = 500
MAP_FIELDS_TTL_S = 3600.0
# Identical questions asked at the same moment wait this long for the first one's answer (single-flight).
COALESCE_WAIT_S = float(os.environ.get("AGENT_COALESCE_WAIT_S", "40"))


def clear_cache() -> None:
    """Clear the in-memory and shared answer caches (used in tests)."""
    _cache.clear()
    if _shared_cache():
        store.clear("answer:")


def is_cache_enabled() -> bool:
    return os.environ.get("AGENT_CACHE_ENABLED", "1") != "0"


def _shared_cache() -> bool:
    return os.environ.get("AGENT_SHARED_CACHE", "1") != "0"


SIMPLE_QUESTION_PATTERNS = [
    re.compile(r"how (do|can) i register", re.IGNORECASE),
    re.compile(r"i moved (from .+) to", re.IGNORECASE),
    re.compile(r"i moved to", re.IGNORECASE),
    re.compile(r"anmeldung", re.IGNORECASE),
    re.compile(r"kindergeld", re.IGNORECASE),
    re.compile(r"wohngeld", re.IGNORECASE),
    re.compile(r"bank account|bankkonto", re.IGNORECASE),
]


def is_simple_question(message: str) -> bool:
    """Identify frequent simple questions (e.g. standard Anmeldung queries)."""
    msg = message.strip()
    if not msg or len(msg) > 200:
        return False
    return any(p.search(msg) for p in SIMPLE_QUESTION_PATTERNS)


def _cache_key(message: str) -> str:
    """Deterministic hash for normalized simple query string."""
    normalized = re.sub(r"[^\w\s]", "", message.strip().lower())
    normalized = re.sub(r"\s+", " ", normalized)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


EU_COUNTRIES = {
    "austria", "belgium", "bulgaria", "croatia", "cyprus", "czechia", "czech republic", "denmark", "estonia",
    "finland", "france", "greece", "hungary", "ireland", "italy", "latvia", "lithuania", "luxembourg", "malta",
    "netherlands", "poland", "portugal", "romania", "slovakia", "slovenia", "spain", "sweden",
    # EEA + Switzerland: same freedom of movement for registration purposes
    "iceland", "liechtenstein", "norway", "switzerland",
    "österreich", "belgien", "frankreich", "italien", "niederlande", "polen", "spanien", "schweden", "schweiz",
}
GERMANY = {"germany", "deutschland", "de", "brd"}


def origin_type(situation: Situation) -> str:
    """'de' (moved within Germany / unknown origin), 'eu' (EU/EEA/CH) or 'non_eu'."""
    country = (situation.from_country or "").strip().lower()
    if country:
        if country in GERMANY:
            return "de"
        return "eu" if country in EU_COUNTRIES else "non_eu"
    origin = (situation.from_city or "").strip().lower()
    if origin in EU_COUNTRIES:
        return "eu"
    return "de"   # a bare city with no country: understand() infers from_country for foreign cities


def situation_key(situation: Situation) -> str | None:
    """Cache key for 'the same situation'. Topic is part of it only for 'other' (free-form goals)."""
    if situation.service == "out_of_scope":
        return None
    parts = [situation.service, city_key(situation.to_city or "Berlin"), origin_type(situation),
             str(situation.people or 1), (situation.language or "en").lower()[:2]]
    if situation.service == "other":
        parts.append(re.sub(r"\W+", " ", (situation.topic or "").lower()).strip())
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _cache_get(key: str, ttl_s: float) -> _CacheEntry | None:
    entry = _cache.get(key)
    if entry and time.monotonic() - entry.created_at < ttl_s:
        return entry
    if entry is None and _shared_cache():
        raw = store.get(f"answer:{key}")
        if raw and time.time() - raw["created_wall"] < ttl_s:
            st_raw = raw.get("search_transparency")
            st = [SearchTransparency(**t) for t in st_raw] if st_raw else None
            entry = _CacheEntry(situation=Situation(**raw["situation"]), summary=raw["summary"],
                                items=[ChecklistItem(**i) for i in raw["items"]], form_id=raw["form_id"],
                                created_at=time.monotonic() - (time.time() - raw["created_wall"]),
                                search_transparency=st)
            _cache[key] = entry
            return entry
    return None


def _cache_put(key: str, entry: _CacheEntry, ttl_s: float) -> None:
    _cache[key] = entry
    if _shared_cache():
        st_dict = [t.model_dump() for t in entry.search_transparency] if entry.search_transparency else None
        store.put(f"answer:{key}", {"situation": entry.situation.model_dump(), "summary": entry.summary,
                                    "items": [i.model_dump() for i in entry.items], "form_id": entry.form_id,
                                    "created_wall": time.time(),
                                    "search_transparency": st_dict}, ttl_s)


# Searches run on a shared pool so a speculative search can outlive the request that started it.
_search_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="search")
_CITY_HINT = re.compile(r"\b(?:to|in|nach|into)\s+([A-ZÄÖÜ][\wäöüß-]+(?:\s+am\s+Main)?)")


def guess_city(message: str) -> str:
    """Cheap city guess for the speculative search: 'to/in <City>' first, else any known city named, else Berlin."""
    known = set(CITY_DOMAINS) | set(CITY_ALIASES) | {"berlin"}
    for m in _CITY_HINT.finditer(message):
        if city_key(m.group(1)) in known:
            return m.group(1)
    low = message.lower()
    hits = [(low.rfind(c), c) for c in known if re.search(rf"\b{re.escape(c)}\b", low)]
    return max(hits)[1].title() if hits else "Berlin"


def search_plan(service: str, city: str, topic: str) -> list[str]:
    reg_query = ANMELDUNG_QUERY.format(city=city_name(city))
    raw_query = SERVICE_QUERIES.get(service)
    query = raw_query.format(city=city_name(city)) if raw_query else f"{topic} {city_name(city)} Unterlagen Frist"
    return [reg_query] if service == "anmeldung" else [query, reg_query]


def _merge_pages(*groups: list[Page], limit: int = 4) -> list[Page]:
    seen, out = set(), []
    for group in groups:
        for p in group:
            if p.url not in seen and len(out) < limit:
                seen.add(p.url)
                out.append(p)
    return out


def _cached_response(entry: _CacheEntry, req: AskRequest, today: date, step, defer,
                     answer_time_ms: int = 0, situation: Situation | None = None) -> AskResponse:
    """situation: the freshly understood one (situation-cache hit); the cached one is used for exact hits."""
    if not allow_stubs():
        require("GEMINI_API_KEY", "Gemini", gemini.IMPLEMENTED)
        require("TAVILY_API_KEY", "Tavily", tavily.IMPLEMENTED)
    cached_situation = (situation or entry.situation).model_copy(deep=True)
    if req.move_in_date:
        cached_situation.move_in_date = req.move_in_date
    cached_items = [i.model_copy(deep=True) for i in entry.items]
    cached_items = apply_deadlines(cached_items, cached_situation, today)
    step("done", f"Done: {len(cached_items)} steps, every one linked to its source")

    case_id = _create_case(cached_situation, cached_items, entry.form_id, defer,
                           answer_time_ms=answer_time_ms,
                           form_fn=lambda: _prefill_form(req.message, entry.form_id))
    cached_st = [t.model_copy(deep=True) for t in entry.search_transparency] if entry.search_transparency else None
    return AskResponse(
        case_id=case_id,
        situation=cached_situation,
        answer=entry.summary,
        checklist=cached_items,
        form_id=entry.form_id,
        mode={"gemini": "cached", "tavily": "cached", "clickhouse": clickhouse.mode()},
        search_transparency=cached_st,
    )


def _prefill_form(message: str, form_id: str) -> dict[str, Any]:
    """Form fields Gemini can read from the message (sensitive keys are filtered in map_fields)."""
    if not form_id or form_id == "not-supported":
        return {}
    # Same message + form = same fields: repeated questions (the demo sentence) skip this Gemini call.
    key = f"mapf:{form_id}:{_cache_key(message)}"
    lease = None
    if is_cache_enabled():
        # Runs after the answer is sent, before the case write: wait briefly for an identical in-flight prefill.
        cached, lease = singleflight.lead_or_wait(key, lambda: store.get(key), wait_s=4, kind="map_fields")
        if cached is not None:
            metrics.inc("bbh_cache_total", cache="map_fields", result="hit")
            return cached
    metrics.inc("bbh_cache_total", cache="map_fields", result="miss")
    try:
        fields = gemini.map_fields(message, form_id)
        if not isinstance(fields, dict):
            return {}
        if is_cache_enabled():
            # Empty = nothing to prefill (or a failed call, which map_fields swallows): remember it briefly too,
            # otherwise every repeat of a question without personal details costs a Gemini call.
            store.put(key, fields, MAP_FIELDS_TTL_S if fields else 600)
        return fields
    except Exception as e:  # noqa: BLE001 - prefill is best effort
        log.warning("map_fields failed: %s", type(e).__name__)
        return {}
    finally:
        if lease:
            lease.release()


def _create_case(situation: Situation, items: list[ChecklistItem], form_id: str, defer,
                 answer_time_ms: int = 0, form_fn: Callable[[], dict[str, Any]] | None = None) -> str:
    """Store the case. With defer (a background-task runner), the form prefill (a Gemini call) and the
    ClickHouse write happen after the answer is sent; the case id is generated here so the response does not
    wait for them. Without defer, both run inline."""
    data = {"situation": situation.model_dump(), "checklist": [i.model_dump() for i in items], "form_id": form_id}

    def with_form() -> dict[str, Any]:
        form = form_fn() if form_fn else {}
        if not isinstance(form, dict):
            form = {}
        if form_id and form_id != "not-supported":
            missing = fp.missing_required(form_id, fp.build_fields(form_id, form, set()))
        else:
            missing = []
        base = {**data, "missing_documents": missing, "answer_time_ms": answer_time_ms}
        return {**base, "form": form} if form else base

    if defer is None:
        return clickhouse.create_case(with_form())
    case_id = uuid.uuid4().hex[:12]

    def write() -> None:
        try:
            clickhouse.create_case(with_form(), case_id=case_id)
        except Exception as e:  # noqa: BLE001 - the answer is already out; log for the error watcher
            log.error("background case write failed for %s: %s: %s", case_id, type(e).__name__, str(e)[:200])

    defer(write)
    return case_id


def ask(req: AskRequest, today: date | None = None, progress=None,
        on_item: Callable[[ChecklistItem], None] | None = None, defer=None) -> AskResponse:
    """progress(kind, text) is called with live steps (understand/search/found/write/done) for the streaming UI.
    on_item(item) receives each checklist item as soon as Gemini has written it (streamed; already sourced and
    with its deadline). The returned AskResponse stays the authoritative, complete answer.
    defer(fn) runs fn after the response is sent (case write); without it, the case is written inline."""
    step = progress or (lambda kind, text: None)
    start_time = time.monotonic()
    budget_s = float(os.environ.get("ASK_BUDGET_S", "60"))  # Gemini needs ~10-20 s for the checklist

    def rem() -> float:
        return max(1.0, budget_s - (time.monotonic() - start_time))

    today = today or date.today()
    reason = safety.injection_reason(req.message)
    if reason:                                   # no provider call, no case
        metrics.inc("bbh_blocked_messages_total", reason=reason)
        return AskResponse(case_id="", situation=Situation(service="out_of_scope", topic="blocked"),
                           answer=safety.BLOCKED_ANSWER, checklist=[], form_id="", mode=integration_modes())
    cacheable_message = not req.clarify and is_cache_enabled() and len(req.message.strip()) <= MAX_CACHED_MESSAGE
    queue_said = []

    def on_queue(seconds: int) -> None:
        if not queue_said:
            queue_said.append(seconds)
            step("queue", f"High demand right now: your answer starts in about {seconds} s…")

    token = providers.on_queue.set(on_queue)
    lease = None
    try:
        if cacheable_message:
            ck = _cache_key(req.message)
            entry, lease = singleflight.lead_or_wait(
                f"answer:{ck}", lambda: _cache_get(ck, CACHE_TTL_S), wait_s=COALESCE_WAIT_S, kind="answer",
                on_wait=lambda: step("queue", "Someone just asked the same question: sharing that answer…"))
            metrics.inc("bbh_cache_total", cache="answer", result="hit" if entry else "miss")
            if entry:
                return _cached_response(entry, req, today, step, defer, int((time.monotonic() - start_time) * 1000))
        return _ask_live(req, today, step, on_item, defer, rem, cacheable_message, start_time)
    finally:
        if lease:
            lease.release()
        providers.on_queue.reset(token)


def _ask_live(
    req: AskRequest, today: date, step, on_item, defer, rem, cacheable_message: bool, start_time: float
) -> AskResponse:
    # Speculative search: start the likely Tavily searches from the raw message while Gemini reads it.
    speculative: dict[tuple[str, str], Future] = {}
    guessed_service, guessed_city = classify(req.message), guess_city(req.message)
    if not req.clarify and guessed_service != "out_of_scope" and not get_city_documents(guessed_city, guessed_service):
        spec_domains = city_domains(guessed_city)
        for q in search_plan(guessed_service, guessed_city, req.message.strip()[:150]):
            speculative[(q, city_key(guessed_city))] = _search_pool.submit(
                lambda q=q, dom=spec_domains: tavily.search_official(q, domains=dom))

    step("understand", "Understanding your question…")
    situation = gemini.understand(req.message, timeout=rem())
    destination = (req.destination_city or "").strip()
    if req.clarify and destination:
        situation.to_city = destination
        situation.city_assumed = False
    if (req.clarify and situation.service == "anmeldung"
            and not re.search(r"abmeldung|deregister", req.message, re.I)
            and (not situation.to_city or situation.city_assumed)):
        return AskResponse(case_id="", situation=situation, answer="", checklist=[], form_id="",
                           mode=integration_modes(), clarification="destination_city")
    if not situation.to_city:
        situation.to_city = "Berlin"
        situation.city_assumed = True

    step("understood", f"Topic: {(situation.topic or situation.service).replace('_', ' ')}"
                       + (f" · {situation.from_city} → {situation.to_city}" if situation.from_city else
                          (f" · {situation.to_city}" if situation.to_city else "")))
    if situation.service == "out_of_scope":      # no search, no checklist, no case
        return AskResponse(case_id="", situation=situation, answer=OUT_OF_SCOPE, checklist=[], form_id="",
                           mode=integration_modes())
    if req.move_in_date:
        situation.move_in_date = req.move_in_date
    if req.language:                               # the UI language picker overrides detection
        situation.language = req.language.lower()
    city = situation.to_city or "Berlin"

    skey = situation_key(situation) if is_cache_enabled() else None
    sit_lease = None
    if skey:
        entry, sit_lease = singleflight.lead_or_wait(
            f"sit:{skey}", lambda: _cache_get(f"sit:{skey}", SITUATION_TTL_S), wait_s=COALESCE_WAIT_S,
            kind="situation",
            on_wait=lambda: step("queue", "Someone in the same situation just asked: sharing that answer…"))
        metrics.inc("bbh_cache_total", cache="situation", result="hit" if entry else "miss")
        if entry:
            if cacheable_message:   # the next identical message skips understand (a Gemini call) as well
                own = situation.model_copy(deep=True)
                own.move_in_date = None if req.move_in_date else own.move_in_date
                _cache_put(_cache_key(req.message), _CacheEntry(
                    situation=own, summary=entry.summary, items=[i.model_copy(deep=True) for i in entry.items],
                    form_id=entry.form_id, created_at=time.monotonic()), SITUATION_TTL_S)
            ans_time = int((time.monotonic() - start_time) * 1000)
            return _cached_response(entry, req, today, step, defer, ans_time, situation=situation)
    try:
        return _answer(req, today, step, on_item, defer, rem, cacheable_message, situation, start_time, city, skey,
                       guessed_service, guessed_city, speculative)
    finally:
        if sit_lease:
            sit_lease.release()


def _answer(req: AskRequest, today: date, step, on_item, defer, rem, cacheable_message: bool,
            situation: Situation, start_time: float, city: str, skey: str | None,
            guessed_service: str, guessed_city: str,
            speculative: dict) -> AskResponse:
    form_id = determine_form_id(city, situation.service, situation.topic, req.message)
    if form_id == "not-supported" and situation.from_city:
        # Deregistration happens in the city you LEAVE (to_city may be abroad or empty).
        leaving = forms.determine_form_id(situation.from_city, situation.service,
                                          f"{situation.topic or ''} {req.message}")
        if leaving and leaving.endswith("-abmeldung"):
            form_id = leaving

    search_transparency: list[SearchTransparency] = []
    pages = get_city_documents(city, situation.service)
    if not pages:
        domains = city_domains(city)
        topic = situation.topic or req.message
        if (situation.service == guessed_service == "other"
                and city_key(city) == city_key(guessed_city)):
            topic = req.message.strip()[:150]   # same goal and city: the raw-message search is close enough
        queries = search_plan(situation.service, city, topic)
        for q in queries:
            step("search", f"Searching official sources: “{q}”")
        futures = [speculative.get((q, city_key(city)))
                   or _search_pool.submit(tavily.search_official, q, domains=domains) for q in queries]
        
        results = []
        for i, f in enumerate(futures):
            q = queries[i]
            res = f.result()
            
            filtered_res = []
            for p in res:
                host = p.url.split("/")[2].removeprefix("www.").split(":")[0].lower()
                if any(host == d or host.endswith("." + d) for d in domains):
                    filtered_res.append(p)
            
            final_q = q
            if len(filtered_res) < 2 and city_name(city).lower() not in q.lower():
                q_retry = f"{q} {city_name(city)}"
                final_q = q_retry
                step("search", f"Searching official sources again: “{q_retry}”")
                res_retry = tavily.search_official(q_retry, domains=domains)
                filtered_res = []
                for p in res_retry:
                    host = p.url.split("/")[2].removeprefix("www.").split(":")[0].lower()
                    if any(host == d or host.endswith("." + d) for d in domains):
                        filtered_res.append(p)
            
            search_transparency.append(SearchTransparency(
                query=final_q,
                pages=[Source(title=p.title, url=p.url, as_of=p.as_of) for p in filtered_res]
            ))
            results.append(filtered_res)
        registration = results[-1]
        topic_pages = results[0]
        found = {p.url.split("/")[2].removeprefix("www.") for r in results for p in r}
        step("found", f"Found {sum(len(r) for r in results)} pages on {', '.join(sorted(found)[:5])}")
        if situation.service == "anmeldung":
            pages = registration[:gemini.MAX_PAGES]
        else:
            pages = _merge_pages(topic_pages[:3], registration[:1], topic_pages[3:], registration[1:2],
                                 limit=gemini.MAX_PAGES)
    elif situation.service != "anmeldung":
        # If we got local docs for non-anmeldung, also append local anmeldung docs as prerequisite
        reg_pages = get_city_documents(city, "anmeldung")
        if not reg_pages:
            domains = city_domains(city)
            q_reg = ANMELDUNG_QUERY.format(city=city_name(city))
            raw_reg_pages = tavily.search_official(q_reg, domains=domains)
            reg_pages = []
            for p in raw_reg_pages:
                host = p.url.split("/")[2].removeprefix("www.").split(":")[0].lower()
                if any(host == d or host.endswith("." + d) for d in domains):
                    reg_pages.append(p)
            search_transparency.append(SearchTransparency(
                query=q_reg,
                pages=[Source(title=p.title, url=p.url, as_of=p.as_of) for p in reg_pages]
            ))
        pages = _merge_pages(pages, reg_pages[:2], limit=len(pages) + 2)

    step("write", "Reading the pages and writing your checklist…")
    stream_cb = None
    if on_item is not None:
        checked_bring: list[ChecklistItem] = []

        def stream_cb(item: ChecklistItem) -> None:
            # Same rules as the final list: no source -> no item, deadlines from code, checked "bring" step.
            if not item.sources:
                return
            shown = item.model_copy(deep=True)
            if situation.service == "anmeldung" and shown.id == "bring":
                text = f"{shown.title} {shown.detail}".lower()
                if "passport" not in text and "id card" not in text and "ausweis" not in text:
                    checked_bring[:] = checked_bring or [i for i in demo_checklist(pages) if i.id == "bring"]
                    shown = checked_bring[0].model_copy(deep=True)
            [shown] = apply_deadlines(dedupe_sources([shown]), situation, today)
            on_item(shown)

    if stream_cb is not None:
        summary, items = gemini.write_checklist(situation, pages, question=req.message, timeout=rem(),
                                                on_item=stream_cb)
    else:
        summary, items = gemini.write_checklist(situation, pages, question=req.message, timeout=rem())

    summary += forms.coverage_note(city_name(city), situation.service, form_id, CITY_DOMAINS.get(city_key(city), []))
    
    if situation.city_assumed:
        summary += "\n\nI assumed Berlin. Tell me your city for local rules."
    items = [i for i in items if i.sources]  # no source, no claim
    items = ensure_demo_items(items, situation, pages)
    items = dedupe_sources(items)

    is_fallback = (
        "Here is what to do, with the official source for each step." in summary
        or summary.startswith("Here is what official sources say about:")
        or "Rundfunkbeitrag (broadcast fee) is paid per household" in summary
    )
    if (
        is_cache_enabled()
        and situation.service != "out_of_scope"
        and gemini.mode() == "live"
        and tavily.mode().startswith("live")
        and "fell back" not in tavily.mode()
        and not is_fallback
    ):
        cache_situation = situation.model_copy(deep=True)
        if req.move_in_date:
            cache_situation.move_in_date = None
        entry = _CacheEntry(situation=cache_situation, summary=summary,
                            items=[i.model_copy(deep=True) for i in items], form_id=form_id,
                            created_at=time.monotonic(), search_transparency=search_transparency)
        if cacheable_message:
            _cache_put(_cache_key(req.message), entry, CACHE_TTL_S)
        if skey:
            _cache_put(f"sit:{skey}", entry, SITUATION_TTL_S)

    items = apply_deadlines(items, situation, today)
    step("done", f"Done: {len(items)} steps, every one linked to its source")

    ans_time = int((time.monotonic() - start_time) * 1000)
    case_id = _create_case(
        situation, items, form_id, defer, answer_time_ms=ans_time,
        form_fn=lambda: _prefill_form(req.message, form_id)
    )
    return AskResponse(case_id=case_id, situation=situation, answer=summary, checklist=items,
                       form_id=form_id, mode=integration_modes(), search_transparency=search_transparency)


def handle_followup(case: dict, message: str) -> FollowUpResponse:
    """Answer a follow-up question for an existing case, citing official pages in the answer.
    new_checklist_items stays empty for now (contract allows an empty list)."""
    situation = Situation(**case["situation"])
    city = situation.to_city or "Berlin"
    query = f"{message} {city} {situation.service}"
    domains = city_domains(city)
    raw_pages = tavily.search_official(query, domains=domains)
    pages = []
    for p in raw_pages:
        host = p.url.split("/")[2].removeprefix("www.").split(":")[0].lower()
        if any(host == d or host.endswith("." + d) for d in domains):
            pages.append(p)
    answer, sources = gemini.answer_followup(situation, message, pages)
    if sources:
        cited = "\n".join(f"- {s.title}: {s.url} (as of {s.as_of})" for s in sources)
        answer = f"{answer}\n\nSources:\n{cited}"
    return FollowUpResponse(answer=answer, new_checklist_items=[])
