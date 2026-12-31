"""Bridge between Open WebUI (edgpt) and per-user long-lived Pi agents in slopyphus."""
from __future__ import annotations

import asyncio
import base64
import hmac
import html
import json
import logging
import mimetypes
import os
import re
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

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES_TOTAL_BYTES = 25 * 1024 * 1024
MAX_ACTIVITY_STEPS = 20
MAX_ACTIVITY_CHARS = 4096
APP_VERSION = "0.2.1"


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

app = FastAPI(title="edgpt-pi-bridge", version=APP_VERSION)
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


class NotifyFile(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    content_type: str | None = None
    data_b64: str = Field(..., min_length=1)


class ActivityStep(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    summary: str | None = Field(default=None, max_length=600)
    ok: bool | None = None
    duration_ms: float | None = None


class NotifyReq(BaseModel):
    text: str | None = Field(default=None, max_length=20000)
    files: list[NotifyFile] = Field(default_factory=list)
    activity: list[ActivityStep] | None = None


def _clean_line(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return ""
    line = html.unescape(lines[0])
    line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line)
    line = line.replace("`", "'").replace("<", "‹").replace(">", "›")
    line = " ".join(line.split()).strip()
    if line.lower() in ("", "none", "null", "undefined"):
        return ""
    if max_len > 0 and len(line) > max_len:
        line = line[: max(1, max_len - 1)].rstrip() + "…"
    return line


def format_activity(steps: list[ActivityStep] | None) -> str:
    """Render one plain-markdown activity block (no raw HTML tags; survives mobile markdown)."""
    if not steps:
        return ""
    picked = list(steps[-MAX_ACTIVITY_STEPS:])

    def render(ss: list[ActivityStep]) -> str:
        lines: list[str] = []
        total_ms = 0.0
        for s in ss:
            name = _clean_line(s.name, 32) or "tool"
            summary = _clean_line(s.summary, 60)
            suffix: list[str] = []
            if s.ok is True:
                suffix.append("ok")
            elif s.ok is False:
                suffix.append("error")
            if s.duration_ms is not None:
                ms = max(0.0, float(s.duration_ms))
                total_ms += ms
                suffix.append(f"{ms / 1000:.1f}s")
            fixed = len(f"- `{name}` — ") + sum(len(x) + 3 for x in suffix)
            available = max(0, 80 - fixed - (3 if summary else 0))
            if summary and available <= 0:
                summary = ""
            elif summary and len(summary) > available:
                summary = summary[: max(1, available - 1)].rstrip() + "…"
            parts = [f"`{name}`"]
            if summary:
                parts.append(summary)
            parts.extend(suffix)
            line = "- " + " — ".join(parts)
            if len(line) > 80:
                line = line[:79].rstrip() + "…"
            lines.append(line)
        count = len(ss)
        word = "tool" if count == 1 else "tools"
        return f"---\n\n**Activity · {count} {word} · {total_ms / 1000:.1f}s**\n" + "\n".join(lines)

    while len(picked) > 1:
        block = render(picked)
        if len(block) <= MAX_ACTIVITY_CHARS:
            return block
        picked = picked[1:]
    block = render(picked)
    return block if len(block) <= MAX_ACTIVITY_CHARS else block[: MAX_ACTIVITY_CHARS - 1] + "…"

async def start_turn(user: UserConfig, text: str) -> dict:
    turn_id = f"{TURN_ID_PREFIX}-{user.name}-{uuid.uuid4().hex[:16]}"
    status, body = await gateway_request(
        user, "POST", "/v1/prompt", {"id": turn_id, "text": text, "deliverAs": "steer"}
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


async def owui_upload_file(user: UserConfig, name: str, content_type: str, data: bytes) -> dict:
    """Upload bytes to OWUI files with process=false (no RAG/extension check), returning the file record."""
    assert _http is not None
    if not user.owui_api_key:
        raise HTTPException(status_code=500, detail=f"no OWUI API key configured for {user.name}")
    url = f"{OWUI_BASE_URL}/api/v1/files/?process=false"
    headers = {"Authorization": f"Bearer {user.owui_api_key}"}
    try:
        r = await _http.post(url, headers=headers, files={"file": (name, data, content_type)}, timeout=60.0)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"open-webui file upload failed for {name}: {exc}") from exc
    try:
        body = r.json()
    except Exception:
        body = r.text[:500]
    if r.status_code != 200 or not isinstance(body, dict) or not body.get("id"):
        raise HTTPException(status_code=502, detail=f"open-webui file upload failed for {name} ({r.status_code}): {body}")
    return body


def file_descriptor(uploaded: dict, original_name: str, fallback_ct: str) -> dict:
    file_id = uploaded["id"]
    meta = uploaded.get("meta") or {}
    ct = meta.get("content_type") or fallback_ct or mimetypes.guess_type(original_name)[0] or "application/octet-stream"
    if ct.startswith("image/"):
        kind = "image"
    elif ct.startswith("video/"):
        kind = "video"
    else:
        kind = "file"
    desc: dict[str, Any] = {
        "type": kind,
        "id": file_id,
        "url": f"/api/v1/files/{file_id}/content",
        "name": original_name or uploaded.get("filename") or file_id,
        "content_type": ct,
    }
    size = meta.get("size")
    if isinstance(size, (int, float)):
        desc["size"] = int(size)
    return desc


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


async def append_message(
    user: UserConfig,
    text: str | None,
    role: str = "assistant",
    model: str = "pi",
    files: list[dict] | None = None,
    activity: list[ActivityStep] | None = None,
) -> dict:
    chat_id = await ensure_pi_chat(user)
    status, chat = await owui_request(user, "GET", f"/api/v1/chats/{chat_id}")
    if status != 200 or not isinstance(chat, dict):
        raise HTTPException(status_code=502, detail=f"could not read Pi chat: {chat}")
    history = (chat.get("chat") or {}).get("history") or {}
    current_id = history.get("currentId") or chat.get("current_message_id")
    msg_id = str(uuid.uuid4())
    content = (text or "").strip()
    block = format_activity(activity)
    if block:
        content = f"{content}\n\n{block}" if content else block
    message: dict[str, Any] = {
        "id": msg_id,
        "parentId": current_id,
        "childrenIds": [],
        "role": role,
        "content": content,
        "model": model if role == "assistant" else None,
        "timestamp": int(time.time()),
        "done": True,
    }
    if files:
        message["files"] = files
    status, body = await owui_request(user, "POST", f"/api/v1/chats/{chat_id}/messages", {"messages": {msg_id: message}})
    if status != 200:
        raise HTTPException(status_code=502, detail=f"could not append Pi chat message ({status}): {body}")
    # mark unread so the sidebar shows it (best-effort)
    try:
        await owui_request(user, "POST", f"/api/v1/chats/{chat_id}/unread")
    except Exception:
        pass
    log.info(
        "appended message %s to Pi chat %s for %s (chars=%d files=%d activity=%d)",
        msg_id, chat_id, user.email, len(content), len(files or []), len(activity or []),
    )
    return {"chat_id": chat_id, "message_id": msg_id}


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "version": APP_VERSION, "users": sorted(USERS.keys()), "owui": OWUI_BASE_URL}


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

    raw_text = (req.text or "").strip()
    if not raw_text and not req.files:
        raise HTTPException(status_code=400, detail="notify needs text and/or files")
    if len(req.files) > 10:
        raise HTTPException(status_code=400, detail="notify accepts at most 10 files")

    decoded: list[tuple[str, str, bytes]] = []
    total = 0
    for f in req.files:
        name = Path(f.name).name
        if not name or name in (".", ".."):
            raise HTTPException(status_code=400, detail=f"invalid file name {f.name!r}")
        try:
            data = base64.b64decode(f.data_b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid base64 for file {name!r}") from exc
        if not data:
            raise HTTPException(status_code=400, detail=f"file {name!r} is empty")
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"file {name!r} is {len(data)} bytes, exceeds 10 MiB per-file limit",
            )
        total += len(data)
        if total > MAX_FILES_TOTAL_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"files total {total} bytes, exceeds 25 MiB per-message limit",
            )
        ct = f.content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        decoded.append((name, ct, data))

    descriptors: list[dict] = []
    for name, ct, data in decoded:
        uploaded = await owui_upload_file(u, name, ct, data)
        descriptors.append(file_descriptor(uploaded, name, ct))

    result = await append_message(
        u, raw_text, role="assistant", model="pi", files=descriptors, activity=req.activity,
    )
    if descriptors:
        result["files"] = descriptors
    return result


@app.post("/v1/chat/ensure", dependencies=[Depends(require_bridge)])
async def ensure_chat(req: PromptReq) -> dict:
    u = user_by_email(req.email)
    chat_id = await ensure_pi_chat(u)
    return {"email": u.email, "chat_id": chat_id}
