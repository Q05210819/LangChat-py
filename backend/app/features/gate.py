"""Feature-gate dependencies for request entrypoints (SaaS Wave 2-B).

Entrypoints that expose a feature call :func:`require_feature` so an organization
whose plan or overrides disable the feature is rejected with ``FEATURE_DISABLED``
(HTTP 403) before any work happens. Resolution is cached per organization; override
writes call :func:`app.features.resolver.invalidate_feature_cache`.
"""
from app.api.errors import PlatformError
from app.auth.router import DB, Current
from app.features.resolver import (
    DEFAULT_FEATURES,
    DEPLOYMENT_HARD_DISABLED,
    resolve_features,
)


def deployment_feature_enabled(feature_key: str) -> bool:
    """Return the deployment-wide default, ignoring any organization.

    Used by endpoints that run before a tenant exists (signup): there is no
    organization to consult, so only the defaults and the operator hard-disable apply.
    """
    if feature_key in DEPLOYMENT_HARD_DISABLED:
        return False
    return DEFAULT_FEATURES.get(feature_key, False)


async def ensure_feature(db, organization_id: str, feature_key: str) -> None:
    """Raise ``FEATURE_DISABLED`` unless ``feature_key`` is on for the organization.

    The imperative form for endpoints that open their own session or already hold a
    ``Principal`` (e.g. the workflow router); use :func:`require_feature` as a
    FastAPI dependency when a ``DB``/``Current`` pair is available.
    """
    features = await resolve_features(db, organization_id)
    if not features.get(feature_key, False):
        raise PlatformError(
            'FEATURE_DISABLED', f'当前组织未启用该功能：{feature_key}', 403,
        )


def require_feature(feature_key: str):
    """Build a FastAPI dependency enforcing ``feature_key`` for the current org."""

    async def dependency(db: DB, current: Current) -> None:
        await ensure_feature(db, current.principal.organization_id, feature_key)

    return dependency
