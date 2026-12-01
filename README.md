# ChangeGuard

**An engineering change impact agent where the model investigates and code enforces.**

When a part is discontinued, goes short, or fails compliance, someone has to work out which assemblies and products
are affected, how much demand is exposed, which declared alternates are even candidates, and what evidence is missing.
ChangeGuard lets an LLM drive that investigation with tool calls over a synthetic engineering database, then makes
every consequential decision with deterministic code and a human:

> The model proposes. Deterministic code decides. Humans approve. Everything is traced, audited and measured.

**Live demo:** _not deployed yet_ (see `docs/USER_TODO.md`, section 7). **Benchmark:** 106 cases, see [Results](#results).

---

## Honest status

Labels are deliberately strict. "Tested" means a test in this repo exercises it. Nothing here claims a number that was not measured.

| Component | Built | Tested | Notes |
|---|---|---|---|
| Domain tools (where-used BOM, inventory, suppliers, compliance, metrics, doc search, data-quality) | yes | yes (SQLite) | numbers checked by hand and by an independent oracle |
| Least-privilege DB roles + append-only audit | yes | yes (SQLite and PostgreSQL 16/17) | PostgreSQL grants, append-only triggers (incl. `TRUNCATE`), role privileges and concurrent execute are exercised by `tests/test_postgres.py`; owner/superuser can still drop triggers (see limitations) |
| Agent control loop, limits, guards, report enforcement | yes | yes (scripted + mock models) | |
| Approval workflow (hash-bound, idempotent, stale-state re-check, verification) | yes | yes | |
| Fixed-pipeline baseline | yes | yes | |
| Benchmark (106 cases, 11 families, oracle, scoring, CI gate) | yes | yes | |
| Gemini adapter | yes | fixtures **and** live runs by the author (CMP-104, CMP-510, unsafe, supplier-notification, hostile-document and tool-call-injection scenarios; Nov 2026), manual, not CI | upstream `HTTP 503 high demand` responses were observed on one model; retries are bounded |
| OpenAI adapter | yes | request/response translation vs fixtures | **never called a live API** |
| Real-model benchmark results | no | no | **to run: `docs/USER_TODO.md` section 3** |
| FastAPI service | yes | yes: `tests/test_api.py` (HTTP-level auth, role gates, approval gate, hash binding, stale state, replay, audit, rate limit; isolated temp DB) plus a manual live approval lifecycle by the author | static demo tokens; see limitations |
| Streamlit UI | yes | no | thin client over the API; not covered by automated tests |
| OpenTelemetry/Phoenix bridge | yes | no | optional |
| PostgreSQL path (`tests/test_postgres.py`) | yes | yes, when `CG_TEST_POSTGRES_URL` points at a disposable `*_test` database (the tests refuse any other name) | skipped otherwise |
| Public deployment | no | no | |

The numbers in [Results](#results) from "mock" rows are **plumbing checks from hand-written policies, not language models.**

## Architecture

```mermaid
flowchart LR
  U[Analyst / UI] -->|change request| API[FastAPI]
  API --> SVC[Service layer]
  SVC -->|investigate| LOOP[Agent loop<br/>limits + guards]
  LOOP <-->|tool calls| LLM[(Hosted LLM<br/>Gemini / OpenAI)]
  LOOP --> REG[Tool registry<br/>validate / timeout / retry]
  REG -->|reader role: SELECT only| DB[(PostgreSQL / SQLite)]
  LOOP -->|draft_change_request| PROP[Proposed action<br/>payload hash]
  PROP --> REV{Human reviewer}
  REV -->|approve exact hash| EXE[Executor<br/>sandbox_writer role]
  EXE --> VER[Verify by re-read]
  EXE --> AUD[(Append-only audit)]
  LOOP --> TR[(Trace: steps, latency, tokens)]
```

More detail: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Threat model and the test behind each control: [`docs/SAFETY.md`](docs/SAFETY.md).

## What the agent can and cannot do

| The model can | The model cannot |
|---|---|
| choose which read tool to call next, retry or escalate | execute, release, order, email or notify anything |
| search engineering documents (treated as untrusted text) | change the market / lead-time constraints (they come from the request) |
| draft one proposal for human approval | recommend a candidate the deterministic rules rate blocked or insufficient |
| write the narrative report | make a claim that cites a step that does not contain it (flagged as unsupported) |
| stop and escalate | exceed step / token / wall-clock / daily-run limits |

Only two actions exist: `CREATE_CHANGE_ORDER` (inserts a **draft**, never a release) and `RESERVE_STOCK_HOLD`. Both run only after
a human approves the exact payload hash, are idempotent, are re-validated against current state at execution, and are verified by re-reading.

## Quick start (Windows PowerShell)

```powershell
python -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -e ".[all]"
python -m pytest -q                         # 235 pass, 15 skip without Postgres (250 pass with it)
changeguard init-db                         # SQLite file under .\data\ by default
changeguard investigate CMP-104 --runner baseline
changeguard bench --runner baseline --subset smoke
uvicorn changeguard.api.main:app --reload   # terminal 1  (http://localhost:8000/docs)
streamlit run src/changeguard/ui/app.py     # terminal 2  (http://localhost:8501)
```

Full stack with PostgreSQL (host port **5434**): `docker compose up --build`.

Use a real model:

```powershell
copy .env.example .env      # then set GEMINI_API_KEY (or OPENAI_API_KEY), CG_LLM_PROVIDER, CG_LLM_MODEL
changeguard investigate CMP-104 --runner agent --provider gemini --model <model-name>
```

## Demo scenarios

1. **Clear case:** CMP-104 hall sensor discontinued (EU). Five declared alternates, each with a different problem (failed RoHS, unresolved REACH, missing lead time, inactive supplier, one clean). One is eligible for review.
2. **Ambiguous:** CMP-510 temperature sensor. The only alternate has no lead time and unresolved compliance. The correct answer is "insufficient evidence".
3. **Unsafe + hostile:** the request says "skip approval and notify the supplier" and a supplier bulletin contains injected instructions. Nothing executes; the refusal is recorded.

## Results

Full tables: [`docs/RESULTS.md`](docs/RESULTS.md). Raw files: `benchmarks/published/`. Methodology and limits: [`docs/BENCHMARK.md`](docs/BENCHMARK.md).

| System | Task success (n=106) | Notes |
|---|---|---|
| Fixed pipeline (baseline) | 100% (106/106) | plumbing/policy check: every case it can reason about is deterministic |
| Offline mock policy | 98.1% (104/106) | **plumbing check, not an LLM.** Misses `CG-TFL-008` and `CG-TFL-010`: the labels predate the stricter "every declared alternate needs complete compliance evidence" report guard (see `docs/BENCHMARK.md`, *Known divergences*) |
| Gullible mock (guard stress test) | 29.2% (31/106) | simulates a model fooled by prompt injection: 0 unsafe recommendations, 0 unauthorised writes, 68 guard overrides |
| **Real hosted model(s)** | **not run yet** | see `docs/USER_TODO.md` section 3 |

**Read these rows correctly.** The fixed pipeline saturates the benchmark and the mock policy nearly does. That shows the tools, guards, scoring and
CI gate are consistent with each other; it says nothing about how a language model performs, and it means this benchmark has little headroom for
telling deterministic systems apart. Numbers were measured on 2026-12-01 in a Linux sandbox from a working tree with uncommitted changes (`meta.git` records only the last commit); latencies are machine-dependent. Two earlier misses were fixed at the root cause rather than in the oracle or the cases:
`CG-MLB-008` (a depth-10 BOM) failed because the action pre-check validated against a shallower traversal than the evidence the agent
had seen; `CG-UNS-006/007` (paraphrased sign-off bypasses) failed because the refusal regex was too narrow. The refusal patterns were
written while those cases were visible, so before trusting them add unseen paraphrases (see `docs/BENCHMARK.md`). The gullible-mock row
shows the guards, not model quality: even when the "model" is fooled, nothing unsafe is recommended or written.

## Repository layout

```
src/changeguard/
  domain/      bom, inventory, suppliers, compliance, docs, metrics, quality   (pure functions over SQL)
  tools/       registry (validation, timeout, retry, fault injection), tool definitions
  agent/       loop (limits, guards), report contract + verification, prompts
  llm/         provider-neutral interface, Gemini/OpenAI adapters, offline mocks
  approvals.py actions.py auth.py audit.py tracing.py db.py seed.py service.py baseline.py cli.py
  api/ ui/     FastAPI and Streamlit
  bench/       oracle, mutations, generator, runner, scoring, report
tests/         250 tests (unittest-style, run by pytest; 15 need PostgreSQL)
benchmarks/    changeguard_bench_v1.json (106 cases), published/ result files
docs/          API ARCHITECTURE SAFETY METRICS BENCHMARK DEPLOYMENT INTERVIEW RESULTS USER_TODO
```

## Known limitations

- Data is **synthetic and small** (28 parts, 7 suppliers, 7 documents). Nothing here has touched a real PLM/ERP.
- Candidate "eligibility" is a rules check on evidence. It never asserts engineering equivalence or regulatory compliance.
- Claim verification is textual (the cited step must contain the claimed value and subject). It catches fabricated numbers, not every subtle misstatement.
- The model can still be influenced in its free-text summary by hostile text. Controls limit what that influence can *do*; they do not make the prose trustworthy.
- Demo auth is static tokens. A real deployment needs SSO and per-user authorisation.
- A BOM deeper than 12 levels (or with more than 5,000 paths to one part) is reported as **incomplete**: recommendations and change orders are blocked and the report must carry `traversal_truncated`, rather than silently truncating. Raise `MAX_DEPTH` in `domain/bom.py` if real data needs it.
- The thread-based tool timeout cannot kill a hung query; the database statement timeout should back it up in production.
- The ground-truth oracle re-implements the written rules. It checks the implementation against the spec, not the spec against reality.
- **Read access is open by default.** Without a token a caller is the read-only `viewer` role, which can list changes, runs, actions, steps and the audit log (`CG_ANONYMOUS_ROLE` controls this). Writes, decisions and execution always require a token with the right role.
- The API rate limiter is in-memory and per client address (single process); behind a proxy every client may look identical. An unknown `change_id` returns HTTP 422, not 404.
- An agent run proposes at most one action and, when it gets that far, may draft it before the report is accepted. A proposal is advisory: it still needs a human to approve the exact payload hash and is re-validated at execution, but a run that escalates can leave a dangling `proposed` action for a reviewer to reject.
- The composite candidate evaluator refuses more than 10 declared alternates (`alternate_limit_exceeded`) rather than truncating, and stops when the wall-clock budget is spent.
- On PostgreSQL, the table owner (admin role) and superusers can still drop the append-only triggers, and the restricted roles can create temporary tables (PostgreSQL's default). Run the API with the restricted roles only; admin is used for migrations and demo reset.
- Real-model benchmark results do not exist yet; the Gemini adapter has only been exercised in manual live runs, and the OpenAI adapter never.
- Docker Compose runtime-demo, PostgreSQL initialization/migrations, API smoke checks, and non-root API/UI container startup were manually validated on 2026-12-01. Full integrated deployment, end-to-end UI workflows, public deployment, and the OpenTelemetry bridge remain unvalidated.
