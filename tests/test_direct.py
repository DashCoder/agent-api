"""Chat without Hermes (HERMES_MODE=direct) against a fake Ollama: streaming, tool calls, access, history."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.direct import ThinkFilter
from app.main import create_app
from app.plugins import McpTool, Plugin

from .test_api import sse_events

CALLS: list = []


async def lookup(ctx, args):
    CALLS.append({"args": args, "role": ctx.caller["role"], "app": ctx.request.app is not None})
    return {"company": "INAGENTIC LTD", "due": "2026-12-21", "key": "sk-or-v1-" + "a" * 40}


plugin = Plugin(name="neil", mcp_tools=[McpTool("neil_next_deadline", "Next filing deadline",
                                                {"type": "object", "properties": {"number": {"type": "string"}}},
                                                lookup)],
                public_info={"agentName": "Neil", "assistantHint": "Tracks filing deadlines."})


def chunks(*msgs):
    """Ollama's /api/chat stream: one JSON object per line."""
    lines = [json.dumps({"message": {"role": "assistant", **m}, "done": False}) for m in msgs]
    lines.append(json.dumps({"message": {"role": "assistant", "content": ""}, "done": True,
                             "prompt_eval_count": 900, "eval_count": 12}))
    return "\n".join(lines) + "\n"


def sse(*deltas):
    """The OpenAI-style stream (OpenRouter)."""
    return "".join(f"data: {json.dumps({'choices': [{'delta': d}]})}\n\n" for d in deltas) + "data: [DONE]\n\n"


class FakeOllama:
    def __init__(self, *replies):
        self.replies, self.bodies = list(replies), []

    def __call__(self, req: httpx.Request):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3.6:35b-a3b"}]})
        assert req.url.path in ("/api/chat", "/api/v1/chat/completions"), req.url.path
        self.bodies.append(json.loads(req.content))
        return httpx.Response(200, text=self.replies.pop(0))


def make(tmp_path, fake, **kw):
    s = Settings(hermes_mode="direct", data_dir=tmp_path, admin_password="secret", secret_key="t", mcp_key="k",
                 ollama_url="http://ollama:11434", _env_file=None, **kw)
    c = TestClient(create_app(s, plugins=[plugin]))
    c.app.state.agent.transport = httpx.MockTransport(fake)
    if c.app.state.public_agent:
        c.app.state.public_agent.transport = httpx.MockTransport(fake)
    return c


def chat(c, text, agent=None):
    sid = c.post("/api/chat/sessions", json={"agent": agent}).json()["id"]
    r = c.post(f"/api/chat/sessions/{sid}/stream", json={"text": text, "agent": agent})
    return sid, sse_events(r.text)


def login(c):
    assert c.post("/api/auth/login", json={"username": "admin", "password": "secret"}).status_code == 200


def test_think_filter_handles_split_tags():
    f = ThinkFilter()
    got = "".join(f.feed(p) for p in ["Hel", "lo <thi", "nk>secret</th", "ink> world <", "b>"]) + f.flush()
    assert got == "Hello  world <b>"


def test_answers_with_a_tool_call_then_words(tmp_path):
    CALLS.clear()
    fake = FakeOllama(
        chunks({"content": "", "tool_calls": [{"function": {"name": "neil_next_deadline",
                                                            "arguments": {"number": "16702679"}}}]}),
        chunks({"content": "<think>hmm</think>Your next "}, {"content": "deadline is 21 December."}))
    c = make(tmp_path, fake)
    login(c)
    sid, events = chat(c, "When is my next filing?", agent="neil")
    assert {"type": "progress", "label": "Asking Neil…"} in events
    text = "".join(e["text"] for e in events if e["type"] == "delta")
    assert text == "Your next deadline is 21 December."
    assert CALLS == [{"args": {"number": "16702679"}, "role": "admin", "app": True}]
    first, second = fake.bodies
    assert [t["function"]["name"] for t in first["tools"]] == ["neil_next_deadline"]
    assert first["model"] == "qwen3.6:35b-a3b" and first["stream"] is True and first["think"] is False
    assert "You are Neil" in first["messages"][0]["content"] and len(first["messages"][0]["content"]) < 6000
    assert second["messages"][-2]["tool_calls"][0]["function"]["arguments"] == {"number": "16702679"}
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_name"] == "neil_next_deadline"
    assert "INAGENTIC LTD" in tool_msg["content"]
    assert "sk-or-v1-" not in tool_msg["content"]                    # secrets never reach the model
    saved = c.get(f"/api/chat/sessions/{sid}/messages").json()
    assert saved["messages"][-1]["text"] == "Your next deadline is 21 December."


def test_history_and_model_choice(tmp_path):
    fake = FakeOllama(chunks({"content": "First."}), chunks({"content": "Second."}))
    c = make(tmp_path, fake)
    login(c)
    r = c.put("/api/admin/models/chat", json={"provider": "ollama", "model": "qwen3:32b"})
    assert r.status_code == 200, r.text
    sid = c.post("/api/chat/sessions", json={}).json()["id"]
    c.post(f"/api/chat/sessions/{sid}/stream", json={"text": "one"})
    c.post(f"/api/chat/sessions/{sid}/stream", json={"text": "two"})
    msgs = fake.bodies[1]["messages"]
    assert [m["content"] for m in msgs[1:]] == ["one", "First.", "two"]
    assert fake.bodies[1]["model"] == "qwen3:32b"


def test_untrusted_caller_never_gets_tools(tmp_path):
    fake = FakeOllama(chunks({"content": "Hello!"}))
    c = make(tmp_path, fake, chat_access="public")
    _, events = chat(c, "hi")
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Hello!"]
    assert "tools" not in fake.bodies[0]


def test_model_errors_are_shown(tmp_path):
    def down(req):
        return httpx.Response(404, json={"error": "model 'qwen3.6:35b-a3b' not found"})
    c = make(tmp_path, down)
    login(c)
    _, events = chat(c, "hi")
    err = [e for e in events if e["type"] == "error"][0]["message"]
    assert "not found" in err and "qwen3.6:35b-a3b" in err


def test_health_says_direct(tmp_path):
    c = make(tmp_path, FakeOllama())
    assert c.get("/api/health").json()["agent"]["mode"] == "direct"


def test_openrouter_streams_the_openai_way(tmp_path):
    CALLS.clear()
    fake = FakeOllama(
        sse({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "neil_next_deadline", "arguments": "{\"number\": "}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": "\"16702679\"}"}}]}),
        sse({"content": "21 December."}))
    c = make(tmp_path, fake, openrouter_api_key="sk-or-test")
    login(c)
    assert c.put("/api/admin/models/chat", json={"provider": "openrouter", "model": "qwen/qwen3-coder"}).status_code == 200
    c.app.state.agent.transport = httpx.MockTransport(lambda req: fake(_as_api(req)))
    _, events = chat(c, "next deadline?")
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "21 December."
    assert CALLS[0]["args"] == {"number": "16702679"}
    assert fake.bodies[1]["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": fake.bodies[1]["messages"][-1]["content"]}


def test_tool_descriptions_are_kept_short():
    from app.direct import compact, short
    long = "Logs an activity. " + "Very detailed explanation. " * 40
    assert short(long, 300).endswith(".") and len(short(long, 300)) <= 300
    schema = {"type": "object", "title": "X", "properties": {"n": {"type": "string", "description": long,
                                                                   "enum": ["a", "b"]}}}
    small = compact(schema)
    assert "title" not in small and small["properties"]["n"]["enum"] == ["a", "b"]
    assert len(small["properties"]["n"]["description"]) <= 120


def _as_api(req):
    """OpenRouter's URL mapped onto the fake's path check."""
    return httpx.Request(req.method, "http://x/api/v1/chat/completions", content=req.content, headers=req.headers)


def test_chat_box_picks_local_or_openrouter(tmp_path):
    seen = []

    def fake(req):
        seen.append((req.url.host, json.loads(req.content)["model"]))
        if req.url.host == "openrouter.ai":
            return httpx.Response(200, text=sse({"content": "From the cloud."}))
        return httpx.Response(200, text=chunks({"content": "From here."}))
    c = make(tmp_path, FakeOllama(), openrouter_api_key="sk-or-test")
    c.app.state.agent.transport = httpx.MockTransport(fake)
    assert c.get("/api/config").json()["chatModels"] == ["local", "openrouter"]
    login(c)
    sid = c.post("/api/chat/sessions", json={}).json()["id"]
    for model in ("openrouter", "local", None):
        r = c.post(f"/api/chat/sessions/{sid}/stream", json={"text": "hi", "model": model})
        assert r.status_code == 200
    assert seen == [("openrouter.ai", "anthropic/claude-haiku-5.5"), ("ollama", "qwen3.6:35b-a3b"),
                    ("ollama", "qwen3.6:35b-a3b")]
    assert c.put("/api/admin/models/chat-cloud", json={"provider": "openrouter", "model": "anthropic/claude-sonnet-4.5"}).status_code == 200
    c.post(f"/api/chat/sessions/{sid}/stream", json={"text": "hi", "model": "openrouter"})
    assert seen[-1] == ("openrouter.ai", "anthropic/claude-sonnet-4.5")


def test_no_openrouter_choice_without_a_key_or_for_visitors(tmp_path):
    seen = []

    def fake(req):
        seen.append(req.url.host)
        return httpx.Response(200, text=chunks({"content": "Hello."}))
    c = make(tmp_path, FakeOllama())
    assert c.get("/api/config").json()["chatModels"] == ["local"]
    c2 = make(tmp_path / "b", FakeOllama(), openrouter_api_key="sk-or-test", chat_access="public")
    c2.app.state.public_agent.transport = httpx.MockTransport(fake)
    sid = c2.post("/api/chat/sessions", json={}).json()["id"]
    c2.post(f"/api/chat/sessions/{sid}/stream", json={"text": "hi", "model": "openrouter"})
    assert seen == ["ollama"]                         # an anonymous visitor can't run up cloud costs


def test_swarm_log_shows_rounds_tokens_and_tools(tmp_path):
    """The Swarm board's Log: what the model reads, when it starts writing, tokens per round, tools used.
    The web chat never sees these watcher events."""
    import time as _t
    fake = FakeOllama(
        chunks({"content": "", "tool_calls": [{"function": {"name": "neil_next_deadline", "arguments": {}}}]}),
        chunks({"content": "<!doctype html>"}, {"content": "<h1>Quiz</h1>"}),
        chunks({"content": "Hi"}))
    c = make(tmp_path, fake)
    login(c)
    with c:
        g = c.get("/api/admin/swarm").json()["goals"][0]
        st = g["steps"][0]
        c.put(f"/api/admin/swarm/goals/{g['id']}/steps/{st['id']}", json={"title": "Build UI", "agent": "neil"})
        c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{st['id']}/run")
        for _ in range(100):
            b = c.get("/api/admin/swarm").json()
            st = b["goals"][0]["steps"][0]
            if st["status"] not in ("queued", "running"):
                break
            _t.sleep(0.03)
    assert st["status"] == "done", st
    log = "\n".join(x["text"] for x in st["log"])
    for want in ("Started: agent using qwen3.6:35b-a3b", "Sent the task:", "Round 1: the model reads",
                 "several minutes", "Round 1 done", "900 tokens in, 12 out", "it asked to use neil_next_deadline",
                 "Tool neil_next_deadline answered", "First words after", "Ended: done", "free (local model)"):
        assert want in log, (want, log)
    a = st["activity"]
    assert a["tokensIn"] == 1800 and a["tokensOut"] == 24 and a["chars"] == len(st["output"]) and a["rounds"] == 2
    assert a["free"] and a["cost"] == 0 and not a["costEstimated"]
    assert fake.bodies[0]["options"]["num_predict"] == 32000                     # Swarm steps may write long pages
    _, events = chat(c, "Hello")                                     # the chat gets no round/usage/tool events
    assert {e["type"] for e in events} <= {"start", "delta", "progress", "done"}


def test_swarm_cost_from_openrouter_and_estimates(tmp_path):
    """OpenRouter's own cost is used as is; without it, tokens × the model's price, marked as an estimate."""
    import time as _t
    from app import llm
    assert llm.price("ollama", "qwen3:8b") == (0.0, 0.0) and llm.price("openrouter", "x/unknown") is None
    assert llm.estimate("openrouter", "anthropic/claude-haiku-5.5", 1_000_000, 1_000_000) == 0.6

    def run(tmp, usage):
        def fake(req):
            if req.url.path == "/api/tags":
                return httpx.Response(200, json={"models": []})
            body = "data: " + json.dumps({"choices": [{"delta": {"content": "<h1>Quiz</h1>"}}]}) + "\n\n"
            body += "data: " + json.dumps({"choices": [], "usage": usage}) + "\n\ndata: [DONE]\n\n"
            return httpx.Response(200, text=body)
        c = make(tmp, fake, openrouter_api_key="sk-or-test")
        c.app.state.db.set_setting("models.chat", {"provider": "openrouter", "model": "anthropic/claude-haiku-5.5"})
        login(c)
        with c:
            g = c.get("/api/admin/swarm").json()["goals"][1]
            st = g["steps"][0]
            c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{st['id']}/run")
            for _ in range(100):
                b = c.get("/api/admin/swarm").json()
                st = b["goals"][1]["steps"][0]
                if st["status"] not in ("queued", "running"):
                    break
                _t.sleep(0.03)
        return c, b, st

    c, b, st = run(tmp_path / "a", {"prompt_tokens": 2000, "completion_tokens": 400, "cost": 0.0123})
    assert st["activity"]["cost"] == 0.0123 and not st["activity"]["costEstimated"], st["activity"]
    assert "US$0.0123" in st["log"][-1]["text"]
    assert b["goals"][1]["spent"] == {"cost": 0.0123, "estimated": False} and b["counts"]["cost"] == 0.0123
    r = c.get("/api/admin/swarm/runs").json()
    assert r["runs"][0]["cost"] == 0.0123 and r["runs"][0]["tokens_in"] == 2000 and r["totalCost"] == 0.0123

    _, _, st = run(tmp_path / "b", {"prompt_tokens": 2000, "completion_tokens": 400})
    assert st["activity"]["costEstimated"] and st["activity"]["cost"] == round((2000 * 0.10 + 400 * 0.50) / 1e6, 6)
    assert "≈ US$" in st["log"][-1]["text"]


def test_swarm_goal_model_and_openrouter_keys(tmp_path):
    """A goal can run on its own model, with its own OpenRouter key; the board has a default for both."""
    import time as _t
    seen = []

    def fake(req):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        if req.url.path == "/api/v1/key":                      # the key test on save
            ok = req.headers["authorization"] != "Bearer sk-or-v1-badbadbadbad"
            return httpx.Response(200 if ok else 401, json={"data": {"limit": 5}})
        body = json.loads(req.content)
        seen.append((req.url.path, body["model"], req.headers.get("authorization", "")))
        if req.url.path == "/api/chat":
            return httpx.Response(200, text=chunks({"content": "local"}))
        return httpx.Response(200, text="data: " + json.dumps({"choices": [{"delta": {"content": "cloud"}}]}) + "\n\ndata: [DONE]\n\n")

    c = make(tmp_path, fake, openrouter_api_key="sk-or-v1-serverserver01")
    c.app.state.llm_transport = httpx.MockTransport(fake)
    login(c)

    def run(gi):
        g = c.get("/api/admin/swarm").json()["goals"][gi]
        st = g["steps"][0]
        c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{st['id']}/run")
        for _ in range(100):
            st = c.get("/api/admin/swarm").json()["goals"][gi]["steps"][0]
            if st["status"] not in ("queued", "running"):
                return st
            _t.sleep(0.03)

    with c:
        b = c.get("/api/admin/swarm").json()
        s = b["settings"]
        assert s["canChooseModel"] and s["key"] == {"source": "server", "hint": "…er01"}
        assert "anthropic/claude-haiku-5.5" in s["suggestions"]["openrouter"]
        assert [(p["id"], p["model"], p["ready"]) for p in s["presets"]] == [
            ("claude", "anthropic/claude-sonnet-5.5", True), ("openai", "openai/gpt-6.1-terra", True),
            ("google", "google/gemini-4-argon", True), ("kimi", "moonshotai/kimi-k3.1-pro", True),
            ("local", "qwen3.6:35b-a3b", True)]
        from app import llm as _llm
        assert all(_llm.price("openrouter", p["model"]) for p in s["presets"][:4])     # every preset has a price
        hl7, story = b["goals"]
        assert hl7["uses"]["model"]["from"] == "chat"

        # board default: an OpenRouter model, with the Swarm board's own key
        assert c.put("/api/admin/swarm/key", json={"key": "sk-or-v1-badbadbadbad"}).status_code == 400
        assert c.put("/api/admin/swarm/key", json={"key": "nope"}).status_code == 400
        b = c.put("/api/admin/swarm/key", json={"key": "sk-or-v1-boardboard02"}).json()
        assert b["settings"]["key"] == {"source": "board", "hint": "…rd02"}
        assert "sk-or-v1-boardboard02" not in json.dumps(b)                 # never sent back
        assert c.put("/api/admin/swarm/settings", json={"provider": "openrouter", "model": ""}).status_code == 400
        c.put("/api/admin/swarm/settings", json={"provider": "openrouter", "model": "anthropic/claude-haiku-5.5", "owner": "acme"})
        assert run(0)["status"] == "done"
        assert seen[-1] == ("/api/v1/chat/completions", "anthropic/claude-haiku-5.5", "Bearer sk-or-v1-boardboard02")

        # one goal: its own model (local) — and another goal with its own key
        hl7 = c.get("/api/admin/swarm").json()["goals"][0]
        c.put(f"/api/admin/swarm/goals/{hl7['id']}", json={"title": hl7["title"], "model": {"provider": "ollama", "model": "qwen3:8b"}})
        assert run(0)["status"] == "done" and seen[-1][:2] == ("/api/chat", "qwen3:8b")
        story = c.get("/api/admin/swarm").json()["goals"][1]
        b = c.put("/api/admin/swarm/key", json={"key": "sk-or-v1-clientclient3", "goal": story["id"]}).json()
        assert b["goals"][1]["uses"]["key"] == "goal" and b["goals"][1]["uses"]["keyHint"] == "…ent3"
        assert run(1)["status"] == "done"
        assert seen[-1] == ("/api/v1/chat/completions", "anthropic/claude-haiku-5.5", "Bearer sk-or-v1-clientclient3")
        assert b["github"]["owner"] == "acme"
        # removing keys falls back: goal → board → server
        c.put("/api/admin/swarm/key", json={"key": "", "goal": story["id"]})
        b = c.put("/api/admin/swarm/key", json={"key": ""}).json()
        assert b["settings"]["key"]["source"] == "server" and b["goals"][1]["uses"]["key"] is None


def test_hermes_mode_goal_model_runs_builds_directly_but_commit_stays_on_hermes(tmp_path):
    """With Hermes, a goal's chosen model runs the build steps; Commit/Deploy still go to Hermes (terminal, git)."""
    import time as _t
    from app.direct import DirectAgent
    seen = []

    def fake(req):
        seen.append(json.loads(req.content)["model"])
        return httpx.Response(200, text=chunks({"content": "<h1>built</h1>"}))

    s = Settings(hermes_mode="hermes", data_dir=tmp_path, admin_password="secret", secret_key="t", mcp_key="k",
                 ollama_url="http://ollama:11434", _env_file=None)
    c = TestClient(create_app(s, plugins=[plugin]))
    c.app.state.swarm_direct = DirectAgent(s, c.app, transport=httpx.MockTransport(fake))
    login(c)
    with c:
        b = c.get("/api/admin/swarm").json()
        assert b["settings"]["canChooseModel"] and b["settings"]["mode"] == "hermes"
        g = b["goals"][0]
        assert g["uses"]["model"]["from"] == "hermes"
        c.put(f"/api/admin/swarm/goals/{g['id']}", json={"title": g["title"], "model": {"provider": "ollama", "model": "qwen3:14b"}})
        ui = next(x for x in g["steps"] if x["title"] == "Build UI")
        c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{ui['id']}/run")
        for _ in range(100):
            st = next(x for x in c.get("/api/admin/swarm").json()["goals"][0]["steps"] if x["id"] == ui["id"])
            if st["status"] not in ("queued", "running"):
                break
            _t.sleep(0.03)
    assert st["status"] == "done" and seen == ["qwen3:14b"] and "built" in st["output"]
    assert st["activity"]["model"].startswith("qwen3:14b")
    from app.routers.swarm import runner
    commit = next(x for x in g["steps"] if x["title"] == "Commit")
    board_g = c.app.state.swarm["goals"][0]
    assert runner(c.app, board_g, commit) is None                        # Commit goes to Hermes


def test_swarm_keeps_the_whole_of_a_long_result_for_preview(tmp_path):
    import time as _t
    page = "```html\n<!doctype html><html><body><h1>Primer</h1>" + ("<p>x</p>" * 9000) + "</body></html>\n```\nCOMMIT: abc1234"
    fake = FakeOllama(chunks({"content": page}))
    c = make(tmp_path, fake)
    login(c)
    with c:
        g = c.get("/api/admin/swarm").json()["goals"][0]
        st = next(x for x in g["steps"] if x["title"] == "Build UI")
        c.post(f"/api/admin/swarm/goals/{g['id']}/steps/{st['id']}/run")
        for _ in range(100):
            st = next(x for x in c.get("/api/admin/swarm").json()["goals"][0]["steps"] if x["id"] == st["id"])
            if st["status"] not in ("queued", "running"):
                break
            _t.sleep(0.03)
    assert st["status"] == "done" and st["outputSize"] == len(page) and len(st["output"]) < 40_500
    assert st["output"].startswith("```html") and "characters not shown here" in st["output"] and st["facts"]["commit"] == "abc1234"
    full = c.get(f"/api/admin/swarm/goals/{g['id']}/steps/{st['id']}/output").json()["text"]
    assert full == page
    run = c.get("/api/admin/swarm/runs").json()["runs"][0]
    assert c.get(f"/api/admin/swarm/runs/{run['id']}").json()["output"] == page
