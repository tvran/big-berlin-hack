# Architecture: BureauCat

The stack is **FastAPI (Python 3.12)** with a **static HTML/JS frontend** that FastAPI serves itself.
It is one Docker container on port 8000, with no build step for the frontend.
Every partner integration sits behind a module with a stub. A missing key switches only that
integration to a labelled stub (`mode: "stub (...)"`). With `AMTSHELFER_ALLOW_STUBS=0`, a missing key
returns 503 instead, and the error names the variable.

```
browser (web/) ──/api──▶ app/api.py ──▶ app/agent.py ──▶ integrations/gemini.py  (understand, checklist)
                                   │                └──▶ integrations/tavily.py  (official sources)
                                   ├──▶ app/forms/   (schema, preview, PDF)
                                   ├──▶ integrations/vonage.py   (Verify OTP, SMS)
                                   └──▶ integrations/clickhouse.py (cases, reminders)
```

## Modules and owners
| Module | Path | Lane (docs/ROLES.md) | Notes |
|---|---|---|---|
| API routes + models (contract) | `app/api.py`, `app/models.py` | lane:core | Contract changes go through a separate PR, reviewed by core and experience |
| Agent pipeline | `app/agent.py` | lane:core | Message → situation → sources → checklist. Deadlines are computed in code, never by the LLM. Loads `docs/amtshelfer.md` to define rules/sources. |
| Gemini | `app/integrations/gemini.py` | lane:core | Uses `gemini-3.5-flash` (with fallback to `gemini-3.8-flash`; see `docs/SOURCES.md`). Never receives a field with `sensitive: true` |
| Tavily | `app/integrations/tavily.py`, `app/integrations/stub_data.py` | lane:core | `include_domains` = official sites only |
| Vonage | `app/integrations/vonage.py` | lane:core | Verify v2 plus Messages SMS. Never log phone numbers |
| ClickHouse | `app/integrations/clickhouse.py` | lane:core | Tables `cases` and `reminders`; in-memory stub |
| Reminder worker | `app/reminders.py` (new) | lane:core | Background loop: due reminders → Vonage SMS |
| Form library | `app/forms/` (`library/`, `schemas/`, `filler.py`, `preview.py`) | lane:core | real official city PDFs, filled from one canonical schema per service (see "Form library") |
| Auth tokens | `app/auth.py`, `app/config.py` | lane:core | HMAC case token issued after Verify |
| Frontend | `web/` (`index.html` + `path.js`/`path.css` = main page; `app.js` shared helpers + case page; `style.css` case page) | lane:experience | Calls only the contracts below |
| Case page (SMS link) | `web/case.html` (new) | lane:experience | Opened from the SMS link `/case.html?id=<case_id>` |
| Voice (stretch) | `web/voice.js`, `app/integrations/gradium.py` | lane:experience | Experience owns the UI. The backend file needs a ping to core |
| Demo data + simulator | `fixtures/` | lane:proof | Invented people only |
| Tests / e2e | `tests/` | lane:proof | Each lane adds unit tests for its own logic. Proof owns `tests/test_demo_flow.py` and e2e |
| README, pitch, video, Aikido report | `README.md`, `docs/pitch/` | lane:proof | |
| Infra + deploy + CI | `Dockerfile`, `docker-compose.yml`, `scripts/`, `.github/`, `ops/` | lane:head | |
| Product docs | `docs/BRIEF.md`, `docs/ARCHITECTURE.md` | lane:head | |

## Contracts
The source of truth is `app/models.py`, which pydantic validates. All bodies are JSON, and every date
is ISO `YYYY-MM-DD`. Do not use `/health` or `/brain*` at the app level: Caddy on the VM owns them.

### `GET /api/health`
```json
{ "status": "ok",
  "integrations": { "gemini": "live", "tavily": "stub (TAVILY_API_KEY missing)",
                    "clickhouse": "stub (not implemented yet)", "vonage": "stub (...)" },
  "config": { "app_secret": "set", "public_base_url": "missing", "allow_stubs": true },
  "gemini_model": "gemini-3.5-flash" }
```

### `GET /api/metrics/funnel`
```json
{ "total_cases": 120,
  "forms_started": 85,
  "verified_users": 60 }
```

### `POST /api/ask`: demo steps 1–2
Request: `{ "message": "I moved from Bonn to Berlin. How do I register?", "move_in_date": "2026-11-20" | null }`
Response:
```json
{ "case_id": "1edff03fa43c",
  "situation": { "service": "anmeldung", "from_city": "Bonn", "to_city": "Berlin",
                 "move_in_date": "2026-11-20", "people": 1, "language": "en" },
  "answer": "You moved from Bonn to Berlin. You must register ... within 14 days ...",
  "checklist": [
    { "id": "register", "title": "Register your new address (Anmeldung)", "detail": "...",
      "due": "2026-12-04", "due_label": "by 4 Dec",
      "sources": [ { "title": "Anmeldung einer Wohnung – Service Berlin",
                     "url": "https://service.berlin.de/dienstleistung/120686/", "as_of": "2026-11-28" } ] }
  ],
  "form_id": "berlin-anmeldung",
  "mode": { "gemini": "live", "tavily": "live", "clickhouse": "live" } }
```
Rules:
- The web app opts into intake with `clarify: true`. If address registration needs a destination,
  the response has `clarification: "destination_city"`, an empty checklist and no case ID. No
  research runs for that turn. Resend the original message with `destination_city` to continue.
- An item without a source is dropped.
- `due` for `register` is move-in + 14 days. Without a move-in date, it counts from today.
- Response codes: 503 if a key is missing and stubs are off; 422 if the body is invalid;
  413 if the body is over 16 KB; 429 (with `Retry-After` and a plain-language `detail`) over the per-IP rate
  limit (default 30/min, 300/day per IP, 600/min for everyone together; see `app/guard.py`).
- The case is written to ClickHouse right after the response is sent (background task); the `case_id` in the
  response is final. Case endpoints wait up to ~5 s for a case that is still being written (form prefill via `gemini.map_fields` also runs in that background step).

### `POST /api/ask/stream`: same request, server-sent events
Same request body, limits and final answer as `/api/ask`, streamed as `text/event-stream`; each event is one
`data: <json>` line followed by a blank line:
- `{"type": "step", "kind": "understand|understood|search|found|write|done|queue", "text": "..."}`: live progress.
  `queue` = high demand: the answer is waiting for a free slot or for an identical question asked a moment
  earlier ("High demand right now: your answer starts in about N s…"). Show it like any other step.
- `{"type": "item", "data": <ChecklistItem>}`: one checklist item, sent the moment Gemini has written it
  (already sourced, `due` filled in code). Show it immediately. Items may arrive 0..n times.
- `{"type": "result", "data": <AskResponse>}`: the complete answer, exactly what `/api/ask` returns. It is
  authoritative: the UI replaces the streamed items with `data.checklist` (hand-checked demo items may be
  added or swapped there).
- `{"type": "error", "status": 503, "detail": "..."}`: the request failed.

Questions longer than 1000 characters (`ASK_MAX_CHARS`) get `413 {"detail": "..."}` on both endpoints.
Messages that try to override the assistant's instructions ("ignore all previous instructions", "reveal your
system prompt") get an `out_of_scope`-style answer without any Gemini/Tavily call (`app/safety.py`).

### `GET /api/ready`
Load-balancer readiness for Caddy's active health check: `200 {"ready": true, "open_streams": 0}`, or
`409 {"ready": false, "open_streams": N}` while the container drains during a blue/green deploy.
`open_streams` = `/api/ask/stream` responses still open in this container; `scripts/deploy.sh` waits for 0 (max
60 s) before stopping a draining container. Not for humans or monitoring (use `/api/health`).

### `GET /api/metrics` (Prometheus text) and `GET /api/metrics/summary` (JSON)
Counters and histograms aggregated over all workers and both containers through Redis (`# scope: cluster`;
`scope: process` = Redis down, this worker only). Series: `bbh_http_requests_total{route,method,status}`,
`bbh_http_request_duration_seconds{route,method}` (time to response start), `bbh_ask_seconds{phase=first_content|answer}`,
`bbh_integration_duration_seconds{provider,op}`, `bbh_integration_calls_total`, `bbh_integration_errors_total`,
`bbh_cache_total{cache=answer|situation|tavily|map_fields,result=hit|miss}`, `bbh_coalesced_total{kind}`,
`bbh_rate_limited_total{scope=ip|global}`, `bbh_provider_queued_total`, `bbh_provider_degraded_total{reason}`,
`bbh_gemini_tokens_total{model,kind}`, `bbh_blocked_messages_total`, `bbh_open_streams`.
The summary is the small JSON for the brain dashboard:
`{"scope", "store": "redis|sqlite", "requests", "error_rate_5xx", "ask": {"streams", "first_content_p50_s",
"first_content_p95_s", "answer_p50_s", "answer_p95_s", "open_streams_here"}, "cache_hit_rate": {...},
"coalesced", "rate_limited": {"ip", "global"}, "providers": {"gemini|tavily|clickhouse": {"calls", "errors",
"p95_s", "queued", "degraded"}}, "gemini_tokens", "quota_today": {"gemini|tavily": {"used", "cap"}},
"circuits": {"gemini": false, "tavily": false}, "blocked_messages"}`. Totals count since Redis started;
quantiles are estimated from the histogram buckets. No personal data in either.

### `GET /api/forms/{form_id}`: demo step 3
```json
{ "form_id": "berlin-anmeldung", "title": "...", "title_de": "Anmeldung bei der Meldebehörde",
  "source_url": "https://service.berlin.de/dienstleistung/120686/", "as_of": "2026-11-28", "note": "...",
  "fields": [ { "key": "family_name", "label": "Family name", "label_de": "Familienname",
                "section": "person_1", "type": "text|date|select|postcode", "required": true,
                "sensitive": false, "signature": false, "options": null } ] }
```

### `POST /api/cases/{case_id}/form`: demo step 4
- Header `Authorization: Bearer <token>` is required once a phone is bound to the case. Returns 401 without a valid token.
- Request: `{ "fields": { "family_name": "Koval", ... } }`. Only non-sensitive keys are allowed; unknown keys are ignored. This is a **partial update**: sent keys are merged into the stored form, and an empty value clears a field.
- A **sensitive key returns 422** and is never stored.

Response (`FormPreview`):
```json
{ "case_id": "...", "form_id": "berlin-anmeldung",
  "fields": [ { "key": "id_number", "label": "...", "label_de": "Seriennummer",
                "value": "enter via secure link", "status": "filled|missing|secure_link|signature" } ],
  "missing": ["birth_date"],
  "pdf_url": "/api/cases/<id>/pdf",
  "appointment_url": "https://service.berlin.de/terminvereinbarung/",
  "next_steps": [ { "title": "...", "detail": "...", "url": "..." | null, "source": { ...Source } | null } ],
  "documents": [ { "form_id": "berlin-wohnungsgeber", "title": "Landlord confirmation (Berlin)",
                   "title_de": "Wohnungsgeberbestätigung", "audience": "you|landlord",
                   "pdf_url": "/api/cases/<id>/pdf?doc=berlin-wohnungsgeber", "source_url": "https://www.berlin.de/...",
                   "source_domain": "berlin.de", "stand": "2016-11-02" | null,
                   "label": "Official form from berlin.de, version 2016-11-02",
                   "thumbnail_url": "/api/forms/berlin-wohnungsgeber/thumbnail.png" } ] }
```
`documents` (additive, default `[]`): the official PDFs of the case, main form first; empty for the federal demo
forms (`kg1`, `wohngeld`). `appointment_url` is the Berlin booking page for Berlin, else the city's official portal.

### `GET /api/cases/{case_id}/pdf[?doc=<form_id>]`
- Header `Authorization: Bearer <token>` is required once a phone is bound to the case. Returns 401 without a valid token.
- Library forms: the **real official PDF**, filled (still an editable AcroForm; flat forms get a text overlay).
  Sensitive fields (`id_number`, `religion`) and the signature are always blank. `doc` selects another document from
  `documents` (404 if it is not one of the case's documents). 503 if the shipped original fails its sha256 check.
- `kg1` / `wohngeld`: a generated copy stamped "DEMO COPY – NOT FOR SUBMISSION".

### `GET /api/forms/{form_id}/thumbnail.png`
Public PNG of page 1 of the blank official form (cached 1 day). 404 for non-library forms.

### `POST /api/verify/start` and `POST /api/verify/check`: demo step 6 (Vonage 2FA)
- Start, request: `{ "case_id": "...", "phone": "+49..." }`. Response: `{ "request_id": "...", "mode": "live|stub (...)" }`
- Check, request: `{ "request_id": "...", "code": "123456" }`. Response: `{ "verified": true, "token": "<case_id>.<hmac>" }`
- In stub mode only, code `123456` is accepted.
- A case is bound to the first phone number that starts Verify. A different number returns 409.

### `POST /api/cases/{case_id}/secure-fields` (header `Authorization: Bearer <token>`)
- Request: `{ "fields": { "id_number": "..." } }`. Only keys with `sensitive: true` are allowed.
- Response: `{ "ok": true, "secure_fields_set": ["id_number"] }`. Values are never echoed back.
- Codes: 401 without a valid token; 422 for a non-sensitive key.

### `GET /api/cases/{case_id}` (header `Authorization: Bearer <token>`): case page
```json
{ "case_id": "...", "situation": { ... }, "checklist": [ ... ], "preview": { ...FormPreview } | null,
  "secure_fields_set": ["id_number"],
  "reminders": [ { "send_at": "2026-12-01T09:00:00+01:00", "text": "...", "status": "scheduled|sent|failed" } ],
  "history": [ { "role": "user|assistant", "text": "...", "timestamp": "2026-11-28T15:00:00+00:00" } ],
  "updated_at": "..." }
```
- `history` (additive, oldest first, `[]` if none): every `POST /api/cases/{case_id}/followup` appends the user question and the assistant answer. Stored in the case's ClickHouse `data` JSON.

### `POST /api/cases/{case_id}/followup`
- Request: `{ "message": "Can I bring my dog to the appointment?" }`
- Side effect: the question and answer are appended to the case `history` (see `GET /api/cases/{case_id}`). If storing fails, the answer is still returned.
- Response:
```json
{ "answer": "Yes, but you must register the dog separately.",
  "new_checklist_items": [ { "id": "dog", "title": "Register your dog", ... } ] }
```

### Internal Python interfaces (core-internal; tests rely on them)
- `tavily.search_official(query, max_results=5) -> list[Page{title,url,content,as_of}]`
- `gemini.understand(message) -> Situation`
- `gemini.write_checklist(situation, pages, question=None, timeout=25, on_item=None) -> (summary, list[ChecklistItem])`
  (with `on_item`, the checklist is streamed as NDJSON via `streamGenerateContent` and `on_item(item)` is called
  per sourced item; at most `gemini.MAX_PAGES` = 4 pages, each trimmed to its most relevant ~1500 characters)
- `vonage.start_verify(phone) -> request_id`
- `vonage.check_verify(request_id, code) -> bool`
- `vonage.send_sms(phone, text) -> bool`
- `clickhouse.create_case(dict, case_id=None) -> case_id` (`case_id` pre-generated for the background write)
- `clickhouse.get_case(id)`
- `clickhouse.update_case(id, **changes)` (special key `append_history=[...]` extends `history` instead of replacing it)
- `clickhouse.find_by_verify_request(request_id)`

Each integration module exposes `IMPLEMENTED` and `mode()`. Set `IMPLEMENTED = True` once live code exists.

## Form library (official PDFs)
`app/forms/library/<city_key>/<slug>/` holds one official form each (11 forms, 7 cities):
- `form.pdf`: the original government download, **byte-identical** (sha256 in `meta.json`, checked before every fill).
- `meta.json`: `form_id` (`<city_key>-<service>`, e.g. `dortmund-anmeldung`; Berlin keeps `berlin-anmeldung`),
  `city`, `city_key`, `service` (`anmeldung|wohnungsgeber|beiblatt|abmeldung`), `title_de`, `title_en`, `source_url`,
  `source_verified`, `stand` (version printed on the form, or null + `stand_note`), `sha256`, `pages`,
  `kind` (`acroform|flat`), `encrypted` (Frankfurt, Hamburg: AES, empty user password), optional `thumbnail_page`.
- `mapping.json` (acroform): reviewed rules `{pdf, value: "{template|transform}", when: {key: [values]}, export,
  font_size, multiline}`. `overlay.json` (flat: Bonn, Köln): `{page, x, y, size, max_width, value | mark, when}` in
  PDF points (origin bottom-left, y = baseline). `thumb.png`: page preview. `fields.json`: scan output (build only).

Canonical schemas: `app/forms/schemas/fields.json` (one definition per key, `sensitive` flags, person keys:
`persons[0]` = unprefixed keys, `persons[1]` = `p2_*`) and one file per service listing its keys and required flags.
`GET /api/forms/<library form_id>` returns the service schema, so the UI asks each canonical field once and any
city's form is filled from the same answers. `app/forms/filler.py` drops sensitive keys before any rule runs,
decrypts, fills (DD.MM.YYYY dates, checkbox export values read from the PDF, radio exports, comb digits), sets
`NeedAppearances` and never flattens. Selection: `forms.determine_form_id(city, service, text)` (city names
normalised: München/Munich → `muenchen`, Köln/Cologne → `koeln`): the city's Anmeldung; else its
Wohnungsgeberbestätigung (Bonn, Köln) or Beiblatt (Hamburg) plus a note to get the registration form at the
Bürgeramt; else `not-supported` with that note and the city's official domain. `forms.documents_for` adds the
landlord confirmation ("for your landlord") and, when a previous flat is kept, the Beiblatt.
Build tools (`scripts/forms/`, not shipped): `scan.py`, `render_review.py`, `propose_mapping.py` (Gemini, once,
offline), `thumbnail.py`. See README "Add a city form".

## Privacy rules (enforced in code and tests)
1. Form fields with `sensitive: true` (`id_number`, `religion`, and later tax ID and IBAN) are
   rejected by `/form` and are never written into any official PDF (the user writes them by hand). They are accepted only by `/secure-fields` with a Verify token, and they are
   never passed to `gemini.*`.
2. Phone numbers and sensitive values are never logged.
3. Validation errors (422) never echo submitted values. `MissingKey` becomes 503 everywhere.
4. `/form` and `/pdf` endpoints require a Verify token once a phone is bound to the case. Before a phone is bound, they only require the unguessable `case_id`.
5. Every external call has a timeout (`HTTP_TIMEOUT_S`, default 15 s) and a clear error. The live
   demo must not hang.

## Deployment
- **Public URL:** https://35-234-86-120.sslip.io. Caddy on the VM sends `/brain*` to the dashboard,
  `/team*` to the team app, answers `/health` itself, and proxies everything else to the app on
  `localhost:8000` (blue) / `localhost:8001` (green) with `lb_policy first` and an active health check on
  `/api/ready`. Caddy also sets HSTS, `nosniff`, Referrer-Policy and a CSP (`script-src 'self'`: no inline
  scripts in `web/`), compresses responses (zstd/gzip; not `/api/ask/stream`), and caches assets requested as
  `name?v=<hash>` for a year (the HTML is served with these hashed URLs by `app/main.py`).
- **How to deploy (zero downtime):** the brain runs `scripts/deploy.sh` on every new `main`. Blue/green: build the
  image, start `app-green` on :8001, wait for `/api/ready`, smoke test (`POST /api/ask` with the demo question must
  return ≥ 3 sourced steps). On failure green is removed, the old image tag restored, blue keeps serving and the
  script exits 1 (the brain tickets it). On success blue drains (`/api/ready` → 409, Caddy moves traffic to green),
  waits until its open answer streams are done (`open_streams` in `/api/ready`, max 60 s), stops gracefully, is
  recreated with the new image, and green is drained the same way and removed. At rest the live container is
  always `app` on :8000.
- **Redis** (compose service `redis`, not published, no persistence, 256 MB LRU): shared answer cache, Tavily page
  cache (24 h), map_fields cache, rate limits (per IP + global), request coalescing locks, the reminder lock and
  metrics, for all workers and both containers, so caches survive deploys. If it is down the app logs a warning
  and uses a per-container SQLite store on `/tmp` (`app/store.py`); nothing fails.
- **Scale (see `/srv/bbh/SCALE_REPORT.md` on the VM, `loadtest/`):** answers run on a bounded pool per worker
  (`ASK_THREADS`); Gemini/Tavily calls go through `app/providers.py` (semaphore per provider and worker, circuit breaker:
  5 failures in 30 s → 60 s on the fallback path, daily caps → cached / hand-checked pages); identical
  questions asked at the same time share one Gemini/Tavily run (`app/singleflight.py`). Background jobs (SMS
  reminders) run once across all workers and containers via a Redis lock with TTL.
- **Container:** `Dockerfile`, python:3.12-slim, non-root, `uvicorn app.main:app --port 8000` with 5 workers
  (`WEB_CONCURRENCY`), `mem_limit: 1g`, graceful shutdown.
- **Env:** compose reads `env_file: /etc/bbh/app.env` (optional) on the VM.
- **Who can deploy:** only the brain (lane:head). Nobody deploys by hand. Key changes go via `needs-human` `nh:keys`.
- **Local:** `python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt && .venv/bin/uvicorn app.main:app --reload --port 8000`
- **Checks:** `./scripts/check.sh` runs ruff and pytest.

## Environment variables
See `.env.example`. Real values live only in `/etc/bbh/app.env` on the VM and in each tool's secret store.

| Var | Used by | Required for |
|---|---|---|
| `GEMINI_API_KEY` | gemini.py | live understanding/checklist (already on the VM) |
| `TAVILY_API_KEY` | tavily.py | live official-source search |
| `VONAGE_API_KEY`, `VONAGE_API_SECRET` | vonage.py | Verify + SMS |
| `VONAGE_APPLICATION_ID`, `VONAGE_PRIVATE_KEY_PATH` | vonage.py | only if we use JWT auth (Messages/Voice) |
| `VONAGE_SMS_FROM` | vonage.py | sender name for SMS (default `BureauCat`) |
| `CLICKHOUSE_HOST`, `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD` | clickhouse.py | persistent cases + reminders |
| `APP_SECRET` | auth.py | signing case tokens. If unset, a random value is used and tokens die on restart |
| `PUBLIC_BASE_URL` | SMS links | `https://35-234-86-120.sslip.io` |
| `AMTSHELFER_ALLOW_STUBS` | config.py | `1` (default) = stubs on a missing key; `0` = fail loudly |
| `HTTP_TIMEOUT_S` | all integrations | default 15 |
| `GRADIUM_API_KEY` | stretch voice | |
| `GEMINI_UNDERSTAND_MODEL` | gemini.py | model for `understand` (default `gemini-3.5-flash-lite`) |
| `RATE_LIMIT_PER_MIN`, `RATE_LIMIT_PER_DAY`, `RATE_LIMIT_ENABLED` | guard.py | per-IP limit on `/api/ask*` (30, 300, `1`) |
| `AGENT_CACHE_TTL_S`, `AGENT_SITUATION_CACHE_TTL_S` | agent.py | exact-message cache (24 h), situation cache (6 h) |
| `WEB_CONCURRENCY` | Dockerfile | uvicorn worker processes (5) |
| `REMINDERS_ENABLED` | main.py | `0` on the temporary green container: SMS reminders go out once |
| `REDIS_URL` | store.py | shared store (`redis://redis:6379/0` in compose); unset = per-container SQLite |
| `GLOBAL_RATE_LIMIT_PER_MIN` | guard.py | all clients together on `/api/ask*` (600) |
| `LOADTEST_TOKEN` | guard.py | optional: load tests through Caddy are limited per `X-Loadtest-Client` |
| `ASK_MAX_CHARS` | safety.py | max question length (1000) |
| `ASK_THREADS`, `SYNC_THREADS` | api.py, main.py | answer pool (32) and sync-endpoint pool (100) per worker |
| `GEMINI_MAX_CONCURRENT`, `TAVILY_MAX_CONCURRENT` | providers.py | concurrent calls per worker (8, 3) |
| `GEMINI_DAILY_CAP`, `TAVILY_DAILY_CAP` | providers.py | live calls per day before falling back (5000, 300) |
| `BREAKER_FAILURES`, `BREAKER_WINDOW_S`, `BREAKER_OPEN_S` | providers.py | circuit breaker (5, 30, 60) |
| `TAVILY_CACHE_TTL_S`, `AGENT_COALESCE_WAIT_S` | tavily.py, agent.py | page cache (24 h), max wait for an identical in-flight question (40 s) |
| `CLICKHOUSE_TIMEOUT_S` | clickhouse.py | read timeout (8 s, connect 3 s) |
