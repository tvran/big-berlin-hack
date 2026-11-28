"""HTTP API. Every endpoint here is listed in docs/ARCHITECTURE.md "Contracts"."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response

from app import agent, auth, config, forms
from app.forms import preview as fp
from app.integrations import clickhouse, gradium, vonage
from app.models import (
    AskRequest,
    AskResponse,
    CasePage,
    ChecklistItem,
    FollowUpRequest,
    FollowUpResponse,
    FormPreview,
    FormSchema,
    FormSubmit,
    FunnelMetrics,
    NextStep,
    Situation,
    Source,
    VerifyCheck,
    VerifyCheckResponse,
    VerifyStart,
    VerifyStartResponse,
    VoiceSTTResponse,
    VoiceTTSRequest,
)
from app.models import SecureFields as SecureFieldsIn

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")
APPOINTMENT_URL = "https://service.berlin.de/terminvereinbarung/"


def _case(case_id: str) -> dict:
    case = clickhouse.get_case(case_id)
    if case is None:
        raise HTTPException(404, "case not found")
    return case


def _token(authorization: str | None) -> str | None:
    return authorization.removeprefix("Bearer ").strip() if authorization else None


@router.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "integrations": {**agent.integration_modes(), "vonage": vonage.mode()},
        "config": config.readiness(),
    }


@router.get("/metrics/funnel", response_model=FunnelMetrics)
def funnel_metrics() -> FunnelMetrics:
    metrics = clickhouse.get_funnel_metrics()
    return FunnelMetrics(**metrics)


@router.post("/ask", response_model=AskResponse)
def ask(req: AskRequest) -> AskResponse:
    return agent.ask(req)  # MissingKey -> 503 via the handler in app/main.py


@router.get("/forms/{form_id}", response_model=FormSchema)
def get_form(form_id: str) -> FormSchema:
    try:
        return forms.load_schema(form_id)
    except KeyError as e:
        raise HTTPException(404, "unknown form") from e


def _preview(case: dict) -> FormPreview:
    form_id = case["form_id"]
    fields = fp.build_fields(form_id, case["form"], set(case["secure"]))
    as_of = forms.load_schema(form_id).as_of
    src = Source(title="Termin buchen – Service Berlin", url=APPOINTMENT_URL, as_of=as_of)
    steps = [
        NextStep(title="Review the form", detail="Check every field. We never submit anything for you."),
        NextStep(title="Enter passport/ID number on the secure page",
                 detail="Unlocked by an SMS code; this number never goes to the AI."),
        NextStep(title="Book a Bürgeramt appointment", detail="Or call 115.", url=APPOINTMENT_URL, source=src),
        NextStep(title="Bring passport/ID, the signed form and the landlord confirmation",
                 detail="Sign the form by hand."),
    ]
    return FormPreview(case_id=case["case_id"], form_id=form_id, fields=fields,
                       missing=fp.missing_required(form_id, fields),
                       pdf_url=f"/api/cases/{case['case_id']}/pdf", appointment_url=APPOINTMENT_URL,
                       next_steps=steps)


@router.post("/cases/{case_id}/form", response_model=FormPreview)
def submit_form(case_id: str, body: FormSubmit, authorization: str | None = Header(None)) -> FormPreview:
    case = _case(case_id)
    if case.get("phone") and not auth.valid(case_id, _token(authorization)):
        raise HTTPException(401, "verify by SMS code first")
    leaked = set(body.fields) & forms.sensitive_keys(case["form_id"])
    if leaked:
        raise HTTPException(422, f"sensitive fields must use the secure page: {sorted(leaked)}")
    known = {f.key for f in forms.load_schema(case["form_id"]).fields}
    merged = {**case["form"], **{k: v for k, v in body.fields.items() if k in known}}
    case = clickhouse.update_case(case_id, form={k: v for k, v in merged.items() if v})
    return _preview(case)


@router.get("/cases/{case_id}/pdf")
def pdf(case_id: str, authorization: str | None = Header(None)) -> Response:
    case = _case(case_id)
    if case.get("phone") and not auth.valid(case_id, _token(authorization)):
        raise HTTPException(401, "verify by SMS code first")
    data = fp.render_pdf(case["form_id"], _preview(case).fields)
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="anmeldung-{case_id}.pdf"'})


@router.post("/verify/start", response_model=VerifyStartResponse)
def verify_start(body: VerifyStart) -> VerifyStartResponse:
    case = _case(body.case_id)
    if case.get("phone") and case["phone"] != body.phone:
        raise HTTPException(409, "this case is already bound to another phone number")
    request_id = vonage.start_verify(body.phone)
    clickhouse.update_case(body.case_id, phone=body.phone, verify_request=request_id)
    return VerifyStartResponse(request_id=request_id, mode=vonage.mode())


@router.post("/verify/check", response_model=VerifyCheckResponse)
def verify_check(body: VerifyCheck) -> VerifyCheckResponse:
    if not vonage.check_verify(body.request_id, body.code):
        return VerifyCheckResponse(verified=False)
    case_id = clickhouse.find_by_verify_request(body.request_id)
    if case_id is None:
        return VerifyCheckResponse(verified=False)
    clickhouse.update_case(case_id, phone_verified=True)
    return VerifyCheckResponse(verified=True, token=auth.issue(case_id))


@router.post("/cases/{case_id}/secure-fields")
def secure_fields(case_id: str, body: SecureFieldsIn, authorization: str | None = Header(None)) -> dict:
    if not auth.valid(case_id, _token(authorization)):
        raise HTTPException(401, "verify by SMS code first")
    case = _case(case_id)
    allowed = forms.sensitive_keys(case["form_id"])
    extra = set(body.fields) - allowed
    if extra:
        raise HTTPException(422, f"not a sensitive field: {sorted(extra)}")
    clickhouse.update_case(case_id, secure={**case["secure"], **body.fields})
    return {"ok": True, "secure_fields_set": sorted({**case["secure"], **body.fields})}


@router.get("/cases/{case_id}", response_model=CasePage)
def case_page(case_id: str, authorization: str | None = Header(None)) -> CasePage:
    if not auth.valid(case_id, _token(authorization)):
        raise HTTPException(401, "verify by SMS code first")
    case = _case(case_id)
    return CasePage(case_id=case_id, situation=Situation(**case["situation"]),
                    checklist=[ChecklistItem(**i) for i in case["checklist"]],
                    preview=_preview(case) if case["form"] else None,
                    secure_fields_set=sorted(case["secure"]), reminders=case["reminders"],
                    history=case.get("history", []),
                    updated_at=case["updated_at"])


@router.post("/cases/{case_id}/followup", response_model=FollowUpResponse)
def followup(case_id: str, body: FollowUpRequest) -> FollowUpResponse:
    asked_at = datetime.now(timezone.utc).isoformat()
    result = agent.handle_followup(_case(case_id), body.message)
    history = [{"role": "user", "text": body.message, "timestamp": asked_at},
               {"role": "assistant", "text": result.answer,
                "timestamp": datetime.now(timezone.utc).isoformat()}]
    try:
        clickhouse.update_case(case_id, append_history=history)
    except Exception as e:  # history is best effort: the user still gets the answer
        log.warning("could not store follow-up history for case %s: %s", case_id, type(e).__name__)
    return result


@router.post("/voice/stt", response_model=VoiceSTTResponse)
async def voice_stt(request: Request) -> VoiceSTTResponse:
    audio = await request.body()
    try:
        text = gradium.stt(audio)
    except gradium.GradiumUnavailable as e:
        raise HTTPException(503, str(e)) from e
    return VoiceSTTResponse(text=text)


@router.post("/voice/tts")
def voice_tts(body: VoiceTTSRequest) -> Response:
    try:
        audio = gradium.tts(body.text)
    except gradium.GradiumUnavailable as e:
        raise HTTPException(503, str(e)) from e
    return Response(audio, media_type="audio/wav")
