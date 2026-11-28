# Decisions

Append-only. One entry per decision that someone else (human or agent) needs to know.

<!--
## 12:10 — Use FastAPI for the backend (#7)
Why: team knows it, async websockets for Vonage audio.
Rejected: Node/Express (fewer people know it).
-->

## 14:30 — Stack: FastAPI + static HTML/JS, one container on :8000 (#3)
Why: one language for backend and AI calls, no frontend build step, fast to deploy on the VM.
Rejected: Vite/React (extra build and toolchain for little demo value).

## 14:30 — Stubs per integration, `AMTSHELFER_ALLOW_STUBS` flag (#3)
Each partner module returns labelled stub data when its key is missing (`mode` shows "stub (...)").
On stage, set it to 0 so a missing key fails loudly instead of faking data.

## 14:30 — Privacy: sensitive form fields bypass the LLM (#3)
Fields with `sensitive: true` in the form schema are rejected by `/form` and only accepted on
`/secure-fields` after a Vonage Verify code. Deadlines are computed in code, not by Gemini.

## 14:09 — Vonage Verify and SMS via Basic Auth and HTTPX (#24)
Why: Both Verify v2 and Messages API SMS endpoints support Basic Auth using the API Key and Secret, which simplifies configuration without needing JWT. Used `httpx` instead of adding `requests` since we have `httpx` installed in `requirements.txt` already.

## 2026-11-28 — Vonage errors become clear JSON errors, not 500s (#24)
Why: demo step 6 must never show a bare 500. Vonage failures raise `VonageError` (with the HTTP status to return), and `app/main.py` turns it into a JSON `{"detail"}` response next to `MissingKey`: timeout → 504, network → 503, 409 open request → cancel + retry once, then 409 "code already sent", 429 → 429, other 4xx/5xx → 502 with Vonage's title/detail. Messages never contain the phone number. `send_sms` returns False instead of raising, so the reminder worker can't crash.

## 14:19 — PDF Preview Colors (#26)
Why: to show form status at a glance without reading.
- Dark Green: filled
- Red: missing
- Blue: secure_link
- Orange: signature

## 15:00 — Tavily failure policy: fall back to hand-checked pages (#20)
If the live Tavily call errors, times out, or returns no official result, `search_official`
returns the hand-checked pages from `stub_data` (with their own `as_of` date) so `/api/ask`
still shows a sourced checklist, and `mode.tavily` reads "live (last call fell back ...)".
With `AMTSHELFER_ALLOW_STUBS=0` it raises `IntegrationError` instead, which `main.py` maps to
HTTP 502. Only live results are cached, per (query, max_results, day).

## 14:45 — ClickHouse: one JSON row per case version, failures are 502 (#22)
`cases` is a ReplacingMergeTree keyed by `case_id`, versioned by `updated_at` (DateTime64(3), so
two updates in the same second still order correctly), read with `FINAL` and
`select_sequential_consistency=1` (read-your-writes on ClickHouse Cloud). The whole case is a
JSON string in `data`. Reminders are also written to `reminders` for the worker. If ClickHouse
fails we raise `IntegrationError` (HTTP 502) instead of falling back to memory: mixing stores
would make a case vanish mid-flow. Errors never include row data.

## 2026-11-28 — Voice endpoints answer 503 while Gradium is a stub (#21)
Why: no silent mocks. `POST /api/voice/stt` (raw audio body → `{text}`) and `POST /api/voice/tts` (`{text}` → audio/wav) return 503 while Gradium is a stub, instead of a canned transcript. The read-aloud button then falls back to the browser's `speechSynthesis` (not Gradium, not counted as partner tech). `/api/health` is unchanged (no `gradium` key) to avoid a silent contract change; adding it and listing the voice endpoints in ARCHITECTURE.md is a separate contract PR.

## 2026-11-28 #35 Container runs with a read-only root filesystem
The app container is read-only except a 64 MB tmpfs at `/tmp` (`HOME` and `TMPDIR` point there).
Any new code that writes files (caches, generated PDFs, uploads) must write to `/tmp` or stay in
memory, otherwise it fails in production with "Read-only file system". `.dockerignore` keeps
tests, docs, ops, fixtures, scripts and all `*.md` out of the image.

## #27 — Source-check test checks reachability per URL
Why: some official hosts (`www.gesetze-im-internet.de`) time out from the VM/CI. Per #49 ("decide in code"),
the HTTP-200 check tries each URL separately: any `httpx.HTTPError` marks only that URL unreachable
(with a warning naming it), every reached URL must answer 200, and the test skips only if no URL at all
is reachable. Domain and `as_of` checks are a separate offline test that always runs. `service.berlin.de`
is reachable, so the 200 check really runs in practice. Swapping the BMG §17 source for a
service.berlin.de page is a lane:core content choice, not done here.

## 2026-11-28 #80 Follow-up answers keep the #79 contract
Follow-up answers keep the #79 contract (`answer` + `new_checklist_items`). Official-source citations are appended to `answer` as a "Sources:" list instead of a new `sources` field (adding a field would be a contract change = its own PR). `new_checklist_items` is empty for now.

## 2026-11-28 #40 Aikido infra findings: #90 accepted for now, workflow pins listed
Aikido's first scan raised one infra finding: #90 "3rd party GitHub Actions should be pinned"
(`claude.yml`, `ci.yml`, `needs-human-notify.yml`). Accepted, not fixed here: the brain's token
cannot edit `.github/workflows/` on purpose (#47), so a human with workflow rights applies the pins
later. Pins resolved from the current tags on 2026-11-28 (keep the tag as a comment):
- `actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4` (claude.yml, ci.yml, needs-human-notify.yml)
- `actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020 # v4` (ci.yml)
- `actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065 # v5` (ci.yml)
- `anthropics/claude-code-action@4411a9e9b0283becf4b924f7bce360fd7756c78c # v1` (claude.yml)
Aikido raised no finding for the Dockerfile or docker-compose.yml (hardened in #35). The base image
stays `python:3.12-slim` without a digest: every deploy rebuilds and picks up Debian/Python security
patches, and nobody runs Dependabot to bump a digest during the hackathon. If Aikido flags it later,
pin to `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016`
(index digest on 2026-11-28).

## 2026-11-28 #94 Rebase of demo-path PRs: the wizard wins, both PDF views stay
- #53 vs #86: the step-by-step wizard stays. "Fill demo case" now fills `state.formValues` for every
  section and redraws the current one (it no longer only fills inputs that are visible).
- #52 vs #16: the split view's PDF iframe is added, and the token-protected "Open PDF in new tab" link stays. Once
  verified, the iframe loads the PDF via a Bearer fetch (blob URL) so it doesn't show a 401.
- `tests/test_checklist_urls.py`: HTTP 429/503 counts as "not verified" (with a warning), not a failure;
  service.berlin.de rate-limits CI runners and that turned unrelated PRs red.

## #14 "Fill demo case" reads a static copy of the fixture
`web/demo_case.json` is a copy of `fixtures/demo_case.json` (owned by lane:proof), served by the existing static mount. That keeps the button in lane:experience: no new API endpoint, no contract change, and no Dockerfile change (the image only ships `app/` and `web/`). `tests/test_web_demo_case.py` fails if the two copies drift. If you edit the fixture, copy it to `web/` too.

- #124 Dispatcher un-hold rule: every loop, an open non-draft PR labelled `hold` is un-held (labels `hold`, `attempt-1/2`, `needs-human`, `nh:review` removed + one 🤖 comment) when it is MERGEABLE, all checks pass, its newest commit is newer than the newest `hold`/`needs-human` label event, no `nh:*` label other than `nh:review` is on it, no dispatcher task is running on it, that `hold` was added by the dispatcher's own login (`BOT_LOGIN`, else the GH_TOKEN user), and no review requests changes. Caveat: the token currently belongs to a human's account, so holds that human adds by hand look like bot holds; a dedicated bot account token for the dispatcher would tell them apart.

## 2026-11-28 #117 Conversational followups for missing info
`write_checklist` system prompt handles Kindergeld (warns that benefit is paid back only 6 months before the application) and Wohngeld (says she may be eligible, never names an amount). `gemini.answer_followup` prompt updated to ask the user for missing details specific to the service (like twins/children for kindergeld, rent for wohngeld) if they are not present in the situation.

## 2026-11-28 #108 /api/ask timeout budget bounded below the 30s UI timeout
To prevent the UI from aborting `/api/ask` after 30s (which hides the fallback checklist from the user), `/api/ask` now enforces a 25s overall time budget. This budget is dynamically shared across both Gemini calls (understanding + writing). If Gemini hangs or uses the whole budget, `gemini.py` aborts early and gracefully returns the deterministic sourced checklist. The UI timeout remains at 30s as a safety net.
