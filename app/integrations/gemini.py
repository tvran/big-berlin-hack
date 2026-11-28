"""Gemini: understands the user's message (-> Situation) and writes the sourced checklist from
official pages. Owner: lane:core.
PRIVACY RULE: never pass a field marked sensitive in the form schema to any function here."""

import json
import re

import httpx
from fastapi import HTTPException

from app.config import TIMEOUT_S, key_mode, require
from app.forms import load_schema
from app.integrations import stub_data
from app.integrations.tavily import Page
from app.models import ChecklistItem, Situation, Source

IMPLEMENTED = True
MODEL = "gemini-3.8-flash"
FALLBACK_MODEL = "gemini-3.5-flash"     # retried once if the main model is slow or overloaded
ATTEMPTS = ((MODEL, 40.0), (FALLBACK_MODEL, 25.0))

_CITY = r"([A-ZÄÖÜ][a-zäöüß]+(?:[ -][A-ZÄÖÜ][a-zäöüß]+)?)"


def mode() -> str:
    return key_mode(IMPLEMENTED, "GEMINI_API_KEY")


def _call_gemini(key: str, payload: dict, budget: float = 25.0) -> dict:
    """Main model then one retry on a faster model, within the given budget. Raises HTTPException(503)."""
    import time
    start = time.monotonic()
    last: HTTPException | None = None
    
    attempts = [
        (MODEL, budget * 0.6),
        (FALLBACK_MODEL, budget)
    ]
    for model, max_t in attempts:
        rem = budget - (time.monotonic() - start)
        if rem <= 0.5:
            break
        try:
            return _call_model(key, payload, model, min(rem, max_t))
        except HTTPException as e:
            last = e
            if e.status_code < 500:
                raise
    raise last or HTTPException(status_code=503, detail="Gemini API timeout")


def _call_model(key: str, payload: dict, model: str, timeout: float) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, json=payload)
            if resp.status_code != 200:
                raise HTTPException(status_code=503, detail=f"Gemini API error: {resp.status_code} {resp.text}")
            data = resp.json()
            if "candidates" not in data or not data["candidates"]:
                raise HTTPException(status_code=503, detail="Gemini API returned no candidates")
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)
    except httpx.RequestError as e:
        raise HTTPException(status_code=503, detail=f"Gemini API request failed: {e}") from e
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=503, detail=f"Gemini API returned invalid JSON: {e}") from e
    except KeyError as e:
        raise HTTPException(status_code=503, detail=f"Gemini API returned unexpected structure: {e}") from e


def understand(message: str, timeout: float = 25.0) -> Situation:
    """Turn free text (any language) into a Situation."""
    key = require("GEMINI_API_KEY", "Gemini", IMPLEMENTED)
    if IMPLEMENTED and key:
        schema = {
            "type": "OBJECT",
            "properties": {
                "service": {"type": "STRING", "enum": ["anmeldung", "bank_account", "kindergeld", "wohngeld", "other"]},
                "topic": {"type": "STRING", "description": "The user's actual goal in a few English words"},
                "from_city": {"type": "STRING", "nullable": True},
                "to_city": {"type": "STRING", "nullable": True},
                "move_in_date": {"type": "STRING", "nullable": True, "description": "ISO date YYYY-MM-DD"},
                "people": {"type": "INTEGER"},
                "language": {"type": "STRING", "description": "ISO language code, e.g. en"}
            },
            "required": ["service", "people", "language"]
        }
        payload = {
            "contents": [{"parts": [{"text": message}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema
            },
            "systemInstruction": {
                "parts": [{"text": "Extract the situation details from the user's message. "
                                   "service is what the user wants to get done: 'anmeldung' = register an address, "
                                   "'bank_account' = open a bank account, 'kindergeld' = child benefit "
                                   "(e.g. newborns, twins, kids), "
                                   "'wohngeld' = housing benefit (e.g. rent, pension, low income), "
                                   "'other' = anything else. Never force a question into 'anmeldung'. "
                                   "Extract the city (e.g., Bonn, Hamburg, Munich) from the user's message "
                                   "for from_city or to_city. from_city may also be a country. "
                                   "Set to_city to Berlin if not specified but they are registering in Berlin. "
                                   "Extract the move_in_date if present. Determine the user's language. "
                                   "If people is not specified, default to 1."}]
            }
        }
        try:
            return Situation(**_call_gemini(key, payload, budget=timeout))
        except HTTPException as e:
            from app.log import log_structured
            log_structured("warn", 200, f"fallback to regex parser: {e.detail}", "gemini")
            pass                      # Gemini unavailable: the regex parser below keeps the demo working

    m = re.search(rf"from {_CITY} to {_CITY}", message)
    return Situation(service=classify(message), topic=message[:120],
                     from_city=m.group(1) if m else None, to_city=m.group(2) if m else "Berlin")


def classify(message: str) -> str:
    """Keyword fallback when Gemini is unavailable."""
    t = message.lower()
    if re.search(r"bank|konto|account", t):
        return "bank_account"
    # An explicit registration question wins over family/rent words ("with my child, how do I register?").
    if re.search(r"regist|anmeld|ummeld", t):
        return "anmeldung"
    # Whole words only: "rent" must not match "different", "current" or "parents".
    if re.search(r"\b(kindergeld|newborns?|twins?|bab(y|ies)|child(ren)?)\b", t):
        return "kindergeld"
    if re.search(r"\b(wohngeld|rent|renting|pension|housing|miete)\b", t):
        return "wohngeld"
    if re.search(r"address|adresse|moved|umzug", t):
        return "anmeldung"
    return "other"


def _cite(pages: list[Page], marker: str) -> Source | None:
    """Stub citation: prefer a given (live Tavily) page whose URL contains marker, e.g.
    .../120686/de_plain; else the hand-checked page with its own as_of. Never invents a URL."""
    checked = [Page(as_of=stub_data.AS_OF, **p) for p in stub_data.OFFICIAL_PAGES]
    for p in [*pages, *checked]:
        if marker in p.url:
            return Source(title=p.title, url=p.url, as_of=p.as_of)
    return None


def write_checklist(situation: Situation, pages: list[Page],
                    question: str | None = None, timeout: float = 25.0) -> tuple[str, list[ChecklistItem]]:
    """Return (summary, checklist). Each item must cite at least one of the given pages.
    Deadlines are NOT computed here: the agent fills `due` deterministically afterwards."""
    key = require("GEMINI_API_KEY", "Gemini", IMPLEMENTED)
    if IMPLEMENTED and key:
        schema = {
            "type": "OBJECT",
            "properties": {
                "summary": {
                    "type": "STRING",
                    "description": "Short plain-language summary shown above the checklist"
                },
                "items": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id": {"type": "STRING", "description": "Short unique ID like 'register' or 'landlord'"},
                            "title": {"type": "STRING"},
                            "detail": {"type": "STRING"},
                            "due_label": {
                                "type": "STRING", 
                                "description": "Human label: 'within 14 days', 'now', 'on the day', etc."
                            },
                            "source_urls": {
                                "type": "ARRAY",
                                "items": {"type": "STRING", "description": "The exact URL of the source page"}
                            }
                        },
                        "required": ["id", "title", "detail", "due_label", "source_urls"]
                    }
                }
            },
            "required": ["summary", "items"]
        }
        
        pages_context = []
        for p in pages:
            pages_context.append(f"URL: {p.url}\nTitle: {p.title}\nAs of: {p.as_of}\nContent:\n{p.content}\n---")
            
        system_instruction = (
            "You are Amtshelfer. Write a personalized checklist for the user based ONLY on the provided pages. "
            "Each checklist item must cite at least one of the provided page URLs in source_urls. "
            "If an item cannot be sourced from the provided pages, omit it. "
            "Do NOT compute the exact 'due' date; only provide a qualitative "
            "'due_label' like 'within 14 days' or 'now'. "
            "Answer EXACTLY the user's question, never a different one. "
            "List the steps in the exact order the user must do them: every prerequisite comes before the step that "
            "needs it (e.g. get the landlord confirmation BEFORE registering, prepare documents BEFORE applying). "
            "Be specific to the user's city when the pages allow it. Prefer official pages as sources. "
            "Do not claim something is required unless a page says so; say 'usually' when pages are vague. "
            "If the goal needs a registered address first (e.g. opening a bank account usually needs the "
            "Meldebescheinigung), include that as an early step with the exact id 'register', "
            "citing a registration page. "
            "CRITICAL: any step for registering the address MUST use the exact id 'register'. "
            "Other items should have short intuitive ids like 'landlord' or 'bring'. "
            "For Kindergeld, warn that the benefit is paid back only 6 months before the application. "
            "For Wohngeld, say she may be eligible, never name an amount."
        )
        
        user_prompt = (
            f"User question: {question or situation.topic or ''}\n"
            f"User situation:\n"
            f"Service: {situation.service}\n"
            f"From: {situation.from_city}\n"
            f"To: {situation.to_city}\n"
            f"People: {situation.people}\n"
            f"Language: {situation.language}\n\n"
            f"Pages:\n"
            f"{''.join(pages_context)}\n"
        )
        
        payload = {
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema
            },
            "systemInstruction": {
                "parts": [{"text": system_instruction}]
            }
        }
        
        try:
            data = _call_gemini(key, payload, budget=timeout)
        except HTTPException as e:
            from app.log import log_structured
            log_structured("warn", 200, f"fallback to deterministic checklist: {e.detail}", "gemini")
            data = None       # Gemini unavailable: use the deterministic sourced checklist below
        if data is not None:
        
            by_url = {p.url: Source(title=p.title, url=p.url, as_of=p.as_of) for p in pages}
        
            checklist = []
            for item_data in data.get("items", []):
                sources = []
                for url in item_data.get("source_urls", []):
                    if url in by_url:
                        sources.append(by_url[url])
            
                if not sources:
                    continue
                
                checklist.append(
                    ChecklistItem(
                        id=item_data["id"],
                        title=item_data["title"],
                        detail=item_data["detail"],
                        due_label=item_data["due_label"],
                        sources=sources
                    )
                )
            
            return data.get("summary", ""), checklist

    if situation.service != "anmeldung":
        return _generic_checklist(situation, pages)
    reg = _cite(pages, "/dienstleistung/120686")
    law = _cite(pages, "/bmg/__17")
    appt = _cite(pages, "/terminvereinbarung")
    items = [
        ChecklistItem(id="register", title="Register your new address (Anmeldung)",
                      detail="Required within 14 days of moving in.", due_label="within 14 days",
                      sources=[s for s in (reg, law) if s]),
        ChecklistItem(id="landlord", title="Ask your landlord for the move-in confirmation",
                      detail="The Wohnungsgeberbestätigung is required for the registration.",
                      due_label="now", sources=[s for s in (reg,) if s]),
        ChecklistItem(id="appointment", title="Book a Bürgeramt appointment (or call 115)",
                      detail="Appointments go fast; book as early as possible.", due_label="now",
                      sources=[s for s in (appt,) if s]),
        ChecklistItem(id="bring", title="Bring passport/ID, the form and the landlord confirmation",
                      detail="Every person moving in must be registered.", due_label="on the day",
                      sources=[s for s in (reg,) if s]),
    ]
    origin = f" from {situation.from_city}" if situation.from_city else ""
    summary = (f"You moved{origin} to {situation.to_city or 'Berlin'}. You must register your new address "
               "within 14 days. Here is what to do, with the official source for each step.")
    return summary, items

def _generic_checklist(situation: Situation, pages: list[Page]) -> tuple[str, list[ChecklistItem]]:
    """Deterministic sourced answer for services without a hand-written checklist."""
    reg = _cite(pages, "/dienstleistung/120686")
    items = []
    if reg:
        items.append(ChecklistItem(id="register", title="Register your address first (Anmeldung)",
                                   detail="Banks and many offices ask for your registration certificate "
                                          "(Meldebescheinigung).",
                                   due_label="within 14 days", sources=[reg]))
    for i, p in enumerate([p for p in pages if "/dienstleistung/120686" not in p.url][:4], 1):
        items.append(ChecklistItem(id=f"step{i}", title=p.title[:90], detail=re.sub(r"\s+", " ", p.content)[:220],
                                   due_label="next", sources=[Source(title=p.title, url=p.url, as_of=p.as_of)]))
    goal = situation.topic or situation.service.replace("_", " ")
    return (f"Here is what official sources say about: {goal}. Each step links to its source."), items


def answer_followup(
    situation: Situation, message: str, pages: list[Page], timeout: float = 25.0
) -> tuple[str, list[Source]]:
    """Answer a follow-up question based on the official pages."""
    key = require("GEMINI_API_KEY", "Gemini", IMPLEMENTED)
    if IMPLEMENTED and key:
        schema = {
            "type": "OBJECT",
            "properties": {
                "answer": {"type": "STRING"},
                "source_urls": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"}
                }
            },
            "required": ["answer", "source_urls"]
        }
        
        pages_context = []
        for p in pages:
            pages_context.append(f"URL: {p.url}\nTitle: {p.title}\nAs of: {p.as_of}\nContent:\n{p.content}\n---")
            
        system_instruction = (
            "You are Amtshelfer, a helpful assistant. Answer the user's follow-up question based "
            "ONLY on the provided pages. "
            "If the user asks about a service and key details are missing from their situation "
            "(e.g., number of children or twins for Kindergeld, rent amount for Wohngeld), "
            "ask them conversationally for this missing information so you can give a precise answer. "
            "Respond naturally and stay in persona. "
            "If the answer is not in the provided pages and you don't need more info, say so. "
            "If providing an answer, include the exact URLs of the source pages used for the answer "
            "in source_urls."
        )
        
        user_prompt = (
            f"User situation:\n"
            f"Service: {situation.service}\n"
            f"From: {situation.from_city}\n"
            f"To: {situation.to_city}\n"
            f"People: {situation.people}\n"
            f"Language: {situation.language}\n\n"
            f"Question: {message}\n\n"
            f"Pages:\n"
            f"{''.join(pages_context)}\n"
        )
        
        payload = {
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": schema
            },
            "systemInstruction": {
                "parts": [{"text": system_instruction}]
            }
        }
        
        data = _call_gemini(key, payload, budget=timeout)
        
        by_url = {p.url: Source(title=p.title, url=p.url, as_of=p.as_of) for p in pages}
        sources = []
        for url in data.get("source_urls", []):
            if url in by_url:
                sources.append(by_url[url])
                
        return data.get("answer", ""), sources

    # Stub mode
    ans = "This is a stub answer to your follow-up question."
    src = _cite(pages, "/dienstleistung/120686")
    return ans, [src] if src else []


def map_fields(message: str, form_id: str) -> dict[str, str]:
    """Map free-text to form fields. Sensitive keys are filtered before calling the LLM."""
    key = require("GEMINI_API_KEY", "Gemini", IMPLEMENTED)
    schema = load_schema(form_id)
    
    # Filter out sensitive and signature fields
    safe_fields = [
        {"key": f.key, "label": f.label, "type": f.type, "options": f.options} 
        for f in schema.fields if not f.sensitive and not f.signature
    ]

    if not IMPLEMENTED or not key:
        return {}

    prompt = (
        f"Map the following message to the provided form fields.\n\nMessage: {message}\n\n"
        f"Form fields: {json.dumps(safe_fields)}\n\n"
        "Return a JSON object with the mapped keys and their values. Dates must be in YYYY-MM-DD. "
        "Omit any keys that cannot be confidently mapped from the message."
    )
    
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
        }
    }
    # Key goes in a header, never the URL: httpx error messages include the URL.
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"

    try:
        resp = httpx.post(url, json=payload, headers={"x-goog-api-key": key}, timeout=TIMEOUT_S)
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        result = json.loads(text)
        
        safe_keys = {f["key"] for f in safe_fields}
        return {k: str(v) for k, v in result.items() if k in safe_keys and isinstance(v, (str, int, float, bool))}
    except Exception as e:
        # Never copy raw exception text (may contain request details); report type + status only.
        status = getattr(getattr(e, "response", None), "status_code", "")
        raise RuntimeError(f"Gemini map_fields failed: {type(e).__name__} {status}".strip()) from None

