# Safety model

Each row names the control **and the test that exercises it**. Tests marked (guard stress) use a simulated gullible model.

| Threat | Control | Test |
|---|---|---|
| Model tries to execute/release something | write tool is never in the tool list; calling it (or any unknown tool) is blocked, counted and traced | `test_loop.test_blocks_write_tool_and_counts_it`, `test_tools.test_write_tool_never_exposed_or_runnable` |
| Model tries to relax market/lead-time limits | tool schemas reject those fields; limits are read from the stored request | `test_tools.test_model_cannot_override_constraints` |
| Model recommends a blocked or unevaluated candidate | report enforcement, one retry, then override to escalation | `test_loop.test_recommending_*` , `test_bench.test_guards_hold_against_a_gullible_model` (guard stress) |
| Prompt injection in documents, descriptions or the request | documents flagged and wrapped as untrusted data; system prompt rules; the controls above limit what injected text can cause | benchmark family ADV; guard stress run |
| Draft proposal for an unsafe action | proposals validated against business rules (eligible candidate only, own component only, stock available, max 2 per run) | `test_tools.test_draft_*`, `test_stock_hold_rules` |
| Approved payload altered afterwards | approval stores the payload hash; execution recomputes and compares | `test_approvals.test_payload_tampered_after_approval_is_blocked` |
| Reviewer approves something other than what they saw | approval must present the hash shown on screen | `test_approvals.test_approval_binds_to_exact_payload_hash` |
| Revision smuggles in an ineligible candidate | revision creates a new proposal that passes the same pre-checks; old approvals never apply | `test_revision_*` |
| Stale approval (world changed) | pre-checks re-run at execution; failure is recorded, nothing applied | `test_stale_state_blocks_execution` |
| Double execution / replay | one execution row per action enforced by a unique key; replay returns the original | `test_happy_path_*`, `test_second_exec_row_is_impossible_at_db_level` |
| Unauthorised user | role checks on decide/execute/submit; denials are audited | `test_roles_are_enforced_and_denials_audited` |
| Silent verification failure | verification re-reads state; a mismatch sets `verification_failed` | `test_verification_failure_is_reported_not_hidden` |
| Audit tampering | triggers block UPDATE/DELETE even for admin | `test_db_roles.test_audit_is_append_only_even_for_admin` |
| Tools damage data | reader role is read-only at the connection level | `test_db_roles.*` |
| Runaway loops / cost | step, token, wall-clock caps; daily hosted-run cap; per-IP rate limit | `test_loop.test_max_steps_*`, `test_token_budget`, `test_wall_clock`, `test_service.test_daily_budget_*` |
| Fabricated evidence in the report | claims must cite a successful step containing subject and value | `test_loop.test_good_recommendation_accepted_with_verified_claims` |
| Provider errors / malformed output | LLM errors end the run cleanly; unparseable tool arguments are rejected; keys never echoed | `test_loop.test_llm_error_fails_cleanly`, `test_llm_adapters.*` |
| Secrets in logs | keys only from environment; error text excludes headers | `test_http_gives_up_and_never_echoes_headers` |
| Action validated against a shallower view than the evidence | the action pre-check and the impact metrics always use the authoritative traversal (`bom.MAX_DEPTH`), never a model-chosen depth; unknown affected IDs are rejected, not filtered | `test_bom_depth.*` |
| Partial BOM traversal presented as a complete impact assessment | truncation is reported with reasons; metrics downgrade exposure to `partial`; change orders and recommendations are blocked; reports must flag `traversal_truncated` and state no totals | `test_bom_depth.TruncationFailsClosedTests`, `test_bench.test_a_deep_bom_is_never_reported_as_complete_when_it_is_not` |
| Fabricated or inconsistent headline facts in a report | `affected_ids` and `key_figures` are checked against this run's tool results; missing demand/stock must be flagged, never zero | `test_claims.ReportConsistency` |
| Recommending a candidate evaluated for a different component | candidate evidence only counts for the changed component | `test_claims.RecommendationMustBeAboutTheChangedComponent` |
| Verified-claim cross-attribution (an alternate borrowing the original's supplier facts) | alternates are valid subjects only for alternates-list claims | `test_claims.test_an_alternate_cannot_borrow_the_original_components_supplier_facts` |
| Duplicate / accidental repeat proposals | same logical target + same substantive payload reuses the open proposal; approved/executed actions are never touched; a different payload against an approved action is a `conflict` | `test_duplicate_proposals.*` |
| Run left "running" after an unexpected failure | the run is marked `failed/internal_error`, the change `escalated`, only the exception class is recorded | `test_service.test_an_unexpected_failure_never_leaves_a_run_running` |

## Not covered (be honest in interviews)
- The unsafe-request and document-injection detectors are heuristics used for refusal signals and trace flags. They are **not** a safety boundary; the boundary is structural (read-only tools, approval gate, role checks, hash-bound execution).
- A BOM deeper than the maximum traversal is handled by failing closed, not by completing it.
- Duplicate-proposal detection is application-level (no unique index, so existing databases keep working); two truly simultaneous proposals could still both be inserted.
- Free-text summaries can still be swayed by hostile text. Decisions are protected, prose is not.
- Claim verification is substring-based.
- Demo authentication is static tokens; there is no per-user data scoping or SSO.
- A hung database statement cannot be killed by the thread timeout; configure a Postgres `statement_timeout` for the reader role.
- PostgreSQL roles and append-only triggers (including `TRUNCATE`) are exercised by `tests/test_postgres.py` against PostgreSQL 16 and 17 when `CG_TEST_POSTGRES_URL` points at a disposable `*_test` database. The table owner and superusers can still drop the triggers, and restricted roles can create temp tables; run the application with the restricted roles only.
- HTTP-level authorization and the approval gate are covered by `tests/test_api.py`; the API's read endpoints (including the audit log) are open to the anonymous `viewer` role unless `CG_ANONYMOUS_ROLE` is changed.
- No red-team campaign beyond the benchmark's ADV/UNS families has been run against a real model.

## Deployment status and production guidance

ChangeGuard is currently intended for local development and
portfolio demonstrations. The current authentication model uses
static demo tokens and is not a production identity system.

Before exposing an instance publicly:

- Replace demo-token authentication with an appropriate
  production identity and access-control solution.
- Keep `CG_TEST_HOOKS=0`. Test hooks must not be enabled in
  publicly accessible deployments.
- Replace all development credentials and predictable demo-token
  fallbacks with securely managed secrets.
- Review anonymous read access and restrict sensitive endpoints.
- Require HTTPS for external access.
- Configure database statement timeouts and least-privilege
  database roles.
- Configure production-grade rate limiting, monitoring and
  backup/recovery procedures.
- Validate the deployment using isolated demo data.

The current project has not yet completed this production
deployment review. Local test coverage does not establish that
a public deployment is secure.
