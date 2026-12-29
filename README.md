# edgpt-pi-bridge

Coordinate per-user long-lived Pi agents in `slopyphus` with Open WebUI (`edgpt`).

Endpoints (bearer `EDGPT_BRIDGE_TOKEN` unless noted):
- `POST /v1/prompt` `{email,text}` -> `{turn_id,gateway}` (delivers a steer turn to that user's Pi gateway (folds into the active run when Pi is busy; queues only while compacting))
- `GET /v1/turns/{turn_id}` -> proxy of Pi gateway turn (`status`, `text`, `streaming`, `error`, ...)
- `POST /v1/ask` `{email,text,timeout_s?}` -> wait for a turn and return its answer (tool use)
- `POST /v1/notify` `{text}` (per-user outbound token) -> append assistant message to that user's OWUI "Pi" chat (+ unread)
- `POST /v1/chat/ensure` `{email}` -> find/create the OWUI "Pi" chat
- `GET /health`

Per-user env config (repeat for `ED`, `AMY`, `AUGIE`):
`PI_<SLUG>_EMAIL`, `PI_<SLUG>_GATEWAY_URL`, `PI_<SLUG>_GATEWAY_TOKEN`, `PI_<SLUG>_OWUI_API_KEY`,
`PI_<SLUG>_OUTBOUND_TOKEN` (defaults to gateway token).

State (`chat_id` per email) lives in `/app/data/state.json` on the `edgpt-pi-bridge-state` PVC.
