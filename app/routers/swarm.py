"""Swarm: many agents working in parallel, on a board like Jira's.

Each row of the board is a goal ("HL7 v2 practice quiz"). Its first tile is the Main goal (title, description, prompt
and linked resources); the tiles to the right are steps ("Research", "Build UI", "Preview and LLM as a judge"…),
each done by one agent. A step's agent gets the goal, the results of the steps before it and the step's own task.

Steps run in the background, so one person can have many agents working at once (SWARM_MAX_PARALLEL, default 8;
more wait in a queue). A step ends as:
  done      finished
  review    finished, but waits for you: "Check it before it's done" is on, or the judge scored it below 4
  approval  the agent wants to do something that needs your OK (e.g. run a command); approve or decline
  failed    an error, or it ran out of time
  stopped   you stopped it, or the server restarted while it ran
"Run goal" runs the steps in order and goes on by itself after each step that's done; it pauses at a step that
waits for you, and goes on once you accept or approve it.

The board is saved in settings["swarm.board"]. Runs ask the agents as the admin, like their own chat would (same
model, instructions and tools), and every run is in Agent logs.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

import httpx
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from .. import llm, security
from ..auth import require_admin
from ..db import new_id
from ..deps import get_site

router = APIRouter(prefix="/api/admin/swarm", dependencies=[Depends(require_admin)])
KEY = "swarm.board"
HELPER = "swarm-helper"
BUSY = ("queued", "running")
LABEL_END = {"done": "done", "review": "finished, waiting for your check", "approval": "waiting for your OK",
             "failed": "failed", "stopped": "stopped"}
WAITING = ("review", "approval")
OUTPUT_MAX = 40_000      # characters of a step's result on the board (the whole result is kept apart, up to FULL_MAX)
FULL_MAX = 2_000_000


def _short(text: str) -> str:
    """The board shows the start and the end of a long result; the whole of it is at …/output."""
    if len(text) <= OUTPUT_MAX:
        return text
    return (text[:20_000] + f"\n\n…({len(text) - 38_000:,} characters not shown here: open the whole result)…\n\n"
            + text[-18_000:])
CONTEXT_MAX = 4_000      # characters of each earlier step's result given to the next steps

OLD_COMMIT = ("Commit the work from the earlier steps to git: make a branch named after the goal, add the files, commit "
              "with a clear message and open a pull request. Don't merge it. Reply with the branch, the files changed and "
              "the pull request link.")
OLD_DEPLOY = ("Deploy the committed version to the preview (staging) environment, not production. Check it loads, then "
              "reply with its address, what was deployed (branch and commit) and how to roll it back.")
# The person approves these steps, so they must see exactly what was done: the board reads these lines.
COMMIT_FACTS = ("\n\nEnd your reply with exactly these lines (the board shows them to the person who approves):\n"
                "REPO: <owner/name>\nBRANCH: <branch name>\nCOMMIT: <commit id>\nPULL REQUEST: <link>\n"
                "FILES:\n- <each file changed>")
DEPLOY_FACTS = ("\n\nEnd your reply with exactly these lines (the board shows them to the person who approves):\n"
                "ENVIRONMENT: <e.g. staging>\nURL: <address>\nBRANCH: <branch>\nCOMMIT: <commit id>\n"
                "ROLLBACK: <how to undo it>")
COMMIT_TASK = ("Commit the work from the earlier steps to the repository and branch under “Where the code goes” "
               "(create the repository first if it doesn't exist and that section says so). Commit with a clear "
               "message, push the branch and open a pull request into main. Don't merge it.")
PROTECTED_REPOS = {"agent-ui", "agent-api", "inagentic-server"}   # the board's own code: builds never go there
TEMPLATES: list[dict[str, Any]] = [
    {"title": "Research", "kind": "agent", "prompt": (
        "Research what this goal needs: who it's for, good existing examples, the facts it must get right, risks "
        "and constraints. End with a short brief and the open questions.")},
    {"title": "Build Database Schema", "kind": "agent", "prompt": (
        "Design the database schema the goal needs: tables, fields, types, keys and a few example rows. Give it "
        "as SQL, then explain each table in one line.")},
    {"title": "Build UI", "kind": "agent", "prompt": (
        "Build the user interface as one self-contained HTML page (inline CSS and JavaScript, no external files) "
        "that works on a phone. Use the earlier steps' results. Give the whole page in one ```html block.")},
    {"title": "Preview and LLM as a judge", "kind": "judge", "prompt": (
        "Compare the latest result with the main goal: does it do everything the goal asks, correctly, for the "
        "people it's for?")},
    {"title": "Success metrics", "kind": "agent", "prompt": (
        "Define 3 to 5 success metrics for this goal: what to measure, how, and the target. Say which ones the "
        "current result already meets and what to do about the rest.")},
    {"title": "Outline", "kind": "agent", "prompt": (
        "Write an outline: the structure, the main points or scenes in order, and the tone. Keep it to one page.")},
    {"title": "Write draft", "kind": "agent", "prompt": "Write the full first draft from the outline and the goal."},
    {"title": "Review and improve", "kind": "agent", "prompt": (
        "Review the latest result against the goal. List what's weak, then give the improved version in full.")},
    {"title": "Commit", "kind": "agent", "review": True, "prompt": COMMIT_TASK + COMMIT_FACTS},
    {"title": "Deploy", "kind": "agent", "review": True, "prompt": OLD_DEPLOY + DEPLOY_FACTS},
]
SEEDS: list[dict[str, Any]] = [
    {"title": "HL7 v2 Practise quiz",
     "description": "A practice quiz that helps integration engineers learn HL7 v2 messages: segments, fields and "
                    "the common message types (ADT, ORM, ORU).",
     "prompt": "Create an interactive HL7 v2 practice quiz with 20 multiple-choice questions, from easy to hard. "
               "Each question shows a short sample message where it helps, four answers, and after answering an "
               "explanation of why. Show the score at the end and which topics to revise. Facts must match HL7 "
               "v2.5.1.",
     "resources": ["https://www.hl7.org/implement/standards/product_brief.cfm?product_id=144"],
     "steps": ["Research", "Build Database Schema", "Build UI", "Preview and LLM as a judge", "Commit", "Deploy",
               "Success metrics"]},
    {"title": "Chapter of story with AI endings",
     "description": "One chapter of a short story for adults, where the reader picks one of three endings written "
                    "by AI.",
     "prompt": "Write chapter one of a short story (about 1,500 words) about a nurse who finds a mistake in a "
               "hospital's new AI system the night before it goes live. Then write three different endings "
               "(about 300 words each): hopeful, bittersweet and a twist. Keep the same voice throughout.",
     "resources": [],
     "steps": ["Outline", "Write draft", "Review and improve", "Preview and LLM as a judge"]},
]
RUNS_TABLE = """CREATE TABLE IF NOT EXISTS swarm_runs (
    id TEXT PRIMARY KEY, ts REAL NOT NULL, goal_id TEXT NOT NULL, goal TEXT NOT NULL, step_id TEXT NOT NULL,
    step TEXT NOT NULL, kind TEXT NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL, iteration INTEGER NOT NULL,
    run INTEGER NOT NULL, status TEXT NOT NULL, seconds REAL NOT NULL, output_chars INTEGER NOT NULL,
    score INTEGER, feedback TEXT NOT NULL, error TEXT, output TEXT NOT NULL
)"""
RUN_COLUMNS = (("tokens_in", "INTEGER"), ("tokens_out", "INTEGER"), ("cost", "REAL"), ("cost_estimated", "INTEGER"))
JUDGE_SYSTEM = """You are a strict reviewer (LLM-as-a-judge). Compare the work done so far with the main goal it was
made for. Be fair but critical: work that looks good but misses what the goal asks, or gets facts wrong, fails.
Answer with JSON only: {"score": 1-5, "pass": true|false, "summary": "two or three sentences",
"checks": [{"criterion": "short name", "ok": true|false, "note": "why", "fix": "for a failed check: exactly what to
change, as an instruction to the agent who made it"}]}. pass is true only when the score is 4 or 5. Give 3 to 8 checks."""
HELPER_SYSTEM = """You help someone write a clear, detailed prompt for a team of AI agents that will work on their goal
step by step (research, build, review). Rewrite their goal as one prompt that says: what to make, who it's for, what
must be in it, what good looks like (how to tell it's done), constraints (length, format, standards, tone), and what
to avoid. Use the linked resources where given. Keep what they said; add sensible detail where it's missing, and
mark guesses they should check with [check]. Answer with the prompt only, no preamble, under 250 words."""


def register(app: FastAPI) -> None:
    s = app.state.settings
    default = ({"provider": "openrouter", "model": "anthropic/claude-haiku-5.5"} if s.openrouter_api_key
               else {"provider": "ollama", "model": getattr(s, "direct_model", "") or "qwen3:8b"})
    llm.register(app, HELPER, name="Swarm prompt helper", uses="Helps write a goal's prompt on the Swarm board",
                 default=default)
    from . import swarm_git
    swarm_git.register(app)               # GitHub tools that use each goal's own token (never shown to the model)
    app.state.db.execute(RUNS_TABLE)
    app.state.db.execute("CREATE INDEX IF NOT EXISTS ix_swarm_runs_ts ON swarm_runs(ts)")
    have = {r["name"] for r in app.state.db.all("PRAGMA table_info(swarm_runs)")}
    for name, decl in RUN_COLUMNS:                 # added after the first release
        if name not in have:
            app.state.db.execute(f"ALTER TABLE swarm_runs ADD COLUMN {name} {decl}")


# -- the board --------------------------------------------------------------------------------------------------
def _step(t: dict[str, Any] | str) -> dict[str, Any]:
    t = next((x for x in TEMPLATES if x["title"] == t), {"title": t, "prompt": "", "kind": "agent"}) \
        if isinstance(t, str) else t
    return {"id": new_id()[:10], "title": t["title"], "prompt": t.get("prompt", ""), "agent": t.get("agent", ""),
            "kind": t.get("kind", "agent"), "review": bool(t.get("review", False)), "status": "idle", "output": "",
            "progress": [], "error": None, "approval": None, "verdict": None, "feedback": "", "runs": 0,
            "startedAt": None, "finishedAt": None, "log": [], "activity": None, "facts": {}}


def slug(title: str, lower: bool = False) -> str:
    """“HL7 v2 Practise quiz” → HL7-v2-Practise-quiz (a repository name), or hl7-v2-practise-quiz."""
    out = re.sub(r"[^A-Za-z0-9._]+", "-", title).strip("-.")[:80] or "swarm-build"
    return out.lower() if lower else out


def default_code(title: str) -> dict[str, Any]:
    """Where a goal's code goes: a new repository of its own (never agent-ui), on a branch for review."""
    return {"owner": "", "repo": slug(title), "branch": f"swarm/{slug(title, True)}", "create": True}


def _goal(g: dict[str, Any], order: int, seed: bool = False) -> dict[str, Any]:
    return {"id": new_id()[:10], "title": g["title"], "description": g.get("description", ""),
            "code": dict(g.get("code") or default_code(g["title"])),
            "model": dict(g.get("model") or {"provider": "", "model": ""}),
            "prompt": g.get("prompt", ""), "resources": list(g.get("resources") or []), "archived": False,
            "order": order, "seed": seed, "auto": False, "until": None, "iteration": 1, "createdAt": time.time(),
            "steps": [_step(t) for t in g.get("steps") or []]}


def board(app: FastAPI) -> dict[str, Any]:
    b = getattr(app.state, "swarm", None)
    if b is not None:
        return b
    b = app.state.db.get_setting(KEY) or {"goals": []}
    if not b.get("seeded"):
        b["goals"] = [_goal(g, i, seed=True) for i, g in enumerate(SEEDS)] + b.get("goals", [])
        b["seeded"] = True
    if b.get("version", 1) < 2:              # v2: Commit and Deploy after the judge on the HL7 starter goal
        for g in b["goals"]:
            titles = [x["title"] for x in g["steps"]]
            if g.get("seed") and g["title"] == SEEDS[0]["title"] and "Commit" not in titles:
                at = titles.index("Preview and LLM as a judge") + 1 if "Preview and LLM as a judge" in titles else len(titles)
                g["steps"][at:at] = [_step("Commit"), _step("Deploy")]
        b["version"] = 2
    if b["version"] < 3:                     # v3: Commit and Deploy say exactly what they did (branch, PR, files…)
        for g in b["goals"]:
            for st in g["steps"]:
                if st["prompt"] in (OLD_COMMIT, OLD_DEPLOY):
                    st["prompt"] += COMMIT_FACTS if st["prompt"] == OLD_COMMIT else DEPLOY_FACTS
        b["version"] = 3
    if b["version"] < 4:                     # v4: each goal has its own repository; Commit uses it
        for g in b["goals"]:
            g.setdefault("code", default_code(g["title"]))
            for st in g["steps"]:
                if st["prompt"] == OLD_COMMIT + COMMIT_FACTS:
                    st["prompt"] = COMMIT_TASK + COMMIT_FACTS
        b["version"] = 4
    for g in b["goals"]:                     # nothing runs after a restart
        g["auto"], g["until"] = False, None
        for st in g["steps"]:
            if "facts" not in st and st.get("kind") == "agent":     # steps that ended before the board read facts
                st["facts"] = facts(st.get("output", ""))
            if st["status"] in BUSY:
                st.update(status="stopped", error="Stopped: the server restarted while it ran.")
    app.state.swarm = b
    app.state.swarm_tasks = {}
    _save(app)
    return b


def _save(app: FastAPI) -> None:
    app.state.db.set_setting(KEY, app.state.swarm)


def _find(app: FastAPI, gid: str, sid: str | None = None) -> tuple[dict, dict | None]:
    g = next((x for x in board(app)["goals"] if x["id"] == gid), None)
    if not g:
        raise HTTPException(404, "No such goal")
    if sid is None:
        return g, None
    st = next((x for x in g["steps"] if x["id"] == sid), None)
    if not st:
        raise HTTPException(404, "No such step")
    return g, st


def agents(app: FastAPI) -> list[dict[str, str]]:
    site = get_site(app.state.db)
    out = [{"id": "", "name": site.get("assistant", {}).get("name") or "Assistant",
            "hint": "The main assistant: it can use every agent's tools."}]
    for p in app.state.plugins.values():
        info = p.public_info or {}
        if info.get("agentName"):
            out.append({"id": p.name, "name": info["agentName"], "hint": info.get("assistantHint", "")})
    return out


def view(app: FastAPI) -> dict[str, Any]:
    b = board(app)
    goals = sorted(b["goals"], key=lambda g: g["order"])
    steps = [st for g in goals if not g["archived"] for st in g["steps"]]
    count = {k: sum(st["status"] in v for st in steps)
             for k, v in (("running", ("running",)), ("queued", ("queued",)), ("waiting", WAITING),
                          ("done", ("done",)), ("failed", ("failed",)))}
    spent = {r["goal_id"]: (r["cost"], bool(r["est"])) for r in app.state.db.all(
        "SELECT goal_id, SUM(cost) AS cost, MAX(cost_estimated) AS est FROM swarm_runs GROUP BY goal_id")}
    for g in goals:          # what the goal's runs have cost so far, plus any step running now
        done, est = spent.get(g["id"], (None, False))
        live = [st["activity"] for st in g["steps"] if st["status"] in BUSY and (st.get("activity") or {}).get("cost") is not None]
        g["spent"] = {"cost": round((done or 0) + sum(a["cost"] for a in live), 5) if done is not None or live else None,
                      "estimated": est or any(a.get("costEstimated") for a in live)}
    count["cost"] = round(sum(g["spent"]["cost"] or 0 for g in goals if not g["archived"]), 5)
    keys = _keys(app)
    logins = app.state.db.get_setting("swarm.ghlogins") or {}
    for g in goals:          # what each goal runs on (model and key), shown on its tile
        m = model_for(app, g)
        gh = keys.get(f"gh:{g['id']}")
        g["uses"] = {"model": m, "label": llm.label(m) if m.get("provider") else "Hermes' own model",
                     "key": "goal" if keys.get(g["id"]) else None, "keyHint": _hint(keys[g["id"]]) if keys.get(g["id"]) else "",
                     "github": {"login": logins.get(g["id"], ""), "hint": _hint(gh)} if gh else None}
    return {"goals": [g for g in goals if not g["archived"]], "archived": [g for g in goals if g["archived"]],
            "agents": agents(app), "templates": TEMPLATES, "counts": count,
            "github": {"owner": settings(app)["owner"], "agent": settings(app)["agent"],
                       "protected": sorted(PROTECTED_REPOS)},
            "settings": _settings_view(app),
            "maxParallel": app.state.settings.swarm_max_parallel}


def _who(request: Request) -> str:
    return (request.session.get("user") or {}).get("username", "admin")


@router.get("/runs")
async def runs(request: Request, goal: str = "", limit: int = 100):
    """The run log: every step run, newest first, and how each model did (runs, finished, time, judge score)."""
    db = request.app.state.db
    where, args = ("WHERE goal_id = ?", (goal,)) if goal else ("", ())
    rows = db.all(f"SELECT id, ts, goal_id, goal, step, kind, agent, model, iteration, run, status, seconds, "
                  f"output_chars, score, feedback, error, tokens_in, tokens_out, cost, cost_estimated "
                  f"FROM swarm_runs {where} ORDER BY ts DESC LIMIT ?",
                  (*args, max(1, min(limit, 500))))
    models = db.all(f"SELECT model, kind, COUNT(*) AS runs, SUM(status IN ('done','review')) AS finished, "
                    f"SUM(status = 'failed') AS failed, AVG(seconds) AS avg_seconds, AVG(score) AS avg_score, "
                    f"AVG(output_chars) AS avg_chars, SUM(cost) AS total_cost, SUM(tokens_in) AS tokens_in, "
                    f"SUM(tokens_out) AS tokens_out, MAX(cost_estimated) AS cost_estimated "
                    f"FROM swarm_runs {where} GROUP BY model, kind ORDER BY runs DESC", args)
    for m in models:
        m["avg_seconds"] = round(m["avg_seconds"] or 0, 1)
        m["avg_score"] = round(m["avg_score"], 2) if m["avg_score"] is not None else None
        m["avg_chars"] = round(m["avg_chars"] or 0)
        m["total_cost"] = round(m["total_cost"], 5) if m["total_cost"] is not None else None
    total = db.one(f"SELECT SUM(cost) AS cost, MAX(cost_estimated) AS est FROM swarm_runs {where}", args) or {}
    return {"runs": rows, "models": models, "totalCost": total.get("cost"), "totalEstimated": bool(total.get("est"))}


@router.get("/runs/{rid}")
async def run_detail(rid: str, request: Request):
    row = request.app.state.db.one("SELECT * FROM swarm_runs WHERE id = ?", (rid,))
    if not row:
        raise HTTPException(404, "No such run")
    return row


# -- board settings: default model, OpenRouter key, GitHub ------------------------------------------------------
SETTINGS_KEY = "swarm.settings"
# One-click models on each goal (OpenRouter ids, December 2026). Change them to the models you like.
CLOUD_PRESETS = [
    ("claude", "Claude Sonnet 5.5", "Claude", "anthropic/claude-sonnet-5.5",
     "Anthropic's all-rounder, strong at building apps; US$2 in / US$10 out per million tokens"),
    ("openai", "OpenAI GPT-6.1 Terra", "GPT-6.1", "openai/gpt-6.1-terra",
     "OpenAI's mid-tier model for everyday coding and writing; US$1 in / US$5 out per million tokens"),
    ("google", "Google Gemini 4 Argon", "Gemini 4", "google/gemini-4-argon",
     "Google's flagship reasoning model for software engineering; US$4 in / US$20 out per million tokens"),
    ("kimi", "Kimi K3.1 Pro", "Kimi", "moonshotai/kimi-k3.1-pro",
     "Moonshot AI's flagship, built for long coding tasks; US$0.30 in / US$8 out per million tokens"),
]
KEYS = "swarm.keys"                     # encrypted OpenRouter keys: "_board" and one per goal id (never sent back)
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@-]{1,160}$")


def settings(app: FastAPI) -> dict[str, Any]:
    s = app.state.db.get_setting(SETTINGS_KEY) or {}
    return {"provider": s.get("provider", ""), "model": s.get("model", ""),
            "owner": s.get("owner", app.state.settings.swarm_github_owner),
            "agent": s.get("agent", app.state.settings.swarm_github_agent)}


def _keys(app: FastAPI) -> dict[str, str]:
    from .. import options
    f = options._fernet(app.state.settings.secret_key)
    out = {}
    for k, enc in (app.state.db.get_setting(KEYS) or {}).items():
        try:
            out[k] = f.decrypt(enc.encode()).decode()
        except Exception:  # noqa: BLE001 — SECRET_KEY changed: the key is gone, ask for it again
            pass
    return out


def _save_key(app: FastAPI, who: str, key: str | None) -> None:
    from .. import options
    stored = app.state.db.get_setting(KEYS) or {}
    if key:
        stored[who] = options._fernet(app.state.settings.secret_key).encrypt(key.encode()).decode()
    else:
        stored.pop(who, None)
    app.state.db.set_setting(KEYS, stored)
    app.state.extra_secrets = list({*getattr(app.state, "extra_secrets", []), *(_keys(app).values())})  # redacted too


def _hint(key: str) -> str:
    return f"…{key[-4:]}" if len(key) > 8 else "set"


def key_for(app: FastAPI, g: dict) -> tuple[str, str]:
    """The OpenRouter key a goal's runs use, and where it comes from: goal / board / server / none."""
    keys = _keys(app)
    if keys.get(g["id"]):
        return keys[g["id"]], "goal"
    if keys.get("_board"):
        return keys["_board"], "board"
    if app.state.settings.openrouter_api_key:
        return app.state.settings.openrouter_api_key, "server"
    return "", "none"


SHIP = re.compile(r"commit|deploy|push|release|merge", re.I)
PAGE_STEP = re.compile(r"\b(build|ui|page|site|website|front.?end|html|app|improve|fix)\b", re.I)


def runner(app: FastAPI, g: dict, st: dict):
    """Who runs a step with a chosen model. Direct mode: the usual agent. Hermes mode: a direct agent for build
    steps (Hermes keeps its own model), but Commit/Deploy stay on Hermes: they need its terminal and git.
    None: the usual agent with its usual model."""
    s = app.state.settings
    m = model_for(app, g)
    if m["from"] not in ("goal", "board"):
        return None
    if s.hermes_mode == "direct":
        return app.state.agent
    if s.hermes_mode == "hermes" and not SHIP.search(st["title"]):
        if getattr(app.state, "swarm_direct", None) is None:
            from ..direct import DirectAgent
            app.state.swarm_direct = DirectAgent(s, app)
        return app.state.swarm_direct
    return None


def model_for(app: FastAPI, g: dict) -> dict[str, str]:
    """The model a goal's agent steps use: the goal's own, else the board's default, else Chat's model."""
    m = g.get("model") or {}
    if m.get("provider") and m.get("model"):
        return {"provider": m["provider"], "model": m["model"], "from": "goal"}
    b = settings(app)
    if b["provider"] and b["model"]:
        return {"provider": b["provider"], "model": b["model"], "from": "board"}
    try:
        c = llm.choice(app, "chat")
        return {**c, "from": "chat"}
    except llm.LlmError:
        return {"provider": "", "model": "", "from": "hermes"}


def _settings_view(app: FastAPI) -> dict[str, Any]:
    keys = _keys(app)
    s = settings(app)
    server = app.state.settings.openrouter_api_key
    try:
        chat = llm.label(llm.choice(app, "chat"))
    except llm.LlmError:
        chat = ""
    cloud = bool(keys.get("_board") or server)
    presets = [   # one click to try a build on each (the goal's tile and the step's "Run with"), in this order
        *({"id": i, "label": label, "short": short, "provider": "openrouter", "model": model, "note": note, "ready": cloud}
          for i, label, short, model, note in CLOUD_PRESETS),
        {"id": "local", "label": f"Ollama: {app.state.settings.direct_model} (local)", "short": "Ollama", "provider": "ollama",
         "model": app.state.settings.direct_model,
         "note": "Free and private: runs in Ollama on this machine, nothing leaves it; slow for big builds",
         "ready": True},
    ]
    mode = app.state.settings.hermes_mode
    return {**s, "chatModel": chat, "canChooseModel": mode in ("direct", "hermes"), "mode": mode, "presets": presets,
            "suggestions": {"ollama": sorted({app.state.settings.direct_model, *llm.SUGGESTIONS["ollama"]}),
                            "openrouter": llm.SUGGESTIONS["openrouter"]},
            "key": {"source": "board" if keys.get("_board") else "server" if server else "none",
                    "hint": _hint(keys.get("_board") or server) if (keys.get("_board") or server) else ""}}


class SettingsIn(BaseModel):
    provider: Literal["", "ollama", "openrouter"] = ""
    model: str = Field(default="", max_length=160)
    owner: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_.-]*$")
    agent: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_.-]*$")


def _check_model(provider: str, model: str) -> None:
    if bool(provider) != bool(model):
        raise HTTPException(400, "Pick both where the model runs and its name, or neither (use the default).")
    if model and not MODEL_RE.fullmatch(model):
        raise HTTPException(400, "That doesn't look like a model name.")


@router.put("/settings")
async def save_settings(body: SettingsIn, request: Request):
    _check_model(body.provider, body.model.strip())
    request.app.state.db.set_setting(SETTINGS_KEY, {**body.model_dump(), "model": body.model.strip()})
    request.app.state.db.audit(_who(request), "swarm.settings", body.model or "default", owner=body.owner)
    return view(request.app)


class KeyIn(BaseModel):
    key: str = Field(default="", max_length=300)      # empty: remove it (fall back to the board's / server's key)
    goal: str | None = Field(default=None, max_length=20)
    test: bool = True


@router.put("/key")
async def save_key(body: KeyIn, request: Request):
    """An OpenRouter key for the Swarm board, or for one goal (e.g. to bill a client's work to their own key).
    Stored encrypted, never shown again (only its last 4 characters)."""
    app = request.app
    who = "_board"
    if body.goal:
        _find(app, body.goal)
        who = body.goal
    key = body.key.strip()
    if key:
        if not re.fullmatch(r"sk-or-[A-Za-z0-9_-]{10,}", key):
            raise HTTPException(400, "An OpenRouter key starts with sk-or- (openrouter.ai → Keys).")
        if body.test:
            from .. import options
            try:
                ok, msg = await options.run_test("openrouter", {"OPENROUTER_API_KEY": key},
                                                 getattr(app.state, "llm_transport", None))
            except Exception as e:  # noqa: BLE001
                ok, msg = False, f"Couldn't reach OpenRouter ({e.__class__.__name__})"
            if not ok:
                raise HTTPException(400, f"That key didn't work: {msg}.")
    _save_key(app, who, key or None)
    app.state.db.audit(_who(request), "swarm.key_set" if key else "swarm.key_removed", who)
    return view(app)


class GithubIn(BaseModel):
    token: str = Field(default="", max_length=300)    # empty: remove it
    goal: str = Field(min_length=1, max_length=20)


@router.put("/github-token")
async def save_github_token(body: GithubIn, request: Request):
    """A goal's own GitHub token: agents read other repositories and push to the goal's repository with it, through
    the swarm_git_* tools. Checked with GitHub, stored encrypted, never shown again."""
    from . import swarm_git
    app = request.app
    g, _ = _find(app, body.goal)
    token = body.token.strip()
    logins = app.state.db.get_setting("swarm.ghlogins") or {}
    if token:
        if not re.fullmatch(r"(gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}", token):
            raise HTTPException(400, "A GitHub token starts with github_pat_ (fine-grained) or ghp_ (classic).")
        try:
            logins[g["id"]] = await swarm_git.whoami(app, token)
        except (swarm_git.GitError, httpx.HTTPError) as e:
            raise HTTPException(400, f"That token didn't work: {e}") from None
    else:
        logins.pop(g["id"], None)
    _save_key(app, f"gh:{g['id']}", token or None)
    app.state.db.set_setting("swarm.ghlogins", logins)
    app.state.db.audit(_who(request), "swarm.github_token_set" if token else "swarm.github_token_removed", g["title"])
    return view(app)


# -- goals ------------------------------------------------------------------------------------------------------
class CodeIn(BaseModel):
    owner: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_.-]*$")
    repo: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    branch: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_./-]+$")
    create: bool = True


class ModelIn(BaseModel):
    provider: Literal["", "ollama", "openrouter"] = ""
    model: str = Field(default="", max_length=160)


class GoalIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    code: CodeIn | None = None
    model: ModelIn | None = None
    description: str = Field(default="", max_length=4000)
    prompt: str = Field(default="", max_length=12000)
    resources: list[str] = Field(default_factory=list, max_length=30)
    steps: list[str] = Field(default_factory=list, max_length=20)


def _clean(body: GoalIn) -> dict[str, Any]:
    out = {"title": body.title.strip(), "description": body.description.strip(), "prompt": body.prompt.strip(),
           "resources": [r.strip()[:500] for r in body.resources if r.strip()]}
    if body.code:
        code = body.code.model_dump()
        if code["repo"].lower() in PROTECTED_REPOS:
            raise HTTPException(400, f"{code['repo']} is this board's own code. Builds go to a repository of their own.")
        if code["branch"] in ("main", "master"):
            raise HTTPException(400, "Use a branch for review, not main: the agent opens a pull request into main.")
        out["code"] = code
    if body.model is not None:
        _check_model(body.model.provider, body.model.model.strip())
        out["model"] = {"provider": body.model.provider, "model": body.model.model.strip()}
    return out


def _next_order(app: FastAPI) -> int:
    return max((g["order"] for g in board(app)["goals"]), default=-1) + 1


@router.get("")
async def get_board(request: Request):
    return view(request.app)


@router.post("/goals")
async def add_goal(body: GoalIn, request: Request):
    app = request.app
    steps = body.steps or ["Research", "Build UI", "Preview and LLM as a judge", "Commit", "Deploy"]
    board(app)["goals"].append(_goal({**_clean(body), "steps": steps}, _next_order(app)))
    _save(app)
    app.state.db.audit(_who(request), "swarm.goal_add", body.title)
    return view(app)


@router.put("/goals/{gid}")
async def edit_goal(gid: str, body: GoalIn, request: Request):
    g, _ = _find(request.app, gid)
    g.update(_clean(body))
    _save(request.app)
    return view(request.app)


@router.post("/goals/{gid}/archive")
async def archive_goal(gid: str, request: Request):
    g, _ = _find(request.app, gid)
    _stop_goal(request.app, g)
    g["archived"] = True
    _save(request.app)
    request.app.state.db.audit(_who(request), "swarm.goal_archive", g["title"])
    return view(request.app)


@router.post("/goals/{gid}/restore")
async def restore_goal(gid: str, request: Request):
    """Back from the archive, under the goals already on the board."""
    g, _ = _find(request.app, gid)
    g.update(archived=False, order=_next_order(request.app))
    _save(request.app)
    return view(request.app)


@router.delete("/goals/{gid}")
async def delete_goal(gid: str, request: Request):
    app = request.app
    g, _ = _find(app, gid)
    if not g["archived"]:
        raise HTTPException(400, "Archive the goal first, then delete it from the archive.")
    board(app)["goals"].remove(g)
    _save(app)
    app.state.db.audit(_who(request), "swarm.goal_delete", g["title"])
    return view(app)


class HelpIn(BaseModel):
    title: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=4000)
    prompt: str = Field(default="", max_length=12000)
    resources: list[str] = Field(default_factory=list, max_length=30)


@router.post("/help")
async def help_prompt(body: HelpIn, request: Request):
    if not (body.title or body.description or body.prompt).strip():
        raise HTTPException(400, "Write a title or a few words about the goal first.")
    user = (f"Goal: {body.title}\nDescription: {body.description or '-'}\nTheir prompt so far: {body.prompt or '-'}\n"
            f"Linked resources: {', '.join(body.resources) or 'none'}")
    try:
        text = await llm.complete(request.app, HELPER, HELPER_SYSTEM, user, 1200, task="swarm prompt")
    except llm.LlmError as e:
        raise HTTPException(502, f"The prompt helper couldn't answer: {e}") from None
    return {"prompt": security.redact(text.strip(), security.known_secrets(request.app)),
            "model": llm.label(llm.choice(request.app, HELPER))}


# -- steps ------------------------------------------------------------------------------------------------------
class StepIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    prompt: str = Field(default="", max_length=12000)
    agent: str = Field(default="", max_length=40)
    kind: Literal["agent", "judge"] = "agent"
    review: bool = False


def _check_agent(app: FastAPI, agent: str) -> None:
    if agent and agent not in {a["id"] for a in agents(app)}:
        raise HTTPException(400, f"There's no agent called {agent}.")


@router.post("/goals/{gid}/steps")
async def add_step(gid: str, body: StepIn, request: Request):
    g, _ = _find(request.app, gid)
    _check_agent(request.app, body.agent)
    if len(g["steps"]) >= 20:
        raise HTTPException(400, "A goal can have up to 20 steps.")
    g["steps"].append(_step(body.model_dump()))
    _save(request.app)
    return view(request.app)


@router.put("/goals/{gid}/steps/{sid}")
async def edit_step(gid: str, sid: str, body: StepIn, request: Request):
    g, st = _find(request.app, gid, sid)
    if st["status"] in BUSY:
        raise HTTPException(409, "Stop the step before changing it.")
    _check_agent(request.app, body.agent)
    st.update(title=body.title.strip(), prompt=body.prompt.strip(), agent=body.agent, kind=body.kind,
              review=body.review)
    _save(request.app)
    return view(request.app)


@router.delete("/goals/{gid}/steps/{sid}")
async def remove_step(gid: str, sid: str, request: Request):
    g, st = _find(request.app, gid, sid)
    _cancel(request.app, st)
    g["steps"].remove(st)
    _save(request.app)
    return view(request.app)


class MoveIn(BaseModel):
    by: Literal[-1, 1]


@router.post("/goals/{gid}/steps/{sid}/move")
async def move_step(gid: str, sid: str, body: MoveIn, request: Request):
    g, st = _find(request.app, gid, sid)
    i = g["steps"].index(st)
    j = max(0, min(len(g["steps"]) - 1, i + body.by))
    g["steps"].insert(j, g["steps"].pop(i))
    _save(request.app)
    return view(request.app)


class RunIn(BaseModel):
    feedback: str = Field(default="", max_length=4000)


@router.post("/goals/{gid}/steps/{sid}/run")
async def run_step(gid: str, sid: str, request: Request, body: RunIn | None = None):
    app = request.app
    g, st = _find(app, gid, sid)
    if st["status"] in BUSY:
        raise HTTPException(409, "That step is already running.")
    st["feedback"] = (body.feedback if body else "").strip()
    _start(app, g, st, security.caller_of(request))
    app.state.db.audit(_who(request), "swarm.step_run", f"{g['title']} · {st['title']}")
    return view(app)


@router.post("/goals/{gid}/steps/{sid}/stop")
async def stop_step(gid: str, sid: str, request: Request):
    g, st = _find(request.app, gid, sid)
    g["auto"] = False
    _cancel(request.app, st)
    _save(request.app)
    return view(request.app)


@router.post("/goals/{gid}/steps/{sid}/reset")
async def reset_step(gid: str, sid: str, request: Request):
    g, st = _find(request.app, gid, sid)
    _cancel(request.app, st)
    st.update(status="idle", output="", progress=[], error=None, approval=None, verdict=None, feedback="",
              startedAt=None, finishedAt=None)
    _save(request.app)
    return view(request.app)


@router.post("/goals/{gid}/steps/{sid}/accept")
async def accept_step(gid: str, sid: str, request: Request):
    """The step waited for review: it's good, mark it done (and go on if the goal is running)."""
    app = request.app
    g, st = _find(app, gid, sid)
    if st["status"] != "review":
        raise HTTPException(409, "That step isn't waiting for a review.")
    st["status"] = "done"
    app.state.db.audit(_who(request), "swarm.step_accept", f"{g['title']} · {st['title']}")
    _after(app, g, st, security.caller_of(request))
    _save(app)
    return view(app)


class ApproveIn(BaseModel):
    approve: bool


@router.post("/goals/{gid}/steps/{sid}/approve")
async def approve_step(gid: str, sid: str, body: ApproveIn, request: Request):
    """The agent asked to do something that needs an OK (like its chat's approval card)."""
    app = request.app
    g, st = _find(app, gid, sid)
    if st["status"] != "approval" or not st.get("approval"):
        raise HTTPException(409, "That step isn't waiting for an approval.")
    ask = st["approval"]
    try:
        result = await app.state.agent.approve(ask["runId"], body.approve)
    except Exception as e:  # noqa: BLE001 — shown on the tile
        raise HTTPException(502, f"The agent couldn't take the answer: {e}") from None
    app.state.db.audit(_who(request), "swarm.step_approve" if body.approve else "swarm.step_decline",
                       f"{g['title']} · {st['title']}", prompt=ask.get("prompt", "")[:200])
    note = result.get("message") or ("Approved." if body.approve else "Declined.")
    st["output"] = (st["output"] + f"\n\n— {'You approved' if body.approve else 'You declined'}: "
                    f"{ask.get('prompt', '')}\n{note}").strip()[-OUTPUT_MAX:]
    st["approval"] = None
    st["finishedAt"] = time.time()
    st["facts"] = facts(st["output"])
    if body.approve:
        st["status"] = "review" if st["review"] else "done"
        _after(app, g, st, security.caller_of(request))
    else:
        g["auto"] = False
        st.update(status="failed", error="You declined what the agent asked to do.")
    _save(app)
    return view(app)


class IterateIn(BaseModel):
    fixes: list[str] = Field(min_length=1, max_length=20)
    target: str | None = Field(default=None, max_length=20)


@router.post("/goals/{gid}/steps/{sid}/iterate")
async def iterate(gid: str, sid: str, body: IterateIn, request: Request):
    """Next iteration from a judge's issues: the chosen step fixes them, the steps after it run again, then the judge
    scores the new work and the goal stops there (so you can check the score before Commit/Deploy)."""
    app = request.app
    g, judge = _find(app, gid, sid)
    if judge["kind"] != "judge":
        raise HTTPException(400, "Only a judge step can start the next iteration.")
    if any(st["status"] in BUSY for st in g["steps"]):
        raise HTTPException(409, "Wait for the running steps, or stop them first.")
    j = g["steps"].index(judge)
    makers = [st for st in g["steps"][:j] if st["kind"] == "agent"]
    if not makers:
        raise HTTPException(400, "There's no step before the judge to fix the work.")
    target = next((st for st in makers if st["id"] == body.target), None) if body.target else makers[-1]
    if target is None:
        raise HTTPException(400, "Pick a step before the judge.")
    fixes = [f.strip()[:600] for f in body.fixes if f.strip()]
    if not fixes:
        raise HTTPException(400, "Pick at least one fix.")
    for st in g["steps"][g["steps"].index(target) + 1:j + 1]:   # these run again after the fix
        st.update(status="idle", error=None, approval=None, progress=[])
    g["iteration"] = g.get("iteration", 1) + 1
    target["feedback"] = "The reviewer (LLM judge) found these issues. Fix all of them, and keep what already works:\n" + \
        "\n".join(f"- {f}" for f in fixes)
    g["auto"], g["until"] = True, judge["id"]
    _start(app, g, target, security.caller_of(request))
    app.state.db.audit(_who(request), "swarm.iterate", f"{g['title']} · {target['title']}", fixes=len(fixes),
                       iteration=g["iteration"])
    return view(app)


class FixIn(BaseModel):
    feedback: str = Field(min_length=3, max_length=4000)
    until: str | None = Field(default=None, max_length=20)     # run the following steps again up to this one


@router.post("/goals/{gid}/steps/{sid}/fix")
async def fix_step(gid: str, sid: str, body: FixIn, request: Request):
    """Fix an issue you found (e.g. in the preview), at any stage: this step runs again with your description of
    the problem. By default the goal stops right after it so you can preview again; with `until`, the steps after
    it (e.g. the judge and Commit) run again too, up to that step."""
    app = request.app
    g, target = _find(app, gid, sid)
    if target["kind"] != "agent":
        raise HTTPException(400, "Pick the step that made the work, not the judge.")
    if any(st["status"] in BUSY for st in g["steps"]):
        raise HTTPException(409, "Wait for the running steps, or stop them first.")
    i = g["steps"].index(target)
    stop = target
    if body.until and body.until != target["id"]:
        stop = next((st for st in g["steps"][i + 1:] if st["id"] == body.until), None)
        if stop is None:
            raise HTTPException(400, "“Up to” must be a step after the one that fixes it.")
        for st in g["steps"][i + 1:g["steps"].index(stop) + 1]:      # these run again after the fix
            st.update(status="idle", error=None, approval=None, progress=[])
    g["iteration"] = g.get("iteration", 1) + 1
    target["feedback"] = ("The person checking the result found this problem. Fix it, check the fix, and keep "
                          "everything else that already works:\n" + body.feedback.strip())
    g["auto"], g["until"] = True, stop["id"]
    _start(app, g, target, security.caller_of(request))
    app.state.db.audit(_who(request), "swarm.fix", f"{g['title']} · {target['title']}", until=stop["title"],
                       iteration=g["iteration"])
    return view(app)


def full_output(app: FastAPI, st: dict) -> str:
    if st["status"] in BUSY or not st["output"]:
        return st["output"]
    return app.state.db.get_setting(f"swarm.out.{st['id']}") or st["output"]


@router.get("/goals/{gid}/steps/{sid}/output")
async def step_output(gid: str, sid: str, request: Request):
    """A step's whole result (the board shows the start and end of long ones), e.g. to preview a big page."""
    _, st = _find(request.app, gid, sid)
    return {"text": full_output(request.app, st)}


@router.get("/goals/{gid}/file")
async def goal_file(gid: str, request: Request, path: str = "index.html", ref: str = ""):
    """A file from the goal's repository and branch, read with the goal's GitHub token (e.g. to preview the page
    the agents committed)."""
    from types import SimpleNamespace
    from . import swarm_git
    app = request.app
    g, _ = _find(app, gid)
    try:
        r = await swarm_git.t_read(SimpleNamespace(request=request), {"goal_id": g["id"], "path": path,
                                                                     **({"ref": ref} if ref else {})})
    except swarm_git.GitError as e:
        raise HTTPException(400, str(e)) from None
    if not r.get("found", True) or ("content" not in r and "entries" not in r):
        raise HTTPException(404, f"{path} isn't in {r.get('repo', 'the repository')} yet.")
    return r


# -- running goals ----------------------------------------------------------------------------------------------
class RunGoalIn(BaseModel):
    # next: from the first step that isn't done (the default) · start: every step again, from the first
    # continue: accept the step that's waiting for a review, then go on
    start: Literal["next", "start", "continue"] = "next"


@router.post("/goals/{gid}/run")
async def run_goal(gid: str, request: Request, body: RunGoalIn | None = None):
    """Run the steps in order; each done step starts the next."""
    app = request.app
    g, _ = _find(app, gid)
    how = body.start if body else "next"
    if not g["steps"]:
        raise HTTPException(400, "Add a step first.")
    if any(st["status"] in BUSY for st in g["steps"]):
        raise HTTPException(409, "This goal is already running.")
    if how == "start":                       # e.g. after changing the goal: every step runs again
        for st in g["steps"]:
            st.update(status="idle", output="", progress=[], error=None, approval=None, verdict=None, facts={},
                      git={}, feedback="")
        g["iteration"] = g.get("iteration", 1) + 1
    nxt = next((st for st in g["steps"] if st["status"] != "done"), None)
    if nxt is None:
        raise HTTPException(409, "Every step is done. Use “Run again from the start”, or reset a step.")
    if nxt["status"] == "review" and how == "continue":
        nxt["status"] = "done"
        app.state.db.audit(_who(request), "swarm.step_accept", f"{g['title']} · {nxt['title']}")
        nxt = next((st for st in g["steps"] if st["status"] != "done"), None)
        if nxt is None:
            _save(app)
            return view(app)
    if nxt["status"] in WAITING:
        raise HTTPException(409, f"“{nxt['title']}” is waiting for you first: open it, or run again from the start.")
    g["auto"], g["until"] = True, None
    _start(app, g, nxt, security.caller_of(request))
    app.state.db.audit(_who(request), "swarm.goal_run", g["title"], start=how)
    return view(app)


@router.post("/goals/{gid}/stop")
async def stop_goal(gid: str, request: Request):
    g, _ = _find(request.app, gid)
    _stop_goal(request.app, g)
    _save(request.app)
    return view(request.app)


@router.post("/run-all")
async def run_all(request: Request):
    """Start every goal on the board that has a step to run (each goal's steps in order, goals in parallel)."""
    app = request.app
    caller, started = security.caller_of(request), 0
    for g in view(app)["goals"]:
        if any(st["status"] in BUSY for st in g["steps"]):
            continue
        nxt = next((st for st in g["steps"] if st["status"] != "done"), None)
        if nxt and nxt["status"] not in WAITING:
            g["auto"], g["until"] = True, None
            _start(app, g, nxt, caller)
            started += 1
    app.state.db.audit(_who(request), "swarm.run_all", str(started))
    return {**view(app), "started": started}


def _stop_goal(app: FastAPI, g: dict) -> None:
    g["auto"], g["until"] = False, None
    for st in g["steps"]:
        _cancel(app, st)


def _cancel(app: FastAPI, st: dict) -> None:
    task = app.state.swarm_tasks.pop(st["id"], None)
    if task and not task.done():
        task.cancel()
    if st["status"] in BUSY:
        st.update(status="stopped", error="You stopped it.", finishedAt=time.time())
        note(st, "You stopped it.")


def _semaphore(app: FastAPI) -> asyncio.Semaphore:
    sem = getattr(app.state, "swarm_sem", None)
    if sem is None:
        sem = app.state.swarm_sem = asyncio.Semaphore(max(1, app.state.settings.swarm_max_parallel))
    return sem


def note(st: dict, text: str) -> None:
    """A line in the step's live log (the Log button on its tile)."""
    st.setdefault("log", []).append({"t": time.time(), "text": text[:300]})
    del st["log"][:-150]


def _activity(st: dict, **kw: Any) -> dict:
    a = st.get("activity") or {}
    a.update(kw, lastAt=time.time())
    st["activity"] = a
    return a


def _mins(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}m {sec % 60}s" if sec >= 60 else f"{sec}s"


FACT_LINES = {"repo": r"repo(?:sitory)?", "branch": r"branch", "commit": r"commit(?: id| sha)?", "pr": r"pull request|pr",
              "environment": r"environment", "url": r"url|address", "rollback": r"roll ?back"}
PR_URL = re.compile(r"https?://[^\s)>\]]*/pull(?:s|-requests)?/\d+", re.I)


def facts(text: str) -> dict[str, Any]:
    """What a Commit/Deploy step says it did — branch, commit, pull request, files, address — for the approval card."""
    out: dict[str, Any] = {}
    clean = re.sub(r"[*_`]", "", text or "")
    for key, label in FACT_LINES.items():
        m = re.search(rf"^[\s>#-]*(?:{label})\s*:\s*(.+?)\s*$", clean, re.I | re.M)
        if m and not re.fullmatch(r"<.*>|n/?a|none|-", m.group(1).strip(), re.I):
            out[key] = m.group(1).strip()[:300]
    if "pr" not in out or not out["pr"].startswith("http"):
        m = PR_URL.search(text or "")
        if m:
            out["pr"] = m.group(0)
    if "branch" not in out:                   # "…on branch `swarm/hl7-quiz`…"
        m = re.search(r"branch\W{0,4}`([^`\s]{2,120})`", text or "", re.I)
        if m:
            out["branch"] = m.group(1)
    m = re.search(r"^[\s#>*-]*files[^:\n]*:\s*\n((?:[ \t]*[-*][^\n]+\n?)+)", clean, re.I | re.M)
    if m:
        out["files"] = [re.sub(r"^[ \t]*[-*]\s*", "", x).strip() for x in m.group(1).splitlines() if x.strip()][:50]
    return out


def _cost_text(a: dict) -> str:
    if a.get("free"):
        return ", free (local model)"
    if a.get("cost") is None:
        return ", cost unknown (no price for this model)"
    return f", {'≈ ' if a.get('costEstimated') else ''}US${a['cost']:.4f}"


def _recost(st: dict) -> None:
    """The step's cost so far: what finished rounds cost (OpenRouter's real cost, or tokens × price), plus an
    estimate for the round in progress (its task and what it has written, at about 4 characters a token)."""
    a = st.get("activity") or {}
    p = a.get("price")
    live = 0.0
    if p is not None and a.get("roundOpen"):
        live = ((a.get("roundPromptChars", 0) // 4) * p[0] +
                ((a.get("chars", 0) - a.get("roundStartChars", 0)) // 4) * p[1]) / 1_000_000
    a["cost"] = None if (p is None and not a.get("costKnown")) else round((a.get("costDone") or 0.0) + live, 6)
    a["free"] = p is not None and list(p) == [0.0, 0.0]
    a["costEstimated"] = not a["free"] and bool(a.get("estimated") or live)


def _start(app: FastAPI, g: dict, st: dict, caller: dict) -> None:
    if st.get("feedback") and st["output"]:      # a re-run with changes: it gets its own last result to change
        if not hasattr(app.state, "swarm_prev"):
            app.state.swarm_prev = {}
        app.state.swarm_prev[st["id"]] = full_output(app, st)
    st.update(status="queued", output="", progress=[], error=None, approval=None, verdict=None,
              startedAt=time.time(), finishedAt=None, log=[], activity=None, facts={}, git={}, outputSize=0)
    app.state.db.execute("DELETE FROM settings WHERE key = ?", (f"swarm.out.{st['id']}",))
    busy = sum(x["status"] == "running" for y in board(app)["goals"] for x in y["steps"])
    note(st, f"Queued (iteration {g.get('iteration', 1)}, run {st.get('runs', 0) + 1})" +
         (f": waiting for a free slot, {busy} of {app.state.settings.swarm_max_parallel} running" if
          busy >= app.state.settings.swarm_max_parallel else ""))
    st["runs"] = st.get("runs", 0) + 1
    _save(app)
    app.state.swarm_tasks[st["id"]] = asyncio.get_running_loop().create_task(_run(app, g, st, caller))


def _after(app: FastAPI, g: dict, st: dict, caller: dict) -> None:
    """A step is done: if the goal is running, start the next step that isn't done."""
    if g.get("until") == st["id"]:          # an iteration ends at its judge, so you can check the new score
        g["auto"], g["until"] = False, None
        return
    if not g["auto"] or st["status"] != "done":
        return
    i = g["steps"].index(st) if st in g["steps"] else len(g["steps"])
    nxt = next((x for x in g["steps"][i + 1:] if x["status"] != "done"), None)
    if nxt is None or nxt["status"] in BUSY or nxt["status"] in WAITING:
        g["auto"] = False
        return
    _start(app, g, nxt, caller)


def brief(g: dict, st: dict, default_owner: str = "", github: bool = False, prev: str = "") -> str:
    """What the step's agent is asked: the goal, what earlier steps made, then its own task."""
    parts = [f"You're one of several AI agents working on a goal, step by step. Your step: “{st['title']}”.",
             f"\n# Main goal: {g['title']}"]
    if g["description"]:
        parts.append(g["description"])
    if g["prompt"]:
        parts.append(f"\n## What the goal asks\n{g['prompt']}")
    if g["resources"]:
        parts.append("\n## Linked resources\n" + "\n".join(f"- {r}" for r in g["resources"]))
    code = g.get("code")
    if code and st["kind"] == "agent":
        code = {**code, "owner": code.get("owner") or ("" if github else default_owner)}
        where = f"{code['owner']}/{code['repo']}" if code["owner"] else f"{code['repo']} (under the GitHub account you're signed in with)"
        parts.append("\n## Where the code goes\n"
                     f"- Repository: {where}" + (" — if it doesn't exist yet, create it as a private repository "
                                                 "with a README on main" if code.get("create") else "") +
                     f"\n- Branch for this work: {code['branch']} (from main), merged only through a reviewed pull request"
                     "\n- Never commit to, push to or change any other repository — in particular not "
                     + ", ".join(sorted(PROTECTED_REPOS)) + ".")
        if github:
            parts.append(f"- This goal has its own GitHub access, held by the board. Use the tools swarm_git_read (read "
                         f"any file or folder, also in other repositories you need to reference), swarm_git_commit and "
                         f"swarm_git_pull_request, always with goal_id \"{g['id']}\". Don't use git or gh in a terminal "
                         "for this goal, and never ask for or show a token.")
    earlier = [x for x in g["steps"][:g["steps"].index(st)] if x["output"] and x["status"] in ("done", "review")]
    if earlier:
        parts.append("\n## Results of the earlier steps")
        for x in earlier:
            out = x["output"] if len(x["output"]) <= CONTEXT_MAX else x["output"][:CONTEXT_MAX] + "\n…(cut)"
            parts.append(f"\n### {x['title']}\n{out}")
    parts.append(f"\n## Your task now: {st['title']}\n{st['prompt'] or st['title']}")
    if st.get("feedback"):
        if prev:
            parts.append("\n## Your last result (change it as asked below; don't start over)\n" + prev[:150_000])
        parts.append(f"\n## Feedback on your last attempt (do this)\n{st['feedback']}")
    if st["kind"] == "agent" and PAGE_STEP.search(st["title"] + " " + (st.get("prompt") or "")) \
            and not SHIP.search(st["title"]):
        parts.append("\nThe person checks your work in a preview, so end your reply with the complete main page "
                     "(index.html, with its CSS and JavaScript inline) in one ```html code block — even if you also "
                     "saved or committed the files. Never shorten it with “…” or “rest unchanged”.")
    parts.append("\nDo the task fully now; don't ask questions back. If something is missing, make a sensible "
                 "choice and say what you assumed.")
    return "\n".join(parts)


async def _ask(app: FastAPI, g: dict, st: dict, caller: dict) -> None:
    from .chat import agent_of_app
    site = get_site(app.state.db)
    context: dict[str, Any] = {"assistant": site.get("assistant", {}), "business": site.get("business", {}),
                               "agentHints": [p.public_info.get("assistantHint", "") for p in app.state.plugins.values()]}
    focus = agent_of_app(app, st["agent"]) if st["agent"] else None
    if focus:
        context.update(assistant={**context["assistant"], "name": focus["name"]}, agentHints=[focus["hint"]],
                       focus=focus)
    agent = runner(app, g, st)
    m = model_for(app, g)
    if m["from"] in ("goal", "board") and agent is not None:
        key, _ = key_for(app, g)
        context["model"] = {"provider": m["provider"], "model": m["model"], "key": key}
    elif m["provider"] == "openrouter" and app.state.settings.hermes_mode == "direct":
        key, source = key_for(app, g)
        if source in ("goal", "board"):
            context["model"] = {"provider": "openrouter", "model": m["model"], "key": key}
    agent = agent or app.state.agent
    context["maxTokens"] = app.state.settings.swarm_max_tokens
    secrets = [*security.known_secrets(app), *_keys(app).values()]
    turn = "swarm-" + new_id()[:8]
    app.state.active_turns[turn] = caller          # tool calls in this run are the admin's (routers/mcp.py)
    reply: list[str] = []
    has_gh = bool(_keys(app).get(f"gh:{g['id']}"))
    prev = getattr(app.state, "swarm_prev", {}).pop(st["id"], "")
    prompt = brief(g, st, settings(app)["owner"], has_gh, prev)
    if has_gh and context.get("focus"):            # an agent's own chat only offers its tools: add the GitHub ones
        context["focus"] = {**context["focus"], "tools": [*context["focus"]["tools"], "swarm_git_read",
                                                          "swarm_git_commit", "swarm_git_pull_request"]}
    note(st, f"Sent the task: {len(prompt):,} characters (about {len(prompt) // 4:,} tokens) with the goal and "
             f"{sum(1 for x in g['steps'][:g['steps'].index(st)] if x['output'])} earlier results")
    started = time.time()
    try:
        async for ev in agent.stream(f"swarm-{st['id']}", prompt, learn=False, context=context):
            if ev["type"] == "delta":
                if not reply:
                    note(st, f"First words after {_mins(time.time() - started)}: it has read the task and is writing")
                reply.append(ev["text"])
                st["output"] = _short(security.redact("".join(reply), secrets))
                _activity(st, chars=len(st["output"]), phase="writing")
                _recost(st)
            elif ev["type"] == "round":
                a = _activity(st, rounds=ev["n"], model=ev.get("model") or st["activity"].get("model"), phase="reading",
                              roundOpen=True, roundPromptChars=ev.get("promptChars", 0), roundStartChars=len(st["output"]))
                if ev.get("provider"):
                    a.update(provider=ev["provider"], modelId=ev.get("modelId", ""),
                             price=llm.price(ev["provider"], ev.get("modelId", "")))
                _recost(st)
                note(st, f"Round {ev['n']}: the model reads {ev['promptChars']:,} characters (≈{ev['promptChars'] // 4:,} "
                         f"tokens) and {ev.get('tools', 0)} tool descriptions" +
                         (" — on a local model this can take several minutes before it writes" if ev.get("local") else ""))
            elif ev["type"] == "usage":
                a = st["activity"]
                reported = ev.get("tokensIn") is not None
                tin = ev["tokensIn"] if reported else a.get("roundPromptChars", 0) // 4
                tout = ev.get("tokensOut") if ev.get("tokensOut") is not None else \
                    (len(st["output"]) - a.get("roundStartChars", 0)) // 4
                cost, p = ev.get("cost"), a.get("price")
                if cost is None and p is not None:
                    cost = (tin * p[0] + tout * p[1]) / 1_000_000
                    if list(p) != [0.0, 0.0]:
                        a["estimated"] = True          # tokens × list price, not the provider's bill
                if cost is not None:
                    a["costDone"] = (a.get("costDone") or 0.0) + float(cost)
                    a["costKnown"] = True
                _activity(st, tokensIn=(a.get("tokensIn") or 0) + tin, tokensOut=(a.get("tokensOut") or 0) + (tout or 0),
                          roundOpen=False, tokensEstimated=a.get("tokensEstimated") or not reported)
                _recost(st)
                calls = ev.get("calls") or []
                note(st, f"Round {ev['n']} done in {_mins(ev['ms'] / 1000)}: "
                         + (f"{ev['tokensIn']:,} tokens in, {ev['tokensOut']:,} out" if ev.get("tokensIn") is not None
                            else "token counts not reported")
                         + (f"; it asked to use {', '.join(calls)}" if calls else ""))
            elif ev["type"] == "tool":
                _activity(st, phase="tool")
                note(st, f"Tool {ev['name']} answered in {_mins(ev['ms'] / 1000)} ({ev['chars']:,} characters)")
            elif ev["type"] == "progress":
                _activity(st)
                if not st["progress"] or st["progress"][-1] != ev["label"]:
                    st["progress"] = (st["progress"] + [ev["label"]])[-20:]
                    note(st, ev["label"])
            elif ev["type"] == "error":
                st["error"] = security.redact(ev.get("message") or "The agent failed.", secrets)
                note(st, f"Error: {st['error']}")
            elif ev["type"] == "approval":
                st["approval"] = {"runId": ev.get("runId", ""), "prompt": security.redact(ev.get("prompt", ""), secrets)}
                note(st, f"Asked for your OK: {st['approval']['prompt']}")
    finally:
        app.state.active_turns.pop(turn, None)
    full = security.redact("".join(reply).strip(), secrets)[:FULL_MAX]
    app.state.db.set_setting(f"swarm.out.{st['id']}", full)
    st["outputSize"] = len(full)
    st["output"] = _short(full)


async def _judge(app: FastAPI, g: dict, st: dict) -> None:
    from .evals import JUDGE
    work = brief(g, st).split("## Your task now")[0]
    user = f"{work}\n\n## What to check\n{st['prompt'] or 'Does the work do what the main goal asks?'}"
    note(st, f"Asked the judge: {len(user):,} characters (≈{len(user) // 4:,} tokens)")
    u: dict[str, Any] = {}
    raw = await llm.complete(app, JUDGE, JUDGE_SYSTEM, user, 1500, json_mode=True, task=f"swarm judge {g['title']}",
                             usage_out=u)
    tin = u.get("tokens_in") or (len(JUDGE_SYSTEM) + len(user)) // 4
    tout = u.get("tokens_out") or len(raw) // 4
    cost, p = u.get("cost"), llm.price(u.get("provider", ""), u.get("model", ""))
    estimated = cost is None and p is not None and list(p) != [0.0, 0.0]
    if cost is None and p is not None:
        cost = (tin * p[0] + tout * p[1]) / 1_000_000
    _activity(st, chars=len(raw), tokensIn=tin, tokensOut=tout, rounds=1, price=p, costDone=cost or 0.0,
              costKnown=cost is not None, estimated=estimated, tokensEstimated=not u.get("tokens_in"))
    _recost(st)
    try:
        data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    except ValueError:
        raise llm.LlmError(f"The judge didn't answer in JSON: {raw[:200]}") from None
    score = max(1, min(5, int(data.get("score") or 1)))
    checks = [{"criterion": str(c.get("criterion", ""))[:120], "ok": bool(c.get("ok")), "note": str(c.get("note", ""))[:400],
               "fix": "" if c.get("ok") else str(c.get("fix") or c.get("note") or "")[:600]}
              for c in data.get("checks") or [] if isinstance(c, dict)][:10]
    st["verdict"] = {"score": score, "pass": score >= 4, "summary": str(data.get("summary", ""))[:800],
                     "checks": checks, "judge": llm.label(llm.choice(app, JUDGE))}
    lines = [f"Score {score}/5 — {'pass' if score >= 4 else 'not yet'}", st["verdict"]["summary"], ""]
    lines += [f"{'✓' if c['ok'] else '✗'} {c['criterion']}: {c['note']}" + (f" → Fix: {c['fix']}" if c["fix"] else "")
              for c in checks]
    st["output"] = "\n".join(lines).strip()


def model_of(app: FastAPI, st: dict, g: dict | None = None) -> str:
    """Which model did the step's work (for the run log)."""
    from .evals import JUDGE
    try:
        if st["kind"] == "judge":
            return llm.label(llm.choice(app, JUDGE))
        if g is not None and runner(app, g, st) is not None:
            return llm.label(model_for(app, g))
        if app.state.settings.hermes_mode == "direct":
            return llm.label(llm.choice(app, "chat"))
    except llm.LlmError:
        pass
    s = app.state.settings
    return {"hermes": f"Hermes ({s.hermes_model})", "mock": "mock agent"}.get(s.hermes_mode, s.hermes_mode)


def _log(app: FastAPI, g: dict, st: dict) -> None:
    """Every run is kept (whether or not its work is ever committed), so models can be compared."""
    if st["status"] in BUSY or not st.get("startedAt"):
        return
    agent = next((a["name"] for a in agents(app) if a["id"] == st["agent"]), st["agent"] or "Assistant")
    v = st.get("verdict") or {}
    try:
        a = st.get("activity") or {}
        app.state.db.execute(
            "INSERT INTO swarm_runs (id, ts, goal_id, goal, step_id, step, kind, agent, model, iteration, run, status, "
            "seconds, output_chars, score, feedback, error, output, tokens_in, tokens_out, cost, cost_estimated) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_id()[:12], st["startedAt"], g["id"], g["title"], st["id"], st["title"], st["kind"],
             "LLM judge" if st["kind"] == "judge" else agent, (st.get("activity") or {}).get("model") or model_of(app, st, g),
             g.get("iteration", 1),
             st.get("runs", 1), st["status"], round((st.get("finishedAt") or time.time()) - st["startedAt"], 1),
             st.get("outputSize") or len(st["output"]), v.get("score"), st.get("feedback", ""), st.get("error"),
             full_output(app, st)[:200_000],
             a.get("tokensIn") or None, a.get("tokensOut") or None, a.get("cost"), int(bool(a.get("costEstimated")))))
    except Exception:  # noqa: BLE001 — the log must never break a run
        pass


async def _run(app: FastAPI, g: dict, st: dict, caller: dict) -> None:
    try:
        async with _semaphore(app):
            if st["status"] != "queued":       # stopped while it waited
                return
            st.update(status="running", startedAt=time.time())
            _activity(st, model=model_of(app, st, g), chars=0, tokensIn=0, tokensOut=0, rounds=0)
            note(st, f"Started: {'the LLM judge' if st['kind'] == 'judge' else 'agent'} using {st['activity']['model']}")
            _save(app)
            timeout = app.state.settings.swarm_step_timeout_s
            if st["kind"] == "judge":
                st["progress"] = ["Comparing the work with the main goal…"]
                await asyncio.wait_for(_judge(app, g, st), timeout=timeout)
            else:
                await asyncio.wait_for(_ask(app, g, st, caller), timeout=timeout)
        if st["approval"]:
            st["status"] = "approval"
        elif st["error"] and not st["output"]:
            st["status"] = "failed"
        elif st["kind"] == "judge" and not st["verdict"]["pass"]:
            st["status"] = "review"
        else:
            st["status"] = "review" if st["review"] else "done"
    except asyncio.CancelledError:
        st.update(status="stopped", error=st.get("error") or "You stopped it.")
        raise
    except asyncio.TimeoutError:
        st.update(status="failed", error="It took too long, so it was stopped.")
    except Exception as e:  # noqa: BLE001 — shown on the tile
        st.update(status="failed", error=security.redact(f"{e.__class__.__name__}: {e}", security.known_secrets(app)))
    finally:
        st["finishedAt"] = time.time()
        st["facts"] = {**facts(full_output(app, st)), **(st.get("git") or {})} if st["kind"] == "agent" else {}
        app.state.swarm_tasks.pop(st["id"], None)
        a = st.get("activity") or {}
        note(st, f"Ended: {LABEL_END.get(st['status'], st['status'])} after {_mins(st['finishedAt'] - (st['startedAt'] or st['finishedAt']))}"
                 f", {len(st['output']):,} characters" + (f", {a['tokensIn']:,} tokens in / {a['tokensOut']:,} out"
                                                          if a.get("tokensIn") else "") + _cost_text(a))
        if st["status"] in ("failed", "stopped"):
            g["auto"], g["until"] = False, None
        _save(app)
        _log(app, g, st)
    app.state.db.audit((caller.get("email") or caller.get("username") or "admin"), "swarm.step_" + st["status"],
                       f"{g['title']} · {st['title']}")
    _after(app, g, st, caller)
    _save(app)
