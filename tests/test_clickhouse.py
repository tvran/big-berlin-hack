"""ClickHouse live path against a tiny fake of the HTTP interface (no real database needed)."""

import json
import re

import httpx
import pytest

from app.config import IntegrationError
from app.integrations import clickhouse


class FakeClickHouse:
    """Keeps the newest row per case_id, like ReplacingMergeTree ... FINAL."""

    def __init__(self):
        self.cases: dict[str, dict] = {}
        self.reminders: list[dict] = []
        self.ddl: list[str] = []
        self.headers: dict = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.headers = dict(request.headers)
        q = request.url.params["query"]
        body = request.content.decode()
        if q.startswith("CREATE TABLE"):
            self.ddl.append(q)
            return httpx.Response(200)
        if q.startswith("INSERT INTO cases"):
            row = json.loads(body)
            old = self.cases.get(row["case_id"])
            if old is None or row["updated_at"] >= old["updated_at"]:
                self.cases[row["case_id"]] = row
            return httpx.Response(200)
        if q.startswith("INSERT INTO reminders"):
            self.reminders += [json.loads(line) for line in body.splitlines()]
            return httpx.Response(200)
        assert request.url.params["select_sequential_consistency"] == "1"
        if "WHERE case_id" in q:
            row = self.cases.get(request.url.params["param_cid"])
            return httpx.Response(200, text=json.dumps({"data": row["data"]}) + "\n" if row else "")
        if "WHERE verify_request" in q:
            rid = request.url.params["param_rid"]
            hit = next((r for r in self.cases.values() if r["verify_request"] == rid), None)
            return httpx.Response(200, text=json.dumps({"case_id": hit["case_id"]}) + "\n" if hit else "")
        if "total_cases" in q:
            total = len(self.cases)
            forms = sum(1 for c in self.cases.values() if json.loads(c["data"]).get("form"))
            verified = sum(1 for c in self.cases.values() if json.loads(c["data"]).get("phone_verified"))
            return httpx.Response(200, text=json.dumps({
                "total_cases": str(total),
                "forms_started": str(forms),
                "verified_users": str(verified)
            }) + "\n")
        raise AssertionError(f"unexpected query {q}")


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("CLICKHOUSE_HOST", "https://ch.example:8443")
    monkeypatch.setenv("CLICKHOUSE_USER", "default")
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "pw")
    monkeypatch.setattr(clickhouse, "_schema_ready", False)
    return FakeClickHouse()


def test_case_round_trip_and_updates(fake):
    client = httpx.Client(transport=httpx.MockTransport(fake))
    cid = clickhouse.create_case({"situation": {"to_city": "Berlin"}}, client=client)
    assert len(fake.ddl) == 2 and fake.headers["x-clickhouse-key"] == "pw"
    case = clickhouse.get_case(cid, client=client)
    assert case["situation"] == {"to_city": "Berlin"} and case["form"] == {}
    assert case["history"] == []

    clickhouse.update_case(cid, client=client, form={"surname": "Muster"})
    clickhouse.update_case(cid, client=client, verify_request="req-1", phone="+49000")
    clickhouse.update_case(
        cid, client=client, append_history=[{"role": "user", "text": "Hi", "timestamp": "2026"}]
    )
    clickhouse.update_case(
        cid, client=client, append_history=[{"role": "assistant", "text": "Hello", "timestamp": "2026"}]
    )
    case = clickhouse.get_case(cid, client=client)
    assert case["form"] == {"surname": "Muster"} and case["phone"] == "+49000"
    assert case["history"] == [
        {"role": "user", "text": "Hi", "timestamp": "2026"},
        {"role": "assistant", "text": "Hello", "timestamp": "2026"},
    ]
    assert clickhouse.find_by_verify_request("req-1", client=client) == cid
    assert clickhouse.find_by_verify_request("nope", client=client) is None
    assert clickhouse.get_case("missing", client=client) is None
    assert len(fake.ddl) == 2, "schema is created once"


def test_reminders_are_written_to_queue_table(fake):
    client = httpx.Client(transport=httpx.MockTransport(fake))
    cid = clickhouse.create_case({}, client=client)
    clickhouse.update_case(cid, client=client, reminders=[
        {"send_at": "2026-12-01T09:00:00+01:00", "text": "Anmeldung", "status": "scheduled"}])
    assert fake.reminders[0]["send_at"] == "2026-12-01 08:00:00.000"  # stored in UTC
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", fake.reminders[0]["updated_at"])


def test_update_unknown_case_raises_key_error(fake):
    client = httpx.Client(transport=httpx.MockTransport(fake))
    with pytest.raises(KeyError):
        clickhouse.update_case("missing", client=client, form={})


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(500, headers={"X-ClickHouse-Exception-Code": "60"}, text="secret row"),
    lambda r: (_ for _ in ()).throw(httpx.ConnectTimeout("slow", request=r)),
])
def test_failures_become_integration_errors_without_row_data(fake, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(IntegrationError, match="ClickHouse") as e:
        clickhouse.create_case({"secure": {"id": "C01X00T47"}}, client=client)
    assert "secret" not in str(e.value) and "C01X00T47" not in str(e.value)
    assert clickhouse._schema_ready is False, "a failed DDL is retried on the next call"


def test_funnel_metrics(fake):
    client = httpx.Client(transport=httpx.MockTransport(fake))
    assert clickhouse.get_funnel_metrics(client=client) == {"total_cases": 0, "forms_started": 0, "verified_users": 0}

    _ = clickhouse.create_case({}, client=client)
    cid2 = clickhouse.create_case({}, client=client)
    clickhouse.update_case(cid2, client=client, form={"name": "Test"})
    cid3 = clickhouse.create_case({}, client=client)
    clickhouse.update_case(cid3, client=client, form={"name": "Test"}, phone="+49000", phone_verified=True)

    metrics = clickhouse.get_funnel_metrics(client=client)
    assert metrics == {"total_cases": 3, "forms_started": 2, "verified_users": 1}
