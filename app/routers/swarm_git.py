"""GitHub access per Swarm goal: each goal can hold its own GitHub token, and agents use it through these tools —
the token never reaches the model, the chat or the logs.

  swarm_git_read          read a file or list a folder in ANY repository the goal's token can read (to reference
                          code in other repositories, e.g. an existing app or a shared library)
  swarm_git_commit        write files to the goal's own repository, on the goal's branch only (the repository is
                          created first if the goal says so, and the branch is made from main)
  swarm_git_pull_request  open (or find) the pull request from the goal's branch into main

Writes can only go to the repository and branch set under the goal's "Where the code goes" (never main, never the
board's own code). What a commit did (repository, branch, commit, files, pull request) is put on the Commit step, so
"What you're approving" shows it exactly.
"""
from __future__ import annotations

import base64
import re
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException

from ..plugins import McpTool

API = "https://api.github.com"
OWNER = "swarm"                    # the tools' owner in app.state.mcp_tools
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_FILES, MAX_BYTES = 200, 5_000_000


class GitError(RuntimeError):
    pass


def token_for(app: FastAPI, gid: str) -> str:
    from .swarm import _keys
    tok = _keys(app).get(f"gh:{gid}", "")
    if not tok:
        raise GitError("This goal has no GitHub token. Add one under its Main goal → Where the code goes.")
    return tok


async def gh(app: FastAPI, token: str, method: str, path: str, body: Any = None,
             ok: tuple[int, ...] = (200, 201)) -> tuple[int, Any]:
    async with httpx.AsyncClient(base_url=API, timeout=30, transport=getattr(app.state, "github_transport", None),
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "agent-api-swarm"}) as c:
        r = await c.request(method, path, json=body)
    data = r.json() if r.content and "json" in r.headers.get("content-type", "") else {}
    if r.status_code not in ok:
        msg = data.get("message") if isinstance(data, dict) else ""
        raise GitError(f"GitHub said {r.status_code} for {method} {path.split('?')[0]}: {msg or r.text[:200]}")
    return r.status_code, data


async def whoami(app: FastAPI, token: str) -> str:
    _, d = await gh(app, token, "GET", "/user")
    return d.get("login", "")


def _goal(app: FastAPI, gid: str) -> dict:
    from .swarm import _find
    try:
        g, _ = _find(app, gid)
    except HTTPException:
        raise GitError(f"There's no goal {gid} on the board.") from None
    return g


async def target(app: FastAPI, g: dict, token: str) -> tuple[str, dict]:
    """The goal's repository (owner/name) and its code settings."""
    from .swarm import PROTECTED_REPOS, default_code
    code = g.get("code") or default_code(g["title"])
    if code["repo"].lower() in PROTECTED_REPOS or code["branch"] in ("main", "master"):
        raise GitError("The goal's repository or branch isn't allowed (fix it under Where the code goes).")
    owner = code.get("owner") or await whoami(app, token)      # blank: the account the goal's token belongs to
    return f"{owner}/{code['repo']}", code


async def ensure_repo(app: FastAPI, token: str, full: str, create: bool) -> dict:
    status, d = await gh(app, token, "GET", f"/repos/{full}", ok=(200, 404))
    if status == 200:
        return d
    if not create:
        raise GitError(f"{full} doesn't exist or this goal's token can't see it. Create it on GitHub (with a "
                       "README) and give the token access, or tick “Create it…” under Where the code goes.")
    owner, name = full.split("/")
    me = await whoami(app, token)
    body = {"name": name, "private": True, "auto_init": True, "description": "Built by the Swarm board"}
    path = "/user/repos" if owner.lower() == me.lower() else f"/orgs/{owner}/repos"
    _, d = await gh(app, token, "POST", path, body)
    return d


async def ensure_branch(app: FastAPI, token: str, full: str, branch: str, default: str) -> str:
    status, d = await gh(app, token, "GET", f"/repos/{full}/git/ref/heads/{branch}", ok=(200, 404))
    if status == 200:
        return d["object"]["sha"]
    _, base = await gh(app, token, "GET", f"/repos/{full}/git/ref/heads/{default}")
    sha = base["object"]["sha"]
    await gh(app, token, "POST", f"/repos/{full}/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})
    return sha


def _record(app: FastAPI, g: dict, facts: dict) -> None:
    """Put what was done on the goal's running Commit-type step (for "What you're approving")."""
    from .swarm import SHIP, _save
    for st in g["steps"]:
        if st["status"] in ("queued", "running") and SHIP.search(st["title"]):
            f = st.setdefault("git", {})
            f.update(facts)
    g.setdefault("git", {}).update(facts)
    _save(app)


def _clean_path(p: str) -> str:
    p = (p or "").strip().lstrip("/")
    if not p or ".." in p.split("/") or p.startswith(".git/") or len(p) > 300:
        raise GitError(f"Not an allowed file path: {p!r}")
    return p


# -- the tools -------------------------------------------------------------------------------------------------
async def t_read(ctx, args: dict[str, Any]) -> dict[str, Any]:
    app = ctx.request.app
    g = _goal(app, str(args.get("goal_id", "")))
    token = token_for(app, g["id"])
    repo = (args.get("repo") or "").strip()
    if not repo:
        repo, code = await target(app, g, token)
        ref = args.get("ref") or code["branch"]
    else:
        if not REPO_RE.fullmatch(repo):
            raise GitError("repo must look like owner/name")
        ref = args.get("ref") or ""
    path = (args.get("path") or "").strip().lstrip("/")
    if ".." in path.split("/"):
        raise GitError("Not an allowed path")
    q = f"?ref={ref}" if ref else ""
    status, d = await gh(app, token, "GET", f"/repos/{repo}/contents/{path}{q}", ok=(200, 404))
    if status == 404 and ref and not args.get("repo"):          # the branch isn't made yet: read main
        status, d = await gh(app, token, "GET", f"/repos/{repo}/contents/{path}", ok=(200, 404))
    if status == 404:
        return {"repo": repo, "path": path, "found": False}
    if isinstance(d, list):
        return {"repo": repo, "path": path or "/", "ref": ref or "default branch",
                "entries": [{"name": e["name"], "type": e["type"], "size": e.get("size", 0)} for e in d[:500]]}
    text = base64.b64decode(d.get("content", "")).decode("utf-8", errors="replace") if d.get("encoding") == "base64" else ""
    return {"repo": repo, "path": path, "ref": ref or "default branch", "size": d.get("size"),
            "content": text[:100_000], "cut": len(text) > 100_000}


async def t_commit(ctx, args: dict[str, Any]) -> dict[str, Any]:
    app = ctx.request.app
    g = _goal(app, str(args.get("goal_id", "")))
    token = token_for(app, g["id"])
    files = args.get("files") or []
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise GitError(f"Give 1 to {MAX_FILES} files as [{{path, content}}]")
    tree, size = [], 0
    for f in files:
        content = str(f.get("content", ""))
        size += len(content.encode())
        tree.append({"path": _clean_path(str(f.get("path", ""))), "mode": "100644", "type": "blob", "content": content})
    if size > MAX_BYTES:
        raise GitError("Too much to commit at once (over 5 MB)")
    full, code = await target(app, g, token)
    repo = await ensure_repo(app, token, full, bool(code.get("create")))
    default = repo.get("default_branch") or "main"
    head = await ensure_branch(app, token, full, code["branch"], default)
    _, commit = await gh(app, token, "GET", f"/repos/{full}/git/commits/{head}")
    _, t = await gh(app, token, "POST", f"/repos/{full}/git/trees", {"base_tree": commit["tree"]["sha"], "tree": tree})
    message = str(args.get("message") or f"Swarm: {g['title']}")[:500]
    _, new = await gh(app, token, "POST", f"/repos/{full}/git/commits",
                      {"message": message, "tree": t["sha"], "parents": [head]})
    await gh(app, token, "PATCH", f"/repos/{full}/git/refs/heads/{code['branch']}", {"sha": new["sha"]})
    facts = {"repo": full, "branch": code["branch"], "commit": new["sha"][:12], "files": [x["path"] for x in tree],
             "base": default}
    _record(app, g, facts)
    return {**facts, "url": f"https://github.com/{full}/tree/{code['branch']}"}


async def t_pull_request(ctx, args: dict[str, Any]) -> dict[str, Any]:
    app = ctx.request.app
    g = _goal(app, str(args.get("goal_id", "")))
    token = token_for(app, g["id"])
    full, code = await target(app, g, token)
    _, repo = await gh(app, token, "GET", f"/repos/{full}")
    base = repo.get("default_branch") or "main"
    owner = full.split("/")[0]
    _, found = await gh(app, token, "GET", f"/repos/{full}/pulls?state=open&head={owner}:{code['branch']}")
    if found:
        pr = found[0]
    else:
        _, pr = await gh(app, token, "POST", f"/repos/{full}/pulls",
                         {"title": str(args.get("title") or g["title"])[:200], "head": code["branch"], "base": base,
                          "body": str(args.get("body") or "Made by the Swarm board. Review before merging.")[:20_000]})
    facts = {"repo": full, "branch": code["branch"], "pr": pr.get("html_url", "")}
    _record(app, g, facts)
    return {**facts, "number": pr.get("number"), "merged": False}


GOAL = {"goal_id": {"type": "string", "description": "The Swarm goal's id (given in your task)"}}
TOOLS = [
    McpTool("swarm_git_read",
            "Read a file, or list a folder, in any GitHub repository this Swarm goal's token can read (to reference "
            "code in other repositories). Without repo: the goal's own repository and branch.",
            {"type": "object", "required": ["goal_id"], "properties": {
                **GOAL, "repo": {"type": "string", "description": "owner/name (optional)"},
                "path": {"type": "string", "description": "file or folder; empty for the top"},
                "ref": {"type": "string", "description": "branch, tag or commit (optional)"}}},
            t_read, access="admin"),
    McpTool("swarm_git_commit",
            "Commit files to this Swarm goal's own repository, on its branch (creates the repository and the branch "
            "first if needed). Returns the repository, branch, commit and files.",
            {"type": "object", "required": ["goal_id", "files", "message"], "properties": {
                **GOAL, "message": {"type": "string"},
                "files": {"type": "array", "items": {"type": "object", "required": ["path", "content"], "properties": {
                    "path": {"type": "string"}, "content": {"type": "string"}}}}}},
            t_commit, access="admin"),
    McpTool("swarm_git_pull_request",
            "Open the pull request from this Swarm goal's branch into main (or return the open one). Doesn't merge.",
            {"type": "object", "required": ["goal_id"], "properties": {
                **GOAL, "title": {"type": "string"}, "body": {"type": "string"}}},
            t_pull_request, access="admin"),
]


def register(app: FastAPI) -> None:
    for t in TOOLS:
        app.state.mcp_tools[t.name] = (OWNER, t)
