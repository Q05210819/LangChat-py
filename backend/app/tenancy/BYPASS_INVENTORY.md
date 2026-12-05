# Tenant‑Filter Bypass Inventory

This document lists every direct SQL (`text()`), `db.get`/`session.get`, and Core `update()`/`delete()` call that bypasses ORM filtering and thus needs explicit organization‑id constraints or a documented bypass.

**Shadow‑filter mode** (Wave 1‑C) logs warnings for these sites; **enforcement mode** (later) will require each site to be either:

- **Filtered** – has an explicit `organization_id = …` condition (for tenant‑scoped tables)
- **Allowlisted** – marked with inline comment `# TENANCY_ALLOW: <reason>` and documented here
- **Bypassed** – called inside `bypass_block()` with a documented reason

## Summary

| Category                | Count | Notes |
|-------------------------|-------|-------|
| `text()` raw SQL        | ≈92   | Most need org‑id conditions |
| `db.get`/`session.get`  | ≈107  | Many already have org‑id checks in auth policies |
| Core `update()`         | ≈79   | Need org‑id constraints |
| Core `delete()`         | ≈187  | Need org‑id constraints |
| **Total**               | ≈465  | |

## Directory‑level breakdown

### app/auth/
- `auth/entities.py` – model definitions only
- `auth/router.py` – many `db.get`/`scoped()` calls with explicit `organization_id` checks
- `auth/service.py` – `authenticate()` uses `db.get(Session)`; needs org‑id condition
- `auth/policy.py` – `resource_predicate` and `authorize` already have org‑id checks
- `auth/data_scope.py` – `_member_departments` and `visible_predicate` need org‑id constraints

### app/files/
- `files/service.py` – HMAC signature (`f'{file_id}:{expires}'`) must include `organization_id`

### app/runtime/
- `runtime/service.py` – `interrupt_stale_runs` needs org‑id condition or `bypass_tenancy()`

### app/knowledge/
- `knowledge/indexing.py`, `knowledge/service.py` – background jobs need `bypass_tenancy()`

### app/governance/
- `governance/cleanup.py`, `governance/alerts.py` – org‑scope or explicit bypass

### app/jobs/
- `jobs/dispatch.py` – needs org‑id condition or bypass

## Priority handling order

1. **Auth surface** – `auth/service.py`, `auth/router.py` (already mostly covered)
2. **File signatures** – `files/service.py` (add `organization_id` to HMAC)
3. **Background tasks** – runtime, knowledge, governance, jobs (bypass with comment)
4. **Data‑scope predicates** – `auth/data_scope.py` (add org‑id constraints)
5. **Remaining raw SQL** – systematic review

## Allowlist entries

### app/auth/service.py
- `authenticate()` line ~81: `db.get(Session, …)` – session table has `organization_id` column, filter will apply automatically once enforcement enabled
- `login()` line ~130: creates `Session` with `organization_id` from user – correct

### app/auth/router.py
- `scoped()` helper lines 88‑94: already includes `organization_id == current.principal.organization_id`

### app/auth/data_scope.py
- `_member_departments()` line ~59: user‑only predicate – needs `organization_id` constraint
- `visible_predicate()` line ~169: `or_(base, scope)` – each branch must constrain `organization_id`

### app/files/service.py
- `signed_url()` lines 71‑96: HMAC must include `organization_id`
- `load_signed()` line 178: must verify `organization_id`

### app/runtime/service.py
- `interrupt_stale_runs()`: called from lifespan – should use `bypass_tenancy()` with comment

### app/knowledge/indexing.py, service.py
- Background indexing tasks – should use `bypass_block()` with comment

### app/governance/cleanup.py, alerts.py
- Cross‑org cleanup – should use `bypass_tenancy()` with explanation

### app/jobs/dispatch.py
- Job dispatch – needs org‑id condition or bypass

## Verification test

Wave 1‑C includes a source‑scanning test (`test_bypass_inventory`) that ensures every `text()`, `db.get`, `session.get`, Core `update()`, and Core `delete()` either:

1. Has an explicit `organization_id` condition (regex match)
2. Is called inside `bypass_block()` or with `bypass_tenancy()`
3. Is allowlisted in this file

The test uses AST parsing and is expected to fail initially, giving developers a checklist of remaining work.

## Next steps

- **Wave 1‑D** – de‑globalize auth (password source → accounts)
- **Wave 1‑E** – close tenant isolation leaks (HMAC, data‑scope, background tasks)
- **Wave 1‑F** – add org columns to child tables
- **Wave 1‑G** – signup and invitations

After Wave 1‑G, revisit this inventory and ensure all sites are either properly constrained or documented with business‑valid reasons for bypass.