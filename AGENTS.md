# edgpt-pi-bridge

Thin coordinator between Open WebUI (edgpt) and per-user long-lived Pi pods in slopyphus.

- Keep user mapping auth one-way: OWUI passes email from its authenticated user, bridge maps it to a Pi gateway; never accept a target pod/URL from the caller.
- `/v1/notify` is authenticated by the per-user outbound token (same secret as the Pi gateway token) and appends to that user's "Pi" OWUI chat.
- `/v1/prompt`, `/v1/turns/{id}`, `/v1/ask` require the shared OWUI<->bridge bearer.
- Turn ids are `owui-<user>-<uuid>` so the user can be recovered statelessly when polling.

- Delivery preference is `steer`: subsequent OWUI messages join the active Pi run (deliverAs=steer), not followUp queue; gateway returns the active turnId when folded and aliases our turn id to it.

- `/v1/notify` supports `files[]` (base64 -> OWUI `/api/v1/files/?process=false`, then one assistant message with flat file descriptors; 10 MiB/file, 25 MiB/message -> 413) and an optional `activity[]` rendered as one plain-markdown block (`---` + bold Activity line + bullets, no raw HTML) (last 20 steps / ~4 KiB; text-only path unchanged).
