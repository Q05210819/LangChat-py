"""Idempotent menu / role-grant reconciliation for existing databases (M7).

``seed()`` only grants the initial menu set to *newly created* roles, so an
existing installation never picks up menus that were added (or reshaped) in a
later milestone. This script computes the delta between the desired catalog in
:mod:`app.auth.seed` and what is actually stored, then — only when ``--apply`` is
passed — inserts the missing menus / role grants and patches the managed fields
of known menus.

It defaults to a dry run: nothing is written unless ``--apply`` is supplied.
Re-running it is safe; once the database matches the desired state it reports no
changes.

Usage::

    python -m app.auth.seed_reconcile            # dry run, prints the plan
    python -m app.auth.seed_reconcile --apply    # commit the plan
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import Menu, Role, RoleMenu
from app.auth.seed import _MENU_DATA, _ROLE_MENUS
from app.db import Database
from app.settings import Settings

# (attribute on Menu, index in the _MENU_DATA tuple)
_MENU_FIELDS = (
    ("name", 1),
    ("parent_id", 2),
    ("path", 3),
    ("perms", 4),
    ("type", 5),
    ("order_no", 6),
    ("icon", 7),
    ("component", 8),
    ("is_disabled", 9),
)


def _desired_menu(tuple_row) -> dict:
    menu_id, name, parent_id, path, perms, menu_type, order_no, icon, component, disabled = tuple_row
    return {
        "id": menu_id,
        "name": name,
        "parent_id": parent_id,
        "path": path,
        "perms": perms,
        "type": menu_type,
        "order_no": order_no,
        "icon": icon,
        "component": component,
        "is_disabled": disabled,
        "is_ext": False,
        "is_keepalive": menu_id != "menu_datasource_detail",
        "is_show": menu_id != "menu_datasource_detail",
    }


async def _plan(db: AsyncSession, organization_id: str) -> tuple[list[str], list]:
    """Return (human-readable plan, pending ORM operations)."""
    changes: list[str] = []
    pending: list = []

    existing_menus = {
        menu.id: menu
        for menu in await db.scalars(
            select(Menu).where(Menu.organization_id == organization_id)
        )
    }

    for tuple_row in _MENU_DATA:
        desired = _desired_menu(tuple_row)
        menu = existing_menus.get(desired["id"])
        if menu is None:
            pending.append(("create_menu", desired))
            changes.append(f"+ menu {desired['id']} ({desired['name']})")
            continue
        diffs = [
            (attr, getattr(menu, attr), desired[attr])
            for attr, _ in _MENU_FIELDS
            if getattr(menu, attr) != desired[attr]
        ]
        if diffs:
            pending.append(("update_menu", (menu, diffs)))
            for attr, old, new in diffs:
                changes.append(f"~ menu {desired['id']}.{attr}: {old!r} -> {new!r}")

    menu_ids = {row[0] for row in _MENU_DATA}
    roles = {
        role.id: role
        for role in await db.scalars(
            select(Role).where(Role.organization_id == organization_id)
        )
    }
    existing_grants = {
        (rm.role_id, rm.menu_id)
        for rm in await db.scalars(
            select(RoleMenu).where(RoleMenu.role_id.in_(list(roles.keys()) or [""]))
        )
    }
    for role_id, role_menus in _ROLE_MENUS.items():
        if role_id not in roles:
            changes.append(f"! role {role_id} missing, skipped")
            continue
        for menu_id in role_menus:
            if menu_id not in menu_ids:
                changes.append(f"! menu {menu_id} referenced by {role_id} is not defined")
                continue
            if (role_id, menu_id) not in existing_grants:
                pending.append(("create_grant", (role_id, menu_id)))
                changes.append(f"+ grant {role_id} <- {menu_id}")

    return changes, pending


async def reconcile(db: AsyncSession, settings: Settings, *, apply: bool) -> list[str]:
    organization_id = settings.default_organization_id
    changes, pending = await _plan(db, organization_id)
    if not apply:
        return changes

    for action, payload in pending:
        if action == "create_menu":
            db.add(Menu(organization_id=organization_id, creator="system", updater="system", **payload))
        elif action == "update_menu":
            menu, diffs = payload
            for attr, _old, new in diffs:
                setattr(menu, attr, new)
        elif action == "create_grant":
            role_id, menu_id = payload
            db.add(RoleMenu(
                organization_id=organization_id, role_id=role_id, menu_id=menu_id,
            ))
    await db.flush()
    return changes


async def run(apply: bool) -> None:
    settings = Settings()
    database = Database(settings)
    session = database.sessions()
    try:
        async with session.begin():
            changes = await reconcile(session, settings, apply=apply)
        mode = "APPLIED" if apply else "DRY-RUN"
        if not changes:
            print(f"[{mode}] no changes; database already reconciled")
            return
        print(f"[{mode}] {len(changes)} change(s):")
        for line in changes:
            print(f"  {line}")
        if not apply:
            print("\nRe-run with --apply to commit these changes.")
    finally:
        await session.close()
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="commit the planned changes (default: dry run)",
    )
    args = parser.parse_args()
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(run(args.apply), loop_factory=loop_factory)


if __name__ == "__main__":
    main()
