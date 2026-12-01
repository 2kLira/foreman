"""The HTTP layer: runs, live events over SSE, and human review by API."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from foreman.server import create_app, wait_until


@pytest.fixture
def api() -> tuple[TestClient, object]:
    app = create_app()
    return TestClient(app), app


def sse(body: str) -> list[tuple[str, dict]]:
    out = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "event" in lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_scenario_run_completes(api):
    client, app = api
    r = client.post("/runs", json={"scenario": "chaos", "latency_scale": 0})
    assert r.status_code == 201
    rid = r.json()["id"]
    wait_until(app, rid, {"done", "failed"})
    v = client.get(f"/runs/{rid}").json()
    assert v["status"] == "done" and v["verdict"] == "accept"
    assert v["usage"]["worker"]["calls"] == 7


def test_events_stream_replays_and_closes_with_status(api):
    client, app = api
    rid = client.post("/runs", json={"scenario": "judge_rejects", "latency_scale": 0}).json()["id"]
    wait_until(app, rid, {"done"})
    with client.stream("GET", f"/runs/{rid}/events") as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        events = sse(r.read().decode())
    kinds = [e["kind"] for name, e in events if name == "trace"]
    assert "reject" in kinds and "complete" in kinds
    assert events[-1][0] == "status" and events[-1][1]["verdict"] == "accept"


def test_human_review_over_http(api):
    client, app = api
    rid = client.post("/runs", json={"scenario": "degraded", "human_review": True, "latency_scale": 0}).json()["id"]
    wait_until(app, rid, {"paused"})
    v = client.get(f"/runs/{rid}").json()
    assert v["question"]["gaps"] == ["Migration effort"]

    r = client.post(f"/runs/{rid}/decision", json={"action": "accept_partial", "note": "ship it"})
    assert r.status_code == 200
    wait_until(app, rid, {"done"})
    v = client.get(f"/runs/{rid}").json()
    assert v["verdict"] == "give_up" and "Migration effort" in v["final"]


def test_decision_on_a_run_that_is_not_paused_is_a_conflict(api):
    client, app = api
    rid = client.post("/runs", json={"scenario": "happy_path", "latency_scale": 0}).json()["id"]
    wait_until(app, rid, {"done"})
    assert client.post(f"/runs/{rid}/decision", json={"action": "retry"}).status_code == 409


def test_budget_override_from_the_request(api):
    client, app = api
    rid = client.post("/runs", json={"scenario": "chaos", "max_model_calls": 8, "latency_scale": 0}).json()["id"]
    wait_until(app, rid, {"done"})
    v = client.get(f"/runs/{rid}").json()
    assert v["verdict"] == "give_up" and v["stop_reason"].startswith("budget")


@pytest.mark.parametrize(
    "body,code",
    [({}, 422), ({"scenario": "chaos", "task": "x"}, 422), ({"scenario": "nope"}, 404)],
)
def test_bad_requests(api, body, code):
    client, _ = api
    assert client.post("/runs", json=body).status_code == code


def test_unknown_run_is_404(api):
    client, _ = api
    assert client.get("/runs/missing").status_code == 404


def test_viewer_is_served(api):
    client, _ = api
    r = client.get("/")
    assert r.status_code == 200 and "EventSource" in r.text
