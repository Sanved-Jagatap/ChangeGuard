# HTTP API

FastAPI app: `uvicorn changeguard.api.main:app`. Interactive docs at `/docs`. The API is a thin layer over the service; all approval, hash, stale-state and idempotency rules live in the service and database, not in the handlers (`tests/test_api.py` proves them at HTTP level).

## Authentication and roles
Send `X-API-Token: <token>`. Tokens come from `CG_DEMO_TOKENS="user:role:token,..."` (static demo tokens, not a production identity system). No token = anonymous role (`CG_ANONYMOUS_ROLE`, default `viewer`). A bad token is `401`.

| Role | Permissions |
|---|---|
| viewer | read |
| analyst | read, submit, investigate |
| reviewer | read, submit, investigate, decide, execute |
| admin | read, submit, investigate, decide, execute, reset |

The agent has no token and no endpoint of its own: it can only draft proposals. Approving and executing require a human reviewer/admin token. `POST /admin/reset` additionally requires `CG_ALLOW_RESET=1`.

### Token handling and deployment

The current token mechanism is intended for local/demo use.

- Do not commit API tokens or `.env` files.
- Do not expose tokens in logs, screenshots or public repositories.
- Use HTTPS when accessing the API outside localhost.
- Rotate any token that may have been exposed.
- Use securely managed secrets instead of development fallbacks.

Before public deployment, replace static demo-token authentication
with an appropriate production identity solution and review
anonymous read access.
## Endpoints
| Method / path | Role | Notes |
|---|---|---|
| GET /health | any | provider, model, `config_source` (no secrets) |
| GET /whoami | any | resolved user and role |
| GET /scenarios | any | demo scenarios |
| POST /changes | analyst | optional `Idempotency-Key` header: same key + same body returns the original change |
| GET /changes, /changes/{id} | any | |
| POST /changes/{id}/runs | analyst | starts an investigation; per-IP limit 6 per 60 s (in-memory) |
| GET /changes/{id}/runs, /runs/{id}, /runs/{id}/steps | any | trace of every step |
| GET /changes/{id}/actions | any | proposed actions with payload hash |
| POST /actions/{id}/decision | reviewer | body binds the decision to the payload hash |
| POST /actions/{id}/execute | reviewer | requires an approval for the exact hash; re-validates state; idempotent |
| GET /audit, /quality, /bench/published | any | append-only audit log; quality metrics; published benchmark |
| POST /admin/reset | admin + `CG_ALLOW_RESET=1` | demo reset only |

## Error mapping
| Status | Meaning |
|---|---|
| 401 | invalid token |
| 403 | role lacks permission |
| 404 | action not found (deliberately the same for unauthorized probing of unknown ids) |
| 409 | approval error: not approved, hash mismatch, stale state, already decided |
| 422 | validation error (including an unknown `change_id`) |
| 429 | rate limit or run budget exceeded |
| 503 | upstream LLM error (e.g. provider "high demand"); retries are bounded |

## Lifecycle example (isolated demo DB only)
```bash
curl -H "X-API-Token: $ANALYST" -X POST localhost:8000/changes/CHG-1/runs
curl -H "X-API-Token: $REVIEWER" localhost:8000/changes/CHG-1/actions        # read-only
curl -H "X-API-Token: $REVIEWER" -H "Content-Type: application/json" \
     -d '{"decision":"approve","payload_hash":"<hash from the action>"}' \
     localhost:8000/actions/ACT-XXXX/decision
curl -H "X-API-Token: $REVIEWER" -X POST localhost:8000/actions/ACT-XXXX/execute
```
Executing without an approval returns 409 and writes nothing, whoever calls it. Execution only touches sandbox tables and never contacts suppliers.

## Limitations
Static tokens; anonymous read access to changes, audit and quality; in-memory single-process rate limiter that is proxy-unaware; unknown `change_id` returns 422 rather than 404.
