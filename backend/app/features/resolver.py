"""Feature resolution for one organization (SaaS Wave 2-B).

Priority is **deployment hard-disable > plan > organization override > default**.
The plan tier lives in a later wave; when ``plan`` is ``None`` it contributes no
constraint at all. A plan that explicitly disables a feature cannot be re-enabled
by a per-organization override (test ``test_low_plan_override_cannot_enable`` locks
this), and a feature the plan includes is not narrowed by an override either. Resolved
maps are cached per organization; any override write must call
``invalidate_feature_cache`` so a stale value is never served.
"""
from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing import entitlements
from app.features.entities import OrganizationFeatureFlag

# Features a fresh deployment exposes unless the plan or operator narrows them.
# Defaults preserve the pre-Wave-2 behaviour: every feature that already had an
# entrypoint stays reachable; operators narrow with a hard-disable or an org override.
DEFAULT_FEATURES: dict[str, bool] = {
    'signup': True,
    'invitations': True,
    'files': True,
    'knowledge': True,
    'workflows': True,
    'media': True,
    'mcp': True,
    'sandbox': True,
}

# Empty by default. Operators may hard-disable a feature for the whole deployment;
# nothing below this line can turn it back on.
DEPLOYMENT_HARD_DISABLED: frozenset[str] = frozenset()

_cache: dict[str, dict[str, bool]] = {}


class FeatureResolver:
    """Combine deployment, plan, organization and default feature decisions."""

    def __init__(
        self,
        flags: Iterable[OrganizationFeatureFlag],
        *,
        plan: Mapping[str, bool] | None = None,
        hard_disabled: Iterable[str] | None = None,
        defaults: Mapping[str, bool] | None = None,
    ) -> None:
        self._flags = list(flags)
        self._plan = dict(plan) if plan is not None else None
        self._hard = frozenset(
            DEPLOYMENT_HARD_DISABLED if hard_disabled is None else hard_disabled
        )
        self._defaults = dict(DEFAULT_FEATURES if defaults is None else defaults)

    def effective(self) -> dict[str, bool]:
        """Resolve the effective feature map for the organization.

        Apply the layers from weakest to strongest: defaults, then organization
        overrides, then the plan, then the deployment hard-disable last. Writing the
        plan over the overrides is what makes a plan a ceiling *and* a floor: a low
        plan cannot be upgraded by an override, and a plan that includes a feature is
        not silently narrowed by one.
        """
        result = dict(self._defaults)

        # 1. Organization overrides sit above bare defaults.
        for flag in self._flags:
            if flag.feature_key in self._hard:
                continue
            result[flag.feature_key] = bool(flag.enabled)

        # 2. The plan outranks organization overrides: it wins in both directions.
        if self._plan:
            for key, value in self._plan.items():
                if key in self._hard:
                    continue
                result[key] = bool(value)

        # 3. Deployment hard-disable is absolute: re-apply it last.
        for key in self._hard:
            result[key] = False
        return result

    def is_enabled(self, feature_key: str) -> bool:
        return self.effective().get(feature_key, False)


_UNSET = object()


async def resolve_features(
    db: AsyncSession,
    organization_id: str,
    *,
    plan: Mapping[str, bool] | None | object = _UNSET,
    hard_disabled: Iterable[str] | None = None,
    use_cache: bool = True,
) -> dict[str, bool]:
    """Return the effective feature map for ``organization_id``.

    When ``plan`` is not supplied the plan in force (Wave 3 subscriptions) is looked up
    through :func:`app.billing.entitlements.plan_features`, so the two request-path
    call sites read the tenant's plan without every endpoint doing its own query. The
    resolved map is cached per organization; a subscription change invalidates it (see
    ``app.tenancy.provisioning``).

    Caching is only safe for the normal (plan-from-subscription, no hard-disable) path;
    callers passing an explicit ``plan``/``hard_disabled`` override bypass the cache.
    """
    explicit = plan is not _UNSET
    cacheable = use_cache and hard_disabled is None and (not explicit or plan is None)
    if cacheable and organization_id in _cache:
        return dict(_cache[organization_id])

    if not explicit:
        plan = await entitlements.plan_features(db, organization_id)
    flags = list(await db.scalars(select(OrganizationFeatureFlag).where(
        OrganizationFeatureFlag.organization_id == organization_id,
    )))
    resolved = FeatureResolver(flags, plan=plan, hard_disabled=hard_disabled).effective()
    if cacheable:
        _cache[organization_id] = dict(resolved)
    return resolved


def invalidate_feature_cache(organization_id: str) -> None:
    """Drop the cached feature map for one organization."""
    _cache.pop(organization_id, None)


def clear_feature_cache() -> None:
    """Drop every cached feature map (tests and operator reloads)."""
    _cache.clear()


async def set_feature_override(
    db: AsyncSession,
    organization_id: str,
    feature_key: str,
    *,
    enabled: bool,
    limit_value: int | None = None,
) -> OrganizationFeatureFlag:
    """Upsert one organization override and invalidate its cached map."""
    flag = await db.scalar(select(OrganizationFeatureFlag).where(
        OrganizationFeatureFlag.organization_id == organization_id,
        OrganizationFeatureFlag.feature_key == feature_key,
    ))
    if flag is None:
        flag = OrganizationFeatureFlag(
            organization_id=organization_id, feature_key=feature_key, enabled=enabled,
            limit_value=limit_value,
        )
        db.add(flag)
    else:
        flag.enabled = enabled
        flag.limit_value = limit_value
    await db.flush()
    invalidate_feature_cache(organization_id)
    return flag