"""Eval on the Plugins page: ask an agent a test prompt, then let a second model judge the reply (LLM-as-a-judge).

Each agent has a default test: a prompt (what to ask it) and criteria (what a good answer does). A plugin can give
its own in public_info["eval"] = {"prompt": …, "criteria": …}; otherwise the first of its quick replies is asked and
the criteria are generic. The admin can change and save both, or go back to the default.

A run asks the agent exactly as its own chat would (the same model, instructions and tools, as the admin), in a
throwaway conversation, then the "Eval judge" model (chosen on Model & tools) scores the reply from 1 to 5 against
the criteria. Runs take as long as a chat reply, so they run in the background and the page polls for the result.
The last few results per agent are kept.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from .. import llm, security
from ..auth import require_admin
from ..db import new_id
from ..deps import get_site

router = APIRouter(prefix="/api/admin/evals", dependencies=[Depends(require_admin)])
JUDGE = "judge"
KEEP = 5
GENERIC_CRITERIA = (
    "1. It answers the question that was asked, and uses the agent's own tools or data where the question needs them.\n"
    "2. It doesn't invent facts, numbers or names: anything it can't know, it says so.\n"
    "3. It's clear, short and friendly for someone who isn't technical, with no internal tool names or errors shown.\n"
    "4. If something is missing (e.g. an account isn't connected), it says what to do next.")
JUDGE_SYSTEM = """You are a strict evaluator of an AI agent's reply (LLM-as-a-judge). Given the agent's job, the
question it was asked, what it did (tool steps) and its reply, score the reply against the criteria. Be fair but
critical: a reply that sounds good but invents data or ignores the question fails. Answer with JSON only:
{"score": 1-5, "pass": true|false, "summary": "one or two sentences", "checks": [{"criterion": "short name",
"ok": true|false, "note": "why"}]}. pass is true only when the score is 4 or 5."""


def register(app: FastAPI) -> None:
    s = app.state.settings
    # A strong model from another lab than the agents' local Qwen: judges are biased towards their own family.
    # Claude Sonnet 5.5 costs about 1p per eval; change it on Model & tools.
    default = ({"provider": "openrouter", "model": "anthropic/claude-sonnet-5.5"} if s.openrouter_api_key
               else {"provider": "ollama", "model": getattr(s, "direct_model", "") or "qwen3:8b"})
    llm.register(app, JUDGE, name="Eval judge", uses="Scores agents' replies on the Plugins page (LLM-as-a-judge)",
                 default=default)


def _plugin(app: FastAPI, name: str):
    p = app.state.plugins.get(name)
    if not p:
        raise HTTPException(404, f"{name} isn't running, so it can't be evaluated.")
    return p


def defaults(app: FastAPI, name: str) -> dict[str, str]:
    p = _plugin(app, name)
    info = p.public_info or {}
    own = info.get("eval") if isinstance(info.get("eval"), dict) else {}
    agent = info.get("agentName") or name.title()
    prompt = own.get("prompt") or next(iter(info.get("quickReplies") or []), "") or \
        f"What can you do for me, {agent}? Show one example with my real data."
    return {"prompt": str(prompt), "criteria": str(own.get("criteria") or GENERIC_CRITERIA)}


def current(app: FastAPI, name: str) -> dict[str, Any]:
    base = defaults(app, name)
    saved = app.state.db.get_setting(f"evals.{name}") or {}
    p = _plugin(app, name)
    return {"plugin": name, "agent": (p.public_info or {}).get("agentName") or name.title(),
            "prompt": saved.get("prompt") or base["prompt"], "criteria": saved.get("criteria") or base["criteria"],
            "custom": bool(saved), "defaults": base, "judge": llm.label(llm.choice(app, JUDGE)),
            "results": app.state.db.get_setting(f"evals.results.{name}") or [],
            "running": next((r for r in getattr(app.state, "eval_runs", {}).values()
                             if r["plugin"] == name and r["status"] == "running"), None)}


@router.get("/{name}")
def get_eval(name: str, request: Request):
    return current(request.app, name)


class EvalIn(BaseModel):
    prompt: str = Field(min_length=3, max_length=4000)
    criteria: str = Field(min_length=3, max_length=4000)


@router.put("/{name}")
def save_eval(name: str, body: EvalIn, request: Request):
    _plugin(request.app, name)
    request.app.state.db.set_setting(f"evals.{name}", {"prompt": body.prompt.strip(), "criteria": body.criteria.strip()})
    request.app.state.db.audit(request.session.get("user", {}).get("username", "admin"), "evals.save", name)
    return current(request.app, name)


@router.delete("/{name}")
def reset_eval(name: str, request: Request):
    _plugin(request.app, name)
    request.app.state.db.execute("DELETE FROM settings WHERE key = ?", (f"evals.{name}",))
    request.app.state.db.audit(request.session.get("user", {}).get("username", "admin"), "evals.reset", name)
    return current(request.app, name)


class RunIn(BaseModel):
    prompt: str | None = Field(default=None, max_length=4000)
    criteria: str | None = Field(default=None, max_length=4000)


@router.post("/{name}/run")
async def run_eval(name: str, body: RunIn, request: Request):
    app = request.app
    cur = current(app, name)
    if cur["running"]:
        raise HTTPException(409, "An eval of this agent is already running.")
    prompt = (body.prompt or cur["prompt"]).strip()
    criteria = (body.criteria or cur["criteria"]).strip()
    run = {"id": new_id()[:12], "plugin": name, "status": "running", "step": "Asking the agent…", "startedAt": time.time(),
           "prompt": prompt, "criteria": criteria}
    if not hasattr(app.state, "eval_runs"):
        app.state.eval_runs = {}
    app.state.eval_runs[run["id"]] = run
    caller = security.caller_of(request)
    app.state.db.audit(caller.get("email") or "admin", "evals.run", name)
    task = asyncio.get_running_loop().create_task(_run(app, run, caller))
    run["_task"] = task
    return _public(run)


@router.get("/runs/{rid}")
def run_status(rid: str, request: Request):
    run = getattr(request.app.state, "eval_runs", {}).get(rid)
    if not run:
        raise HTTPException(404, "No such eval run")
    return _public(run)


def _public(run: dict) -> dict:
    return {k: v for k, v in run.items() if not k.startswith("_")}


async def ask_agent(app: FastAPI, name: str, prompt: str, caller: dict) -> tuple[str, list[str], str | None]:
    """The agent's reply to `prompt` in a throwaway conversation, as its own chat would answer it."""
    from .chat import agent_of_app
    site = get_site(app.state.db)
    focus = agent_of_app(app, name)
    context: dict[str, Any] = {"assistant": {**site.get("assistant", {}), "name": focus["name"]},
                               "business": site.get("business", {}), "agentHints": [focus["hint"]], "focus": focus}
    turns = app.state.active_turns
    turn = "eval-" + new_id()[:8]
    turns[turn] = caller
    reply, steps, error = [], [], None
    try:
        async for ev in app.state.agent.stream(f"eval-{new_id()[:12]}", prompt, learn=False, context=context):
            if ev["type"] == "delta":
                reply.append(ev["text"])
            elif ev["type"] == "progress":
                if not steps or steps[-1] != ev["label"]:
                    steps.append(ev["label"])
            elif ev["type"] == "error":
                error = ev.get("message") or "error"
            elif ev["type"] == "approval":
                steps.append(f"Asked for approval: {ev.get('prompt', '')[:120]}")
    finally:
        turns.pop(turn, None)
    secrets = security.known_secrets(app)
    return security.redact("".join(reply).strip(), secrets), steps, error


async def judge(app: FastAPI, name: str, prompt: str, criteria: str, reply: str, steps: list[str],
                error: str | None) -> dict[str, Any]:
    p = _plugin(app, name)
    info = p.public_info or {}
    user = (f"Agent: {info.get('agentName') or name} — {info.get('assistantHint') or ''}\n\n"
            f"Question asked:\n{prompt}\n\nWhat it did: {'; '.join(steps) or 'no tool steps shown'}\n"
            + (f"Error: {error}\n" if error else "") + f"\nReply:\n{reply or '(no reply)'}\n\nCriteria:\n{criteria}")
    raw = await llm.complete(app, JUDGE, JUDGE_SYSTEM, user, 1200, json_mode=True, task=f"eval {name}")
    try:
        start, end = raw.find("{"), raw.rfind("}")
        data = json.loads(raw[start:end + 1])
    except ValueError:
        raise llm.LlmError(f"The judge didn't answer in JSON: {raw[:200]}") from None
    score = max(1, min(5, int(data.get("score") or 1)))
    checks = [{"criterion": str(c.get("criterion", ""))[:120], "ok": bool(c.get("ok")), "note": str(c.get("note", ""))[:400]}
              for c in data.get("checks") or [] if isinstance(c, dict)]
    return {"score": score, "pass": score >= 4, "summary": str(data.get("summary", ""))[:600], "checks": checks[:10]}


async def _run(app: FastAPI, run: dict, caller: dict) -> None:
    name = run["plugin"]
    try:
        started = time.monotonic()
        reply, steps, error = await asyncio.wait_for(ask_agent(app, name, run["prompt"], caller),
                                                     timeout=app.state.settings.hermes_timeout_s + 60)
        run.update(reply=reply, steps=steps, agentError=error, agentMs=round((time.monotonic() - started) * 1000),
                   step="The judge is scoring the reply…")
        verdict = await judge(app, name, run["prompt"], run["criteria"], reply, steps, error)
        run.update(status="done", **verdict, judge=llm.label(llm.choice(app, JUDGE)))
    except asyncio.TimeoutError:
        run.update(status="failed", error="The agent didn't answer in time.")
    except Exception as e:  # noqa: BLE001 - show why on the page
        run.update(status="failed", error=f"{e.__class__.__name__}: {e}"[:500])
    run["finishedAt"] = time.time()
    run.pop("step", None)
    kept = [_public(run)] + (app.state.db.get_setting(f"evals.results.{name}") or [])
    app.state.db.set_setting(f"evals.results.{name}", kept[:KEEP])
    app.state.db.audit("admin", "evals.result", name, status=run["status"], score=run.get("score"))
