# edgpt-pi-bridge

Coordinate per-user long-lived Pi agents in `slopyphus` with Open WebUI (`edgpt`).

Endpoints (bearer `EDGPT_BRIDGE_TOKEN` unless noted):
- `POST /v1/prompt` `{email,text}` -> `{turn_id,gateway}` (delivers a steer turn to that user's Pi gateway)
- `GET /v1/turns/{turn_id}` -> proxy of Pi gateway turn (`status`, `text`, `streaming`, `tools`, ...)
- `POST /v1/ask` `{email,text,timeout_s?}` -> wait for a turn and return its answer (tool use)
- `POST /v1/notify` `{text?, files?: [{name, content_type?, data_b64}], activity?: [{name, summary?, ok?, duration_ms?}]}`
  (per-user outbound token) -> uploads files with OWUI (`/api/v1/files/?process=false`), appends ONE assistant
  message to that user's OWUI "Pi" chat with flat `files` descriptors (`type: image/video/file`, `id`, `url`,
  `name`, `content_type`) and optional plain-markdown Activity block (`---` + bold `**Activity · N tools · Xs**` + bullet lines, no raw HTML so mobile renders it); marks unread; returns
  `{chat_id, message_id, files?}`. Caps: 10 MiB/file, 25 MiB/message -> HTTP 413 with explicit detail.
  Text-only notify behaves as before (no `files` key in response).
- `POST /v1/chat/ensure` `{email}` -> find/create the OWUI "Pi" chat
- `GET /health`

Per-user env config (repeat for `ED`, `AMY`, `AUGIE`):
`PI_<SLUG>_EMAIL`, `PI_<SLUG>_GATEWAY_URL`, `PI_<SLUG>_GATEWAY_TOKEN`, `PI_<SLUG>_OWUI_API_KEY`,
`PI_<SLUG>_OUTBOUND_TOKEN` (defaults to gateway token).

State (`chat_id` per email) lives in `/app/data/state.json` on the `edgpt-pi-bridge-state` PVC.
