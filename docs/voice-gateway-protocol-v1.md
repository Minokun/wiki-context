# `wiki-context` Open Voice/Assistant Gateway Protocol v1

- **Protocol Version**: `1.0`
- **Status**: Draft / Reference Implementation (`wiki-context`)
- **Transport**: HTTP/1.1 + JSON + Server-Sent Events (SSE) + LAN UDP Discovery (`48765`)
- **Design Goals**:
  1. **Universal client compatibility** — any voice assistant (EVA S31, Xiaozhi, Home Assistant, mobile/desktop voice clients, IM bots) can discover, pair, negotiate capabilities, and query knowledge bases using one standard contract.
  2. **Latency-aware voice UX** — supports three thinking tiers (`fast` / `think` / `deep`), deterministic `auto` routing, early `ack` hints, speech-sanitized deltas (`speech_text`), and seamless sync-to-async `handoff` for proactive voice delivery.
  3. **Zero-trust & privacy by default** — Bearer token `scopes`, explicit `allowed_vaults`, `PrefixACL`, `llm_egress` / `only_local` local-LLM enforcement, incognito sensitive sessions, and extended secret redaction.

---

## 1. LAN Discovery & Zero-Trust Pairing

### 1.1 UDP Broadcast Discovery (`48765/udp`)
- **Request**: Client broadcasts `WCTX_DISCOVER_V1` to `255.255.255.255:48765`.
- **Response** (UTF-8 JSON):
```json
{
  "v": 1,
  "protocol_version": "1.0",
  "instance_id": "inst_60bcf4c10821",
  "fp": "sha256:...",
  "host": "MacBook-Pro.local",
  "gateway_port": 8090,
  "version": "0.6.0",
  "capabilities": ["context", "ask", "jobs"]
}
```
> Clients **MUST NOT** trust stored LAN IP addresses across reboots; re-discover via UDP and verify `/healthz` (`instance_id` + `fp`) before sending requests or pairing tickets.

### 1.2 TOFU Verification & OTP Pairing (`wctx1_...`)
1. `GET /healthz` (unauthenticated) returns `{ "status": "ok", "instance_id": "...", "fp": "sha256:..." }`.
2. Pairing code `wctx1_<base64url>` carries `{ v: 1, host, instance_id, fp, urls[], otp_id, otp_secret, exp }` (5-minute TTL, single-use, max 3 wrong attempts).
3. `POST /v1/pair/exchange` with `{ "otp_id": "...", "otp_secret": "...", "client_label": "EVA-S31" }` returns a revocable device-specific Bearer token (`wctx_...`).
4. **Explicit Vault Grant**: Pairing tickets and minted tokens with explicit `allowed_vaults` require at least one vault ID (empty `[]` is rejected at mint time and evaluated as deny-all at runtime).

---

## 2. Authentication, Scopes & Capability Negotiation

All `/v1/*` endpoints (except `/healthz` and `/v1/pair/exchange`) require:
```http
Authorization: Bearer wctx_...
```

### 2.1 Token Scopes
| Scope | Grants |
|---|---|
| `kb:context` | `GET /v1/vaults`, `POST /v1/context`, `POST /v1/search`, `POST /v1/read`, `/mcp*` (default for legacy tokens) |
| `kb:ask` | `POST /v1/ask`, `GET /v1/jobs/{id}`, `GET /v1/jobs/{id}/events`, `DELETE /v1/jobs/{id}` |
| `kb:remote_proxy` | Visibility and retrieval/Q&A access to authorized `kind="remote"` vaults (such as `wiki-remote`) |

### 2.2 `GET /v1/whoami`
Returns caller identity and effective grants:
```json
{
  "uid": "peer-eva-s31-a1b2",
  "groups": ["reader"],
  "allowed_vaults": ["wiki", "wiki-2"],
  "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
  "llm_egress_policy": "allow"
}
```

### 2.3 `GET /v1/capabilities`
Returns server protocol support, concurrency limits, caller scopes, and all vaults visible to this token (including authorized remote vaults when `kb:remote_proxy` is granted):
```json
{
  "protocol_version": "1.0",
  "engine_version": "0.6.0",
  "instance_id": "inst_60bcf4c10821",
  "fp": "sha256:...",
  "features": {
    "context": true,
    "multi_vault_context": true,
    "ask": true,
    "ask_ready": true,
    "jobs": true,
    "async_handoff": true,
    "remote_proxy": true,
    "thinking_modes": ["auto", "fast", "think", "deep"],
    "voice_profile": true
  },
  "limits": {
    "max_ask_inflight": 4,
    "default_sync_deadline_ms": 6000,
    "job_ttl_sec": 600,
    "max_jobs_per_principal": 8
  },
  "principal": {
    "uid": "peer-eva-s31-a1b2",
    "groups": ["reader"],
    "allowed_vaults": ["wiki", "wiki-remote"],
    "scopes": ["kb:context", "kb:ask", "kb:remote_proxy"],
    "llm_egress_policy": "allow"
  },
  "vaults": [
    {
      "id": "wiki",
      "name": "弓网科技",
      "kind": "local",
      "docs": 303,
      "sections": 3112,
      "sensitive": false,
      "llm_egress": "allow",
      "supports_search": true,
      "domain_profile": {}
    }
  ]
}
```

---

## 3. Retrieval Plane (For Assistants with Their Own LLM)

- **`POST /v1/context`**: Supports single local vault (`"vault": "wiki"`), remote vault proxy (`"vault": "wiki-remote"` with `kb:remote_proxy`), or multi-vault retrieval (`"vaults": ["wiki", "wiki-2"]` or `"vaults": ["auto"]`).
  - Automatically enforces `PrefixACL`, `validate_sensitive_pool_selection`, `omit_query` on `only_local`/sensitive vaults, and unified secret redaction on `context_markdown`.
- **`POST /v1/search`** & **`POST /v1/read`**: Existing deterministic search and line/page reading endpoints (requires `kb:context`).

---

## 4. Universal Voice/Assistant Q&A Plane (`kb:ask`)

### 4.1 `POST /v1/ask`
Accepts JSON body:
```json
{
  "question": "对比一下4C检测和弓网离线率检测的触发条件",
  "vaults": ["auto"],
  "session_id": "eva_s31_room1",
  "mode": "auto",
  "output_profile": {
    "channel": "voice",
    "max_chars": 220,
    "plain_speech": true,
    "include_source_name": true
  },
  "latency_budget": {
    "sync_deadline_ms": 6000,
    "allow_async_handoff": true
  },
  "stream": true,
  "idempotency_key": "turn-8812"
}
```

#### Thinking Modes (`mode`)
| Mode | Behavior |
|---|---|
| `fast` | Forces `enable_thinking=false` (`disable_thinking=True`) for sub-second first token. |
| `think` | Enables reasoning for comparison / root-cause / multi-doc synthesis. If upstream consumes budget in thinking and emits empty answer text, gateway automatically retries once with `disable_thinking=True`. **Raw reasoning text is NEVER streamed to voice output.** |
| `deep` | Multi-vault agent loop with reasoning enabled (`eta_ms ~ 15000`); triggers immediate `handoff` when `allow_async_handoff=true` and `eta_ms > sync_deadline_ms`. |
| `auto` | Deterministic keyword routing (`deep` / `think` / `fast`; defaults to `fast`). |

#### Transport Negotiation
- **SSE Mode** (`Accept: text/event-stream` or `"stream": true`):
  - Returns `200 OK` (`Content-Type: text/event-stream; charset=utf-8`, `Connection: close`).
  - If `allow_async_handoff=true` and either `effective_mode == "deep"` (`eta_ms > sync_deadline_ms`) or `sync_deadline_ms` elapses before first spoken delta, gateway emits `event: handoff` and closes the stream while the background job keeps running.
  - If the client closes the HTTP connection *before* `handoff`, the job is cancelled immediately to save LLM tokens.
- **JSON Mode** (`"stream": false` and no `text/event-stream` Accept header):
  - Returns `200 OK` with the `done` payload if completed within `sync_deadline_ms`.
  - Returns `202 Accepted` with the `handoff` payload if handed off to async.
  - Returns `504 Gateway Timeout` with `{ "code": "TIMEOUT", "spoken_hint": ... }` if `allow_async_handoff=false` and deadline expires.

### 4.2 Standard SSE Events
Every SSE event carries `id: <seq>` for `Last-Event-ID` resume and a JSON `data:` payload. Periodic `: ping` comments keep idle connections alive.

1. **`ack`** (emitted within ~50 ms of acceptance):
```json
{
  "job_id": "job_9f21a8c4d102",
  "requested_mode": "auto",
  "effective_mode": "think",
  "phase": "thinking",
  "eta_ms": 4500,
  "topic": "4C检测和弓网离线率",
  "vaults": ["wiki", "wiki-remote"],
  "vault_names": ["弓网科技", "公司知识库"],
  "spoken_hint": "我在知识库里查一下，稍等。"
}
```
2. **`stage`**:
```json
{ "job_id": "job_9f21a8c4d102", "phase": "retrieving", "vault_id": "wiki-remote", "elapsed_ms": 420 }
```
3. **`handoff`**:
```json
{
  "job_id": "job_9f21a8c4d102",
  "status": "running",
  "topic": "4C检测和弓网离线率",
  "poll_url": "/v1/jobs/job_9f21a8c4d102",
  "stream_url": "/v1/jobs/job_9f21a8c4d102/events",
  "spoken_hint": "这个问题需要仔细核对多份资料，我查好了再主动告诉你。"
}
```
4. **`delta`**:
```json
{
  "job_id": "job_9f21a8c4d102",
  "text": "根据《4C检测规范》[1]...",
  "speech_text": "根据4C检测规范..."
}
```
5. **`done`**:
```json
{
  "job_id": "job_9f21a8c4d102",
  "status": "done",
  "topic": "4C检测和弓网离线率",
  "answer_markdown": "...",
  "answer_speech": "...",
  "sources": [
    { "n": 1, "vault": "wiki-remote", "title": "4C检测规范.md", "source": "系统部/4C检测规范.md", "lines": "L12-L40" }
  ],
  "grounded": true,
  "no_hit": false,
  "thinking_used": true,
  "sensitive": false,
  "elapsed_ms": 2340.5
}
```
6. **`error`**:
```json
{
  "job_id": "job_9f21a8c4d102",
  "code": "EGRESS_FORBIDDEN",
  "error": "敏感知识库仅允许本机回环模型回答",
  "retryable": false,
  "spoken_hint": "敏感知识库仅允许本地模型回答，当前模型配置不可用。"
}
```

### 4.3 Async Job Lifecycle
- **`GET /v1/jobs/{job_id}`**: Returns current job snapshot (`running` / `done` / `failed` / `cancelled`, `result` or `error`). Only visible to the token `uid` that created it (`404` otherwise).
- **`GET /v1/jobs/{job_id}/events`**: Subscribes to job SSE stream; respects `Last-Event-ID` (or `?after_seq=N`) to replay missed events without duplicates and closes on terminal `done` / `error`.
- **`DELETE /v1/jobs/{job_id}`**: Cancels an active job immediately via `CancelToken` (closing upstream LLM/HTTP sockets) and returns `{ "job_id": "...", "status": "cancelled" }`.

---

## 5. Security, Privacy & Concurrency Invariants

1. **Sensitive Vault Local-LLM Iron Law**: If any selected vault has `sensitive=true` or resolved `llm_egress == "only_local"`, `POST /v1/ask` refuses non-loopback LLMs with `403 EGRESS_FORBIDDEN` before touching upstream providers, and forces incognito mode (no turn history persisted in `GatewaySessionStore`, `omit_query=true` in telemetry).
2. **Pool Isolation**: Mixing a sensitive local vault with any remote vault—or mixing an `only_local` remote vault with any other remote/sensitive vault—is rejected with `403`.
3. **Unified Secret Scrubbing**: `apply_secret_scrub()` scrubs API keys, Bearer tokens, JWTs, `wctx_`/`wctx1_` tokens, labeled passwords, EVM `0x` 40-hex addresses, labeled PINs, and 12–24 word mnemonic seed phrases before returning `context_markdown`, `delta`, or `done`.
4. **Bounded Concurrency**: `GatewayAskManager` caps concurrent active `/v1/ask` jobs at `max_ask_inflight` (default `4`), returning `429 BUSY` + `spoken_hint` when saturated so `/v1/context` and desktop console remain responsive.
5. **Per-Tenant Session Isolation**: Multi-turn history is keyed by `(principal.uid, session_id)`, preventing cross-device context leakage.

---

## 6. Reference Client Integration Patterns

1. **Thin Voice Client (Single Request)**:
   - `POST /v1/ask` with `Accept: application/json`, `stream: false`, `allow_async_handoff: false`. Reads `answer_speech` and feeds TTS directly.
2. **Streaming Proactive Assistant (e.g., EVA S31)**:
   - Connect `POST /v1/ask` (SSE, `sync_deadline_ms: 6000`, `allow_async_handoff: true`).
   - On `ack` (`eta_ms > 700` or `phase == "thinking"`): emit `tool.wait` and speak `spoken_hint` in the same audio turn.
   - On `delta`: feed `speech_text` to streaming TTS.
   - On `handoff`: speak `spoken_hint`, close Turn 1 cleanly (`rad`), and subscribe to `stream_url` (`GET /v1/jobs/{id}/events`) in the background. When `done` arrives, arbitrate floor (`audio.proactive.offer`) and speak `answer_speech`.
   - On user cancel ("算了"): call `DELETE /v1/jobs/{id}`.
3. **LLM-Equipped Agent Client**:
   - Call `GET /v1/capabilities` to inspect `vaults` + `domain_profile`, then query `POST /v1/context` (including `vaults: ["auto"]` or remote vaults when `kb:remote_proxy` is granted).
