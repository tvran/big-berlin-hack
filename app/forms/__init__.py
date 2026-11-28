"""Form library: schemas of real official forms, preview building and PDF rendering. Owner: lane:core."""

import json
from functools import cache
from pathlib import Path

from app.models import FormSchema

FORMS_DIR = Path(__file__).parent
FORM_FILES = {
    "berlin-anmeldung": "berlin_anmeldung.json",
    "kg1": "kg1.json",
    "wohngeld": "wohngeld.json",
    "not-supported": "not-supported.json"
}


@cache
def load_schema(form_id: str) -> FormSchema:
    if form_id not in FORM_FILES:
        raise KeyError(form_id)
    return FormSchema.model_validate(json.loads((FORMS_DIR / FORM_FILES[form_id]).read_text("utf-8")))


def sensitive_keys(form_id: str) -> set[str]:
    return {f.key for f in load_schema(form_id).fields if f.sensitive}
