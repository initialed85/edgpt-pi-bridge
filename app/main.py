"""Bridge between Open WebUI (edgpt) and per-user long-lived Pi agents in slopyphus."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("edgpt.pi.bridge")

OWUI_BASE_URL = os.environ.get("OWUI_BASE_URL", "http://open-webui.edgpt.svc.cluster.local:80").rstrip("/")
BRIDGE_TOKEN = os.environ.get("EDGPT_BRIDGE_TOKEN", "")
STATE_DIR = Path(os.environ.get("EDGPT_STATE_DIR", "/app/data"))
STATE_FILE = STATE_DIR / "state.json"
TURN_ID_PREFIX = "owui"


@dataclass
class UserConfig:
    name: str
    email: str
    gateway_url: str
    gateway_token: str
    owui_api_key: str
    outbound_token: str


def load_users() -> dict[str, UserConfig]:
    users: dict[str, UserConfig] = {}
    for slug in ("ED", "AMY", "AUGIE"):
        email = os.environ.get(f"PI_{slug}_EMAIL", "").strip()
        gw = os.environ.get(f"PI_{slug}_GATEWAY_URL", "").strip().rstrip("/")
        gt = os.environ.get(f"PI_{slug}_GATEWAY_TOKEN", "").strip()
        ok = os.environ.get(f"PI_{slug}_OWUI_API_KEY", "").strip()
        ot = os.environ.get(f"PI_{slug}_OUTBOUND_TOKEN", "").strip() or gt
        if email and gw and gt:
            users[email.lower()] = UserConfig(
                name=slug.lower(), email=email.lower(), gateway_url=gw, gateway_token=gt,
                owui_api_key=ok, outbound_token=ot,
            )
    return users


USERS = load_users()
USERS_BY_TOKEN = {u.outbound_token: u for u in USERS.values()}

app = FastAPI(title="edgpt-pi-bridge", version="0.1.0")
_http: httpx.AsyncClient | None = None
_state: dict[str, Any] = {}
_state_lock = asyncio.Lock()


def _load_state() -> None:
    global _state
    try:
        _state = json.loads(STATE_FILE.read_text())
    except Exception:
        _state = {}


def _save_state() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_state, indent=1))
    tmp.replace(STATE_FILE)


@app.on_event("startup")
async def startup() -> None:
    global _http
    _load_state()
    _http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))
    log.info("bridge up: users=%s owui=%s", sorted(USERS.keys()), OWUI_BASE_URL)
    if not BRIDGE_TOKEN:
        log.warning("EDGPT_BRIDGE_TOKEN is empty - OWUI endpoints are unauthenticated")


@app.on_event("shutdown")
async def shutdown() -> None:
    if _http is not None:
        await _http.aclose()


def _bearer(authorization: str | None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return ""


def require_bridge(authorization: str | None = Header(default=None)) -> None:
    if BRIDGE_TOKEN and not hmac.compare_digest(_bearer(authorization), BRIDGE_TOKEN):
        raise HTTPException(status_code=401, detail="invalid bridge token")


def user_by_email(email: str) -> UserConfig:
    u = USERS.get((email or "").strip().lower())
    if not u:
        raise HTTPException(status_code=404, detail=f"no Pi agent mapped for user {email!r}")
    return u


def user_for_turn(turn_id: str) -> UserConfig:
    for u in USERS.values():
        if turn_id.startswith(f"{TURN_ID_PREFIX}-{u.name}-"):
            return u
    raise HTTPException(status_code=400, detail=f"cannot determine user for turn {turn_id!r}")


async def gateway_request(user: UserConfig, method: str, path: str, json_body: dict | None = None) -> tuple[int, dict]:
    assert _http is not None
    url = f"{user.gateway_url}{path}"
    try:
        r = await _http.request(method, url, json=json_body, headers={"Authorization": f"Bearer {user.gateway_token}"})
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"pi gateway {user.name} unreachable: {exc}") from exc
    try:
        body = r.json()
    except Exception:
        body = {"error": r.text[:400]}
    return r.status_code, body


class PromptReq(BaseModel):
    email: str
    text: str = Field(..., min_length=1, max_length=20000)
    chat_id: str | None = None


class AskReq(PromptReq):
    timeout_s: float = 300.0


class NotifyReq(BaseModel):
    text: str = Field(..., min_length=1, max_length=20000)


async def start_turn(user: UserConfig, text: str) -> dict:
    turn_id = f"{TURN_ID_PREFIX}-{user.name}-{uuid.uuid4().hex[:16]}"
    status, body = await gateway_request(
        user, "POST", "/v1/prompt", {"id": turn_id, "text": text, "deliverAs": "followUp"}
    )
    if status not in (200, 202):
        raise HTTPException(status_code=502, detail=f"pi gateway rejected prompt ({status}): {body}")
    return {"turn_id": turn_id, "gateway": body}


async def get_turn(user: UserConfig, turn_id: str) -> dict:
    status, body = await gateway_request(user, "GET", f"/v1/turns/{turn_id}")
    if status == 404:
        return {"id": turn_id, "status": "unknown", "text": "", "error": "unknown turn (Pi may have restarted)"}
    if status != 200:
        return {"id": turn_id, "status": "error", "text": "", "error": body}
    return body


async def ask_and_wait(user: UserConfig, text: str, timeout_s: float) -> dict:
    started = await start_turn(user, text)
    turn_id = started["turn_id"]
    deadline = time.monotonic() + max(1.0, timeout_s)
    last: dict = {}
    while time.monotonic() < deadline:
        last = await get_turn(user, turn_id)
        status = last.get("status")
        if status in ("settled", "aborted", "error", "unknown"):
            break
        await asyncio.sleep(0.5)
    else:
        return {"turn_id": turn_id, "status": "timeout", "text": last.get("text") or last.get("streaming") or "", "turn": last}
    return {"turn_id": turn_id, "status": last.get("status"), "text": last.get("text") or last.get("last") or "", "turn": last}


async def owui_request(user: UserConfig, method: str, path: str, json_body: dict | None = None) -> tuple[int, Any]:
    assert _http is not None
    if not user.owui_api_key:
        raise HTTPException(status_code=500, detail=f"no OWUI API key configured for {user.name}")
    url = f"{OWUI_BASE_URL}{path}"
    headers = {"Authorization": f"Bearer {user.owui_api_key}", "Content-Type": "application/json"}
    try:
        r = await _http.request(method, url, json=json_body, headers=headers, timeout=30.0)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"open-webui unreachable: {exc}") from exc
    try:
        body = r.json()
    except Exception:
        body = r.text[:500]
    return r.status_code, body


async def ensure_pi_chat(user: UserConfig) -> str:
    async with _state_lock:
        chat_id = (_state.get(user.email) or {}).get("chat_id")
    if chat_id:
        status, _ = await owui_request(user, "GET", f"/api/v1/chats/{chat_id}")
        if status == 200:
            return chat_id
    # look for an existing "Pi" chat before creating another one
    status, chats = await owui_request(user, "GET", "/api/v1/chats/?page=1")
    if status == 200:
        items = chats if isinstance(chats, list) else (chats.get("chats") if isinstance(chats, dict) else [])
        for c in items or []:
            if isinstance(c, dict) and c.get("title") == "Pi":
                chat_id = c.get("id")
                if chat_id:
                    async with _state_lock:
                        _state.setdefault(user.email, {})["chat_id"] = chat_id
                        _save_state()
                    log.info("adopted existing Pi chat %s for %s", chat_id, user.email)
                    return chat_id
    status, body = await owui_request(
        user, "POST", "/api/v1/chats/new",
        {"chat": {"title": "Pi", "models": ["pi"], "messages": [], "history": {"messages": {}, "currentId": None}}, "folder_id": None},
    )
    if status != 200 or not isinstance(body, dict) or not body.get("id"):
        raise HTTPException(status_code=502, detail=f"could not create Pi chat in OWUI ({status}): {body}")
    chat_id = body["id"]
    async with _state_lock:
        _state.setdefault(user.email, {})["chat_id"] = chat_id
        _save_state()
    log.info("created Pi chat %s for %s", chat_id, user.email)
    # best-effort pin so it is easy to find
    try:
        await owui_request(user, "POST", f"/api/v1/chats/{chat_id}/pin")
    except Exception:
        pass
    return chat_id


async def append_message(user: UserConfig, text: str, role: str = "assistant", model: str = "pi") -> dict:
    chat_id = await ensure_pi_chat(user)
    status, chat = await owui_request(user, "GET", f"/api/v1/chats/{chat_id}")
    if status != 200 or not isinstance(chat, dict):
        raise HTTPException(status_code=502, detail=f"could not read Pi chat: {chat}")
    history = (chat.get("chat") or {}).get("history") or {}
    current_id = history.get("currentId") or chat.get("current_message_id")
    msg_id = str(uuid.uuid4())
    message = {
        "id": msg_id,
        "parentId": current_id,
        "childrenIds": [],
        "role": role,
        "content": text,
        "model": model if role == "assistant" else None,
        "timestamp": int(time.time()),
        "done": True,
    }
    status, body = await owui_request(user, "POST", f"/api/v1/chats/{chat_id}/messages", {"messages": {msg_id: message}})
    if status != 200:
        raise HTTPException(status_code=502, detail=f"could not append Pi chat message ({status}): {body}")
    # mark unread so the sidebar shows it (best-effort)
    try:
        await owui_request(user, "POST", f"/api/v1/chats/{chat_id}/unread")
    except Exception:
        pass
    log.info("appended message %s to Pi chat %s for %s (len=%d)", msg_id, chat_id, user.email, len(text))
    return {"chat_id": chat_id, "message_id": msg_id}


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "users": sorted(USERS.keys()), "owui": OWUI_BASE_URL}


@app.post("/v1/prompt", dependencies=[Depends(require_bridge)])
async def prompt(req: PromptReq) -> dict:
    u = user_by_email(req.email)
    return await start_turn(u, req.text)


@app.get("/v1/turns/{turn_id}", dependencies=[Depends(require_bridge)])
async def turn(turn_id: str) -> dict:
    u = user_for_turn(turn_id)
    return await get_turn(u, turn_id)


@app.post("/v1/ask", dependencies=[Depends(require_bridge)])
async def ask(req: AskReq) -> dict:
    u = user_by_email(req.email)
    return await ask_and_wait(u, req.text, req.timeout_s)


@app.post("/v1/notify")
async def notify(req: NotifyReq, request: Request) -> dict:
    token = _bearer(request.headers.get("authorization"))
    u = USERS_BY_TOKEN.get(token)
    if not u:
        raise HTTPException(status_code=401, detail="invalid per-user bridge token")
    return await append_message(u, req.text, role="assistant", model="pi")


@app.post("/v1/chat/ensure", dependencies=[Depends(require_bridge)])
async def ensure_chat(req: PromptReq) -> dict:
    u = user_by_email(req.email)
    chat_id = await ensure_pi_chat(u)
    return {"email": u.email, "chat_id": chat_id}
