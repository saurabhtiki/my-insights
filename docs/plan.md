# Plan: Phase T1, tidy-up

Status: **done (2026-12-04)**: 7 new tests (1028 in all), ruff clean, `/code-review` done and fixed. Grill: 7 answers, all "yes".
Earlier plans: `docs/old_plans/` (D2 in `plan_phase_d2.md`, D1 in `plan_phase_d1.md`, …).

## Why
Small leftovers built up over the phases. Nothing new for the user; the code is cleaner and one security gap closes.

## Do
1. **Lint**: `tests/test_edge_query.py`: remove the unused `QuerySpec` import and the unused `labels`.
2. **Format**: `ruff format` the 4 test files (`test_edge_query`, `test_edge_views`, `test_edge_loading`, `test_phase_c2`).
3. **API import, DNS rebinding**: the address is checked, then looked up again on connect, so a server can answer
   "safe" first and "internal" second. Fix: look the host up once, check those addresses, and connect to the checked
   address (keeping the host name for HTTPS and the `Host` header). Same for each redirect.
4. **Old plans** moved to `docs/old_plans/` (done); links in `CLAUDE.md` and `project.md` point there.

## Not in this phase
- Splitting `checks.py` (3,856 lines).
- The 6 tests skipped without a real Postgres / MySQL server.
- transform-data and FinData.

## Tests
- A fake lookup that answers a public address, then `127.0.0.1`: the request still goes to the public one (or is refused).
- A redirect to a host that looks up to an internal address is refused.
- `ruff check` and `ruff format --check` clean; full suite passes.

## Done when
Tests pass, `/code-review` run and fixed, "Current phase" in `CLAUDE.md` updated, committed and pushed.

## Review fixes (after /code-review)
- Every checked address is tried in turn (as a connection by name does), not only the first.
- Through a proxy, the proxy looks the name up itself: noted as a `shortcut:` in `api_import.py` (refusing proxies
  would break sites that need one).
- The AI message now says "API_ALLOWED_HOSTS (also used for the AI service)" instead of a setting that doesn't exist.
