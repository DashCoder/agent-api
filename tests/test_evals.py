"""Eval on the Plugins page: ask an agent a test prompt, a judge model scores the reply."""
import json
import time

import httpx
import pytest

from tests.test_console import login
from tests.test_plugins import make, plugin


@pytest.fixture
def c(tmp_path):
    client = make(tmp_path, [plugin], openrouter_api_key="sk-or-test")
    judged = []

    def judge(req: httpx.Request):
        body = json.loads(req.content)
        judged.append(body)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
            "score": 4, "pass": True, "summary": "Answers the question.",
            "checks": [{"criterion": "Answers it", "ok": True, "note": "yes"}]})}}], "usage": {}})
    client.app.state.llm_transport = httpx.MockTransport(judge)
    client.judged = judged
    return client


def wait(c, rid):
    for _ in range(100):
        r = c.get(f"/api/admin/evals/runs/{rid}").json()
        if r["status"] != "running":
            return r
        time.sleep(0.05)
    raise AssertionError("eval still running")


def test_default_prompt_save_and_reset(c):
    assert c.get("/api/admin/evals/demo").status_code == 401
    login(c)
    e = c.get("/api/admin/evals/demo").json()
    assert e["prompt"] and "invent" in e["criteria"] and not e["custom"] and e["judge"].startswith("anthropic/claude-sonnet-5.5")
    e = c.put("/api/admin/evals/demo", json={"prompt": "List my notes", "criteria": "Lists notes."}).json()
    assert (e["prompt"], e["criteria"], e["custom"]) == ("List my notes", "Lists notes.", True)
    e = c.delete("/api/admin/evals/demo").json()
    assert not e["custom"] and e["prompt"] == e["defaults"]["prompt"]
    assert c.get("/api/admin/evals/nope").status_code == 404


def test_run_asks_the_agent_then_the_judge(c):
    login(c)
    with c:
        run = c.post("/api/admin/evals/demo/run", json={"prompt": "What are your rates?"}).json()
        assert run["status"] == "running"
        r = wait(c, run["id"])
    assert r["status"] == "done", r
    assert r["score"] == 4 and r["pass"] and r["summary"] == "Answers the question."
    assert "Mock agent" in r["reply"] or r["reply"]                             # the mock agent answered
    prompt = c.judged[0]["messages"][1]["content"]
    assert "What are your rates?" in prompt and "Reply:" in prompt
    hist = c.get("/api/admin/evals/demo").json()["results"]
    assert hist[0]["id"] == run["id"] and hist[0]["score"] == 4
