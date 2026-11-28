"""API contract models. These mirror docs/ARCHITECTURE.md "Contracts".
Changing a model = contract change = its own PR reviewed by core + experience."""

from typing import Literal

from pydantic import BaseModel, Field


class Source(BaseModel):
    title: str
    url: str
    as_of: str = Field(description="ISO date the page was fetched/checked, e.g. 2026-11-28")
    official: bool = Field(default=True, description="False for non-government sources (shown with a label)")


class ChecklistItem(BaseModel):
    id: str
    title: str
    detail: str
    due: str | None = Field(None, description="ISO date or null")
    due_label: str = Field(description='Human label: "by 12 Dec", "now", "on the day"')
    sources: list[Source]


class Situation(BaseModel):
    service: Literal["anmeldung", "bank_account", "kindergeld", "wohngeld", "other", "out_of_scope"] = "anmeldung"
    topic: str | None = None  # the user's actual goal in a few English words
    from_city: str | None = None
    from_country: str | None = None
    to_city: str | None = None
    city_assumed: bool = False
    move_in_date: str | None = None
    people: int = 1
    language: str = "en"


class AskRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    move_in_date: str | None = Field(None, description="optional ISO date if the UI already knows it")
    language: str | None = Field(None, max_length=5, description="UI-picked answer language; None = detect")
    clarify: bool = False
    destination_city: str | None = Field(None, min_length=1, max_length=100)


class SearchTransparency(BaseModel):
    query: str
    pages: list[Source]


class AskResponse(BaseModel):
    case_id: str
    situation: Situation
    answer: str = Field(description="Short plain-language summary shown above the checklist")
    checklist: list[ChecklistItem]
    form_id: str | None = None
    mode: dict[str, str] = Field(description='per integration: "live" or "stub (...)"')
    search_transparency: list[SearchTransparency] | None = None
    clarification: Literal["destination_city"] | None = None


class FollowUpRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class FollowUpResponse(BaseModel):
    answer: str
    new_checklist_items: list[ChecklistItem]


class FormField(BaseModel):
    key: str
    label: str
    label_de: str
    section: str
    type: Literal["text", "date", "select", "postcode"] = "text"
    required: bool = False
    sensitive: bool = Field(False, description="never sent to the LLM; entered only on the verified case page")
    signature: bool = False
    options: list[str] | None = None


class FormSchema(BaseModel):
    form_id: str
    title: str
    title_de: str
    source_url: str
    as_of: str
    note: str = ""
    fields: list[FormField]


class FormSubmit(BaseModel):
    fields: dict[str, str]


FieldStatus = Literal["filled", "missing", "secure_link", "signature"]


class PreviewField(BaseModel):
    key: str
    label: str
    label_de: str
    value: str | None
    status: FieldStatus


class NextStep(BaseModel):
    title: str
    detail: str
    url: str | None = None
    source: Source | None = None


class OfficialDocument(BaseModel):
    """One official PDF of a case (main form first, then e.g. the landlord confirmation). Additive (forms library)."""
    form_id: str
    title: str
    title_de: str
    audience: Literal["you", "landlord"] = "you"
    pdf_url: str
    source_url: str
    source_domain: str
    stand: str | None = Field(None, description="version date printed on the form, if any")
    label: str = Field(description='e.g. "Official form from berlin.de, version 2016-11-02"')
    thumbnail_url: str


class FormPreview(BaseModel):
    case_id: str
    form_id: str
    fields: list[PreviewField]
    missing: list[str]
    pdf_url: str
    appointment_url: str
    next_steps: list[NextStep]
    documents: list[OfficialDocument] = Field(default_factory=list,
                                              description="official PDFs to download; empty for demo forms")


class VerifyStart(BaseModel):
    case_id: str
    phone: str = Field(min_length=6, max_length=20, description="E.164, e.g. +4915112345678")


class VerifyStartResponse(BaseModel):
    request_id: str
    mode: str


class VerifyCheck(BaseModel):
    request_id: str
    code: str = Field(min_length=4, max_length=10)


class VerifyCheckResponse(BaseModel):
    verified: bool
    token: str | None = None


class SecureFields(BaseModel):
    fields: dict[str, str]


class Reminder(BaseModel):
    send_at: str
    text: str
    status: Literal["scheduled", "sent", "failed"] = "scheduled"


class HistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: str
    timestamp: str


class CasePage(BaseModel):
    case_id: str
    situation: Situation
    checklist: list[ChecklistItem]
    preview: FormPreview | None
    secure_fields_set: list[str]
    reminders: list[Reminder]
    history: list[HistoryMessage] = Field(default_factory=list)
    updated_at: str


class HealthResponse(BaseModel):
    status: str
    integrations: dict[str, str]
    config: dict[str, str | bool]
    gemini_model: str


class VoiceTTSRequest(BaseModel):
    text: str
    language: str | None = None  # e.g. "de", "en"; guessed from the text when missing


class VoiceSTTResponse(BaseModel):
    text: str


class FunnelMetrics(BaseModel):
    total_cases: int
    forms_started: int
    verified_users: int

class InsightsMetrics(BaseModel):
    questions_per_service: dict[str, int]
    questions_per_city: dict[str, int]
    median_answer_time_ms: int
    top_missing_documents: dict[str, int]
