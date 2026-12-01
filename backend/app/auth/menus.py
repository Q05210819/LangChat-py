"""Pure menu projections matching the original frontend's tree and route contracts."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.auth.entities import Menu


_TREE_FIELDS = {
    "id": "id",
    "name": "name",
    "parentId": "parent_id",
    "path": "path",
    "perms": "perms",
    "type": "type",
    "orderNo": "order_no",
    "icon": "icon",
    "component": "component",
    "isDisabled": "is_disabled",
    "isExt": "is_ext",
    "isKeepalive": "is_keepalive",
    "isShow": "is_show",
    "creator": "creator",
    "updater": "updater",
    "createTime": "create_time",
    "updateTime": "update_time",
}


def _ordered(menus: Iterable[Menu]) -> list[Menu]:
    return sorted(menus, key=lambda menu: (menu.order_no or 0, menu.name or ""))


def menu_tree(
    menus: Iterable[Menu], keyword: str | None = None, type_filter: str | None = None
) -> list[dict[str, Any]]:
    """Filter by name/path/permission/component and retain each match's ancestors."""
    ordered = _ordered(menus)
    query = (keyword or "").strip().lower()
    if query or (type_filter and type_filter.strip()):
        by_id = {menu.id: menu for menu in ordered}
        selected = set()
        for menu in ordered:
            if type_filter and type_filter.strip() and menu.type != type_filter:
                continue
            if query and not any(
                query in (value or "").lower()
                for value in (menu.name, menu.path, menu.perms, menu.component)
            ):
                continue
            current = menu
            # A malformed parent cycle must not hang a management query.
            while current is not None and current.id not in selected:
                selected.add(current.id)
                current = by_id.get(current.parent_id)
        ordered = [menu for menu in ordered if menu.id in selected]

    nodes = {
        menu.id: {
            **{key: getattr(menu, field) for key, field in _TREE_FIELDS.items()},
            "children": [],
        }
        for menu in ordered
    }
    roots = []
    for menu in ordered:
        parent = nodes.get(menu.parent_id)
        (parent["children"] if parent is not None else roots).append(nodes[menu.id])
    return roots


def _route_path(path: str | None) -> str | None:
    if path == "/langchat/auth" or (path or "").startswith("/langchat/auth/"):
        return "/permissions" + path[len("/langchat/auth") :]
    if (path or "").startswith("/langchat/"):
        return path[len("/langchat") :]
    return path


def access_routes(menus: Iterable[Menu]) -> list[dict[str, Any]]:
    """Project authorized menus plus ancestors into routes; never resolve grants here."""
    ordered = _ordered(
        menu for menu in menus if menu.type != "BUTTON" and not menu.is_disabled
    )
    by_id = {menu.id: menu for menu in ordered}
    parent_ids = {menu.parent_id for menu in ordered}
    routes = {}
    for menu in ordered:
        # Legacy BasicLayout roots were containers; their children become roots.
        if (
            not (menu.parent_id or "").strip()
            and menu.type != "CATALOG"
            and menu.component == "BasicLayout"
            and menu.id in parent_ids
        ):
            continue
        routes[menu.id] = {
            "children": [],
            "component": (
                "BasicLayout"
                if menu.type == "CATALOG" or not (menu.component or "").strip()
                else menu.component
            ),
            "meta": {
                "activePath": None,
                "hideInMenu": menu.is_show is False,
                "icon": menu.icon,
                "keepAlive": bool(menu.is_keepalive),
                "link": menu.path if menu.is_ext else None,
                "openInNewWindow": bool(menu.is_ext),
                "order": menu.order_no,
                "title": menu.name,
            },
            "name": menu.id,
            "path": _route_path(menu.path),
            "redirect": None,
        }

    roots = []
    for menu in ordered:
        route = routes.get(menu.id)
        if route is None:
            continue
        parent = by_id.get(menu.parent_id)
        if parent is not None and parent.type == "CATALOG" and parent.id in routes:
            routes[parent.id]["children"].append(route)
        else:
            if parent is not None and not menu.is_show:
                route["meta"]["activePath"] = _route_path(parent.path)
            roots.append(route)
    return roots
