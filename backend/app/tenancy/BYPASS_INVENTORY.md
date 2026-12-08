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

## Wave 2 — explicit `tenant_bypass(...)` sites (enforcement mode)

`app.tenancy.filter.TENANCY_ENFORCE` now defaults to **True**: any tenant-model query issued
without a `TenantContext` raises `TENANCY_CONTEXT_MISSING`. The only sanctioned escape hatch is
`app.tenancy.context.tenant_bypass(reason)`. Every use is recorded here and must be grep-able
(`grep -rn "tenant_bypass(" app`). A bypass is legitimate only where the query must run
*before* a tenant can be known, or must deliberately span tenants.

| Location | Function | Reason |
|----------|----------|--------|
| `app/auth/service.py` | `login` | Resolve the global user handle + session before a tenant (organization) is chosen. |
| `app/auth/service.py` | `authenticate` | Resolve a session token to a principal before the tenant is known; the context is set immediately afterwards by the caller. |
| `app/auth/service.py` | `switch_organization` | Move the current session to another organization the account belongs to; the membership lookup deliberately crosses tenants. |
| `app/auth/service.py` | `list_organizations` | List every ACTIVE membership of the authenticated account across tenants; the query is explicitly bounded by that account's `account_id`. |
| `app/tenancy/provisioning.py` | `provision_account_organization` | Bootstrap a brand-new account + organization graph; the org row does not exist yet. |
| `app/tenancy/provisioning.py` | `create_organization_for_account` | Add an organization to an existing account: the new tenant does not exist yet and the write is bounded by the authenticated `account_id`. |
| `app/auth/seed.py` | `seed` | Bootstrap the default organization, roles, menus and admin user before any request/tenant exists. |
| `app/auth/signup_router.py` | `accept_invitation` | Resolve an invitation token to its tenant before a context exists. |
| `app/files/service.py` | `load_signed` | An HMAC-signed download capability authorises a cross-tenant read; the signature binds the file id + expiry. |
| `app/agents/api_keys.py` | `authenticate_agent_key` | Resolve a bearer API key to its organization before any tenant context exists. |
| `app/runtime/service.py` | `interrupt_stale_runs` | Startup recovery must mark every tenant's orphaned runs INTERRUPTED; it only moves rows to a terminal state. |
| `app/jobs/dispatch.py` | `JobReconciler.run_due` | Scan/claim due jobs across every tenant; each claimed job then runs under its own organization. |
| `app/knowledge/indexing.py` | `IndexWorker.run_due` | Scan due index jobs across every tenant; each build checks its rows against the job's organization. |
| `app/billing/lifecycle.py` | `run_billing_tick` | Durable scheduler tick elects one runner via a watermark and enumerates every tenant; each transition is then applied scoped to that organization only. |
| `app/billing/manual.py` | `grant_plan` | Operator/CLI plan grant resolves the target tenant before any request context exists, then writes only that one organization's subscription. |
| `app/billing/reconcile_billing.py` | `reconcile_billing` | Read-only reconciliation of the usage ledger against counters/invoices; must span tenants and mutates nothing. |
| `app/billing/router.py` | `billing_webhook` | Provider delivery is authenticated by HMAC, not a tenant request; the signed event itself carries the `organization_id`. |
| `app/tenancy/purge.py` | `PurgeJobHandler._run` | A tenant-deletion purge job must reach every table of that one organization, including rows the acting request scope cannot see; the job payload carries the target `organizationId` and every step constrains its deletes to it. |
| `app/tenancy/router.py` | `export_account` | Account-level DSAR export resolves the global account row plus its organization memberships before any single tenant context applies; the caller is authenticated and only their own `account_id` is read. |
| `app/tenancy/router.py` | `erase_account` | Account erasure anonymises the global account row and every organization's `users` rows for that account; the caller is authenticated and only their own `account_id` is touched. |
| `app/tenancy/account_export.py` | `account_export_stream` | The account-level DSAR stream resolves every organization the subject belongs to and reads their own content in each; only the authenticated `account_id` is selected. |
| `app/jobs/tasks.py` | `_index_document` | A Celery worker has no request tenant: it resolves the job's `organization_id` before any context exists, then runs the job scoped to that one organization. |
| `app/observability/tenant_metrics.py` | `flush_tenant_metrics` | Drain the in-process buffer whose rows span every tenant; each upsert is keyed by its own `organization_id`. |
| `app/observability/tenant_metrics.py` | `purge_tenant_metrics` | Retention cleanup deletes expired metric windows across every tenant; the delete is bounded by `window_start`, not a tenant. |
| `app/mcp/rekey.py` | `rekey_tenant_secrets` | One-shot ops migration of legacy plaintext/sealed MCP secrets: it must reach every organization's `aigc_mcp` rows, and each row is written only back to its own organization. |
| `app/tenancy/secret_audit.py` | `audit_secrets` | Read-only audit that scans configuration columns for leftover plaintext secrets across every tenant; it mutates nothing and never prints a value. |
| `app/tenancy/secret_audit.py` | `fix_secrets` | One-shot ops repair of leftover plaintext (MCP, connector, custom tool, A2A) must reach every organization's configuration rows; each row is written only back to its own organization and the report is counts-only. |
| `app/tenancy/rekey.py` | `rekey_secrets` | Batch re-encryption walks every tenant's credential/query-review/content-check rows onto a new key version; each row keeps its own organization and the report contains counts and version labels only. |
| `app/tenancy/backup.py` | `backup_tenant` | Read exactly one organization's rows, files and checkpoints by explicit id to produce a per-tenant backup; every query filters on that `organization_id`. |
| `app/retention/cleanup.py` | `RetentionCleanupService.run` | Periodic platform-wide retention sweeps every tenant's expired rows and objects; each delete is bounded by the documented retention cutoff, aborts on referenced objects, and never exposes data. |

Runtime PostgreSQL RLS is *also* bypassed for these paths: `app/db.py` sets the transaction-local
GUC `app.tenant_bypass` to `on` whenever `current().is_bypass` is true, and each RLS policy on the
tenant tables permits access when that GUC is `on`. See migration `0029_tenant_rls.py`.

## Next steps

- **Wave 1‑D** – de‑globalize auth (password source → accounts)
- **Wave 1‑E** – close tenant isolation leaks (HMAC, data‑scope, background tasks)
- **Wave 1‑F** – add org columns to child tables
- **Wave 1‑G** – signup and invitations

After Wave 1‑G, revisit this inventory and ensure all sites are either properly constrained or documented with business‑valid reasons for bypass.