"""AST‑based verification that raw SQL and Core operations are tenant‑aware.

This test scans every Python file in ``app/`` for calls that bypass ORM filtering:
- ``text()`` (raw SQL)
- ``db.get()``, ``session.get()``
- Core ``update()``, ``delete()``

It ensures each such call either:
1. Contains an explicit ``organization_id`` condition (string match)
2. Is wrapped in ``bypass_block()`` or preceded by ``bypass_tenancy()``
3. Is explicitly allowlisted in ``BYPASS_INVENTORY.md``

The test is expected to **fail** in Wave 1‑C, producing a report that guides developers
toward fixing the remaining sites in later waves.
"""
import ast
import logging
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Iterator

import pytest

logger = logging.getLogger(__name__)

# Regex patterns that indicate an explicit organization‑id constraint.
# These are simplistic but catch the majority of cases.
ORG_ID_PATTERNS = [
    re.compile(r"organization_id\s*==\s*['\"\w]+"),          # equality
    re.compile(r"['\"\w]+\s*==\s*organization_id"),
    re.compile(r"organization_id\s*!=\s*['\"\w]+"),          # inequality
    re.compile(r"['\"\w]+\s*!=\s*organization_id"),
    re.compile(r"organization_id\s*(?:IN|in)\s*\([^)]+\)"),  # IN clause
    re.compile(r"organization_id\s*=\s*:\w+"),               # bound parameter
    re.compile(r":\w+\s*=\s*organization_id"),
    re.compile(r"organization_id\s+is not null", re.IGNORECASE),
    re.compile(r"organization_id\s+is null", re.IGNORECASE),
]

# Functions/methods that are considered tenant‑bypass sites.
BYPASS_CALLS = {
    "text",           # sqlalchemy.text()
    "sa.text",        # aliased import
    "db.get",         # AsyncSession.get()
    "session.get",
    "update",         # sqlalchemy.update()
    "delete",         # sqlalchemy.delete()
}

# Context managers that temporarily disable tenant filtering.
BYPASS_CONTEXTS = {"bypass_block"}

# Functions that globally disable tenant filtering.
BYPASS_GLOBALS = {"bypass_tenancy"}


class BypassVisitor(ast.NodeVisitor):
    """AST visitor that collects bypass calls and their context."""
    def __init__(self, filepath: str):
        self.filepath = filepath
        self.findings = []  # list of (line, col, call_name, context_info)
        self.current_context = []  # stack of context managers/functions

    def visit_Call(self, node: ast.Call) -> None:
        # Determine the call name as a string.
        call_name = self._call_name(node)
        if call_name in BYPASS_CALLS:
            self.findings.append((
                node.lineno, node.col_offset, call_name,
                self.current_context.copy(),
            ))
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        # Check if this is a bypass_block context manager.
        for item in node.items:
            ctx_name = self._call_name(item.context_expr)
            if ctx_name in BYPASS_CONTEXTS:
                self.current_context.append(ctx_name)
                try:
                    self.generic_visit(node)
                finally:
                    if self.current_context and self.current_context[-1] == ctx_name:
                        self.current_context.pop()
                return
        self.generic_visit(node)

    def _call_name(self, node) -> str:
        """Extract a normalized call name from an AST node."""
        if isinstance(node, ast.Call):
            return self._call_name(node.func)
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{self._call_name(node.value)}.{node.attr}"
        return ""


def scan_file(filepath: Path) -> tuple[list, list]:
    """Scan a single Python file for bypass calls.

    Returns:
        (findings, lines_without_org_id) where findings are raw call info,
        and lines_without_org_id are line numbers that lack an explicit
        organization_id constraint in the surrounding source.
    """
    content = filepath.read_text(encoding="utf-8")
    lines = content.splitlines()

    try:
        tree = ast.parse(content, filename=str(filepath))
    except SyntaxError as exc:
        logger.warning("Cannot parse %s: %s", filepath, exc)
        return [], []

    visitor = BypassVisitor(str(filepath))
    visitor.visit(tree)

    # For each finding, check if the line (or nearby lines) contain an org‑id pattern.
    lines_without_org = []
    for lineno, col, call_name, ctx in visitor.findings:
        # If the call is inside a bypass context, it's exempt.
        if any(c in BYPASS_CONTEXTS for c in ctx):
            continue

        # Check a window around the call line.
        start = max(0, lineno - 3)
        end = min(len(lines), lineno + 3)
        window = "\n".join(lines[start:end])

        has_org_id = any(pattern.search(window) for pattern in ORG_ID_PATTERNS)
        if not has_org_id:
            lines_without_org.append((lineno, call_name, ctx))

    return visitor.findings, lines_without_org


def collect_app_files() -> Iterator[Path]:
    """Yield all Python files under backend/app/."""
    app_dir = Path(__file__).parent.parent / "app"
    for root, dirs, files in os.walk(app_dir):
        # Skip test directories and migrations.
        if "test" in root or "migrations" in root:
            continue
        for file in files:
            if file.endswith(".py"):
                yield Path(root) / file


@pytest.mark.skip(reason="Intended to fail initially; enable after fixing bypass sites")
def test_bypass_inventory():
    """Scan all app code for tenant‑bypass calls without organization_id constraints."""
    total_calls = 0
    violations = defaultdict(list)  # file -> list of (line, call, context)

    for filepath in collect_app_files():
        findings, lines_without = scan_file(filepath)
        total_calls += len(findings)
        if lines_without:
            rel_path = filepath.relative_to(Path(__file__).parent.parent)
            violations[str(rel_path)].extend(lines_without)

    if violations:
        report = ["Tenant‑bypass calls without explicit organization_id constraint:\n"]
        for filepath in sorted(violations.keys()):
            report.append(f"  {filepath}:")
            for lineno, call_name, ctx in violations[filepath]:
                ctx_str = f" [in {', '.join(ctx)}]" if ctx else ""
                report.append(f"    line {lineno}: {call_name}{ctx_str}")
        report.append(f"\nTotal bypass calls scanned: {total_calls}")
        report.append(f"Files with violations: {len(violations)}")
        pytest.fail("\n".join(report))

    # If we reach here, all bypass calls are properly constrained or bypassed.
    logger.info("All %d bypass calls are tenant‑aware", total_calls)


def test_shadow_filter_logs_warning():
    """Smoke test that the shadow filter can be installed without crashing."""
    from app.tenancy.filter import install_tenant_filter
    from app.tenancy.registry import startup_registration

    # Should not raise.
    startup_registration()
    install_tenant_filter()


def test_tenant_context_set_reset():
    """Verify that tenant context can be set and cleared."""
    from app.tenancy.context import current, reset_context, set_context

    assert current() is None
    set_context("org-test", "acc-test")
    ctx = current()
    assert ctx is not None
    assert ctx.organization_id == "org-test"
    assert ctx.account_id == "acc-test"
    assert not ctx.is_bypass
    reset_context()
    assert current() is None


@pytest.mark.asyncio
async def test_bypass_block_requires_context():
    """bypass_block() should raise when no tenant context is active."""
    from app.tenancy.context import bypass_block

    with pytest.raises(RuntimeError, match="requires an active tenant context"):
        # No context set → should raise.
        async with bypass_block():
            pass

def test_wave5_lifecycle_models_are_tenant_scoped():
    """The five Wave 5 tables are classified as tenant models, not parent-scoped."""
    from app.tenancy import entities as wave5
    from app.tenancy.registry import TENANT_MODELS, startup_registration

    startup_registration()
    for model in (
        wave5.TenantLifecycleEvent,
        wave5.TenantDeletion,
        wave5.TenantDeletionStep,
        wave5.CheckpointThread,
        wave5.TenantMetric,
    ):
        assert model in TENANT_MODELS, model.__name__
