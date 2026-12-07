"""Health, public site config and admin login."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..auth import check_admin_credentials, current_user, owner_key
from ..config import Settings, get_settings
from ..db import DB
from ..deps import get_agent, get_db, get_site
from . import simli

router = APIRouter(prefix="/api")


@router.get("/health")
async def health(request: Request):
    agent = get_agent(request)
    return {"status": "ok", "agent": await agent.status()}


@router.get("/config")
def public_config(request: Request, db: DB = Depends(get_db)):
    """Everything the chat page needs. Never include secrets here."""
    owner_key(request)  # make sure the visitor cookie exists
    site = get_site(db)
    out = {k: site[k] for k in ("brand", "assistant", "avatar", "quickReplies")}
    s: Settings = request.app.state.settings
    live = bool(s.simli_api_key and out["avatar"].get("simliEnabled"))
    out["avatar"] = {**out["avatar"], "simliAvailable": live and bool(out["avatar"].get("simliFaceId")),
                     # agents with their own face can go live even when the site has none
                     "simliAgents": simli.agents_with_faces(out["avatar"]) if live else []}
    out["avatar"].pop("simliFaces", None)       # face IDs stay on the server
    out["avatar"]["agents"] = {k: {"posterUrl": str(v.get("posterUrl") or ""), "idleVideos": list(v.get("idleVideos") or []),
                                   "talkVideos": list(v.get("talkVideos") or []), "voice": str(v.get("voice") or "")}
                               for k, v in (out["avatar"].get("agents") or {}).items() if isinstance(v, dict)}
    out["plugins"] = [{"name": p.name, "version": p.version, **p.public_info}
                      for p in request.app.state.plugins.values()]
    from ..direct import engines
    out["chatModels"] = engines(request.app)     # [] or ["local"] or ["local", "openrouter"]
    return out


class LoginBody(BaseModel):
    username: str
    password: str


@router.post("/auth/login")
def login(body: LoginBody, request: Request, s: Settings = Depends(get_settings)):
    if not check_admin_credentials(body.username, body.password, s, request.app.state.db):
        request.app.state.db.audit(body.username[:64], "admin.login_failed", "admin")
        raise HTTPException(status_code=401, detail="Wrong username or password")
    request.session["user"] = {"username": body.username, "role": "admin"}
    request.app.state.db.audit(body.username, "admin.login", "admin")
    return {"user": request.session["user"]}


@router.post("/auth/logout")
def logout(request: Request):
    request.session.pop("user", None)
    return {"ok": True}


@router.get("/auth/me")
def me(request: Request):
    from .. import security
    caller = security.caller_of(request)
    s = request.app.state.settings
    can_chat = security.at_least(caller, security.TRUSTED) or getattr(request.app.state, "public_agent", None) is not None
    return {"user": current_user(request), "email": request.session.get("email"), "role": caller["role"],
            "canChat": can_chat, "emailSignIn": bool(s.ses_access_key_id and s.ses_secret_access_key)}
