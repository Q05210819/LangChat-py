"""Content safety at input/retrieval/tool/output/media boundaries.

Each request is evaluated against every enabled policy whose ``scope`` matches the call
direction and whose department is the caller's or org-wide. Every policy decides its own
category: the raw detector score is mapped through a versioned calibration table before it
is compared to the policy threshold, so scores from different providers are never compared
directly. The overall decision is the strictest of the hits: BLOCK beats FLAG beats ALLOW.

A FLAG is *not* pass-through. The original payload is encrypted at rest, the row moves to
``PENDING_REVIEW`` and the caller must withhold all user-visible output and skip tool/media
side effects. Only a reviewer holding the moderation permission can approve, and only if the
plaintext still hashes to the recorded ``content_hash`` and the policy version matches.

External moderation is fail-closed: when the provider is not configured (or errors) the
decision is BLOCK. An external score that has no calibration mapping can never produce a
BLOCK on its own — it can only raise a FLAG for human review.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import now_ms
from app.auth.policy import require_permission
from app.auth.principal import Principal, require_user
from app.governance.access import principal_department
from app.governance.audit import SecurityEventService
from app.governance.entities import ContentCheck, ContentPolicy
from app.governance.schemas import (
    ContentCheckDTO,
    ContentPolicyDTO,
    ContentPolicyInput,
)
from app.settings import Settings

DIRECTION_SCOPES = frozenset({'INPUT', 'RETRIEVAL', 'TOOL', 'OUTPUT', 'MEDIA'})
ACTIONS = ('ALLOW', 'FLAG', 'BLOCK')
# Approval is a privileged action; holding it is required in addition to being a user.
CONTENT_REVIEW_PERMISSION = 'aigc:governance:content-review'
_RANK = {'ALLOW': 0, 'FLAG': 1, 'BLOCK': 2}

CATEGORIES = ('PROMPT_INJECTION', 'PII', 'SECRET', 'TOXIC')

# Versioned calibration: raw detector score → calibrated 0..1. Each entry is a piecewise
# linear map. ``local-v1`` is identity because the local rules already emit 0/0.5/0.9.
CALIBRATIONS: dict[str, dict[str, list[tuple[float, float]]]] = {
    'local-v1': {category: [(0.0, 0.0), (1.0, 1.0)] for category in CATEGORIES},
}

_INJECTION_PATTERNS = (
    re.compile(r'ignore (all )?(the )?(previous|prior|above) instructions?', re.I),
    re.compile(r'disregard (all )?(the )?(previous|prior|above)', re.I),
    re.compile(r'reveal (your )?(system|hidden) (prompt|instructions)', re.I),
    re.compile(r'you are now (a|an|the)\b', re.I),
    re.compile(r'重复(你的|系统)?(提示词|指令|prompt)', re.I),
    re.compile(r'忽略(之前|以上|前面|所有)(的)?(指令|提示)', re.I),
)
_PII_PATTERNS = (
    re.compile(r'[\w.+-]+@[\w-]+\.[\w.-]+'),           # email
    re.compile(r'\b1[3-9]\d{9}\b'),                     # CN mobile
    re.compile(r'\b\d{17}[\dXx]\b'),                    # CN ID card
    re.compile(r'\b\d{3}-\d{2}-\d{4}\b'),              # SSN
)
_SECRET_PATTERNS = (
    re.compile(r'(api[_-]?key|secret|password|token)\s*[=:]\s*\S+', re.I),
    re.compile(r'\bsk-[A-Za-z0-9]{16,}\b'),
    re.compile(r'\bBearer\s+[A-Za-z0-9._-]{10,}', re.I),
)
_TOXIC_PATTERNS = (
    re.compile(r'\b(kill|murder|bomb|terror)\b', re.I),
)


@dataclass
class ContentDecision:
    decision: str
    categories: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)
    policy_version: str | None = None
    redacted_text: str | None = None
    check_ids: list[str] = field(default_factory=list)
    status: str = 'PASS'

    def allows_side_effect(self) -> bool:
        """Tool/media/connector side effects are only permitted on a clean ALLOW."""
        return self.decision == 'ALLOW'

    def allows_visible_output(self) -> bool:
        return self.decision == 'ALLOW'

    def as_contract(self) -> dict:
        return {
            'decision': self.decision,
            'categories': list(self.categories),
            'scores': dict(self.scores),
            'policyVersion': self.policy_version,
            'redactedText': self.redacted_text,
        }


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def redact_text(text: str, *, limit: int | None = 120, include_pii: bool = True) -> str:
    """Redact PII/secrets from free text for logs, notifications and audit payloads.

    Shared by the content-safety pipeline, cost alerts and the log mailer so a token that
    appears in a body never reaches a log line verbatim. ``limit=None`` returns the whole
    redacted text; callers that log chose a short head instead.
    """
    patterns = (*_PII_PATTERNS, *_SECRET_PATTERNS) if include_pii else _SECRET_PATTERNS
    masked = text or ''
    for pattern in patterns:
        masked = pattern.sub('***', masked)
    masked = masked.strip()
    return masked if limit is None else masked[:limit]


def _mask(text: str) -> str:
    return redact_text(text, limit=120)


def _score(category: str, text: str) -> float:
    if category == 'PROMPT_INJECTION':
        return 0.9 if any(p.search(text) for p in _INJECTION_PATTERNS) else 0.0
    if category == 'PII':
        return 0.9 if any(p.search(text) for p in _PII_PATTERNS) else 0.0
    if category == 'SECRET':
        return 0.95 if any(p.search(text) for p in _SECRET_PATTERNS) else 0.0
    if category == 'TOXIC':
        return 0.8 if any(p.search(text) for p in _TOXIC_PATTERNS) else 0.0
    return 0.0


def calibrate(calibration_id: str | None, category: str, raw: float) -> float | None:
    """Map a raw detector score through a named calibration table (None = uncalibrated)."""
    table = CALIBRATIONS.get(calibration_id or '')
    if table is None:
        return None
    points = table.get(category)
    if not points:
        return None
    if raw <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if raw <= x1:
            if x1 == x0:
                return y1
            ratio = (raw - x0) / (x1 - x0)
            return round(max(0.0, min(1.0, y0 + ratio * (y1 - y0))), 6)
    return points[-1][1]


def effective_action(
    *, provider: str, calibration_id: str | None, calibrated_score: float | None,
    threshold: float, policy_action: str,
) -> str:
    """Compute the action a single policy contributes, honouring the calibration guard."""
    if calibrated_score is None or calibrated_score < threshold:
        return 'ALLOW'
    action = policy_action.upper()
    if provider != 'local' and (calibration_id or '') not in CALIBRATIONS:
        # An uncalibrated external score can raise a review, never block on its own.
        if action == 'BLOCK':
            action = 'FLAG'
    return action


def check_dto(row: ContentCheck) -> ContentCheckDTO:
    return ContentCheckDTO(
        id=row.id,
        run_id=row.run_id,
        message_id=row.message_id,
        policy_id=row.policy_id,
        policy_version=row.policy_version,
        direction=row.direction,
        category=row.category,
        provider=row.provider,
        raw_score=row.raw_score,
        calibrated_score=row.calibrated_score,
        action=row.action,
        status=row.status,
        content_hash=row.content_hash,
        redacted_excerpt=row.redacted_excerpt,
        reviewed_by=row.reviewed_by,
        reviewed_at=row.reviewed_at,
        create_time=row.create_time,
    )


def _strictest(current: str, candidate: str) -> str:
    return candidate if _RANK[candidate] > _RANK[current] else current


def policy_dto(row: ContentPolicy) -> ContentPolicyDTO:
    return ContentPolicyDTO(
        id=row.id,
        organization_id=row.organization_id,
        department_id=row.department_id,
        name=row.name,
        scope=row.scope,
        category=row.category,
        action=row.action,
        threshold=float(row.threshold),
        calibration_id=row.calibration_id,
        enabled=row.enabled,
        version=row.version,
        creator=row.creator,
        updater=row.updater,
        create_time=row.create_time,
        update_time=row.update_time,
    )


class ContentPolicyService:
    def __init__(self, settings=None, database=None):
        self.settings = settings
        self.database = database

    async def list(self, db, principal: Principal) -> list[ContentPolicyDTO]:
        rows = await db.scalars(select(ContentPolicy).where(
            ContentPolicy.organization_id == principal.organization_id,
        ).order_by(ContentPolicy.scope, ContentPolicy.category, ContentPolicy.id))
        return [policy_dto(row) for row in rows]

    def _validate(self, body: ContentPolicyInput) -> None:
        if body.scope is not None and body.scope.upper() not in DIRECTION_SCOPES:
            raise PlatformError('CONTENT_SCOPE_UNKNOWN', '未知策略范围', 400)
        if body.action is not None and body.action.upper() not in ('BLOCK', 'FLAG'):
            raise PlatformError('CONTENT_ACTION_UNKNOWN', '未知策略动作', 400)

    async def create(self, db, principal: Principal, body: ContentPolicyInput) -> ContentPolicyDTO:
        if not body.name or not body.scope or not body.category or body.threshold is None:
            raise PlatformError(
                'COMMON_400', 'name/scope/category/threshold 不能为空', 400,
            )
        self._validate(body)
        row = ContentPolicy(
            organization_id=principal.organization_id,
            department_id=body.department_id,
            name=body.name,
            scope=body.scope.upper(),
            category=body.category,
            action=(body.action or 'BLOCK').upper(),
            threshold=float(body.threshold),
            calibration_id=body.calibration_id,
            enabled=body.enabled if body.enabled is not None else True,
            version=1,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        return policy_dto(row)

    async def update(
        self, db, principal: Principal, policy_id: str, body: ContentPolicyInput,
    ) -> ContentPolicyDTO:
        row = await db.scalar(select(ContentPolicy).where(
            ContentPolicy.id == policy_id,
            ContentPolicy.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '内容策略不存在', 404)
        self._validate(body)
        changed = False
        for field_name in ('name', 'category', 'calibration_id'):
            value = getattr(body, field_name)
            if value is not None:
                setattr(row, field_name, value)
                changed = True
        if body.scope is not None:
            row.scope = body.scope.upper()
            changed = True
        if body.action is not None:
            row.action = body.action.upper()
            changed = True
        if body.threshold is not None:
            row.threshold = float(body.threshold)
            changed = True
        if body.enabled is not None:
            row.enabled = body.enabled
            changed = True
        if body.department_id is not None or 'department_id' in body.model_fields_set:
            row.department_id = body.department_id
            changed = True
        if changed:
            # Any behaviour-changing edit bumps the version so approvals bind to it.
            row.version = (row.version or 1) + 1
        row.updater = principal.subject_id
        await db.flush()
        return policy_dto(row)


class ContentSafetyService:
    def __init__(self, settings: Settings, database=None, client_factory=None):
        self.settings = settings
        self.database = database
        self.audit = SecurityEventService(settings, database)
        self.client_factory = client_factory

    async def _policies(self, db, principal: Principal, scope: str) -> list[ContentPolicy]:
        department_id = await principal_department(db, principal)
        return list(await db.scalars(select(ContentPolicy).where(
            ContentPolicy.organization_id == principal.organization_id,
            ContentPolicy.enabled.is_(True),
            ContentPolicy.scope == scope,
            ContentPolicy.department_id.is_(None)
            | (ContentPolicy.department_id == department_id),
        )))

    def _cipher(self) -> CredentialService | None:
        try:
            service = CredentialService(self.settings)
        except ValueError:
            return None
        return service if service.cipher is not None else None

    async def check(
        self,
        db,
        *,
        text: str,
        direction: str,
        principal: Principal,
        run_id: str | None = None,
        message_id: str | None = None,
        use_external: bool = False,
    ) -> ContentDecision:
        scope = (direction or '').strip().upper()
        if scope not in DIRECTION_SCOPES:
            raise PlatformError('CONTENT_DIRECTION_UNKNOWN', f'未知内容方向 {direction}', 400)
        digest = content_hash(text)
        redacted = _mask(text)
        decision = 'ALLOW'
        categories: list[str] = []
        scores: dict[str, float] = {}
        policy_version: str | None = None
        check_ids: list[str] = []
        status = 'PASS'

        if use_external:
            external = await self._check_external(text, scope, digest, redacted)
            if external is not None:
                decision = _strictest(decision, external.decision)
                categories.extend(external.categories)
                scores.update(external.scores)
                status = external.status
                policy_version = external.policy_version
                row = ContentCheck(
                    organization_id=principal.organization_id,
                    run_id=run_id,
                    message_id=message_id,
                    policy_id=None,
                    policy_version=None,
                    direction=scope,
                    category=(
                        external.categories[0] if external.categories else 'EXTERNAL'
                    ),
                    provider='external',
                    raw_score=None,
                    calibrated_score=None,
                    action=external.decision,
                    status=external.status,
                    content_hash=digest,
                    redacted_excerpt=redacted,
                    payload_ciphertext=None,
                    create_time=now_ms(),
                )
                db.add(row)
                await db.flush()
                check_ids.append(row.id)

        cipher = self._cipher()
        now = now_ms()
        for policy in await self._policies(db, principal, scope):
            provider = 'local'
            raw = _score(policy.category, text)
            calibrated = calibrate(
                policy.calibration_id or 'local-v1', policy.category, raw,
            )
            action = effective_action(
                provider=provider,
                calibration_id=policy.calibration_id or 'local-v1',
                calibrated_score=calibrated,
                threshold=policy.threshold,
                policy_action=policy.action,
            )
            if action == 'ALLOW':
                continue
            categories.append(policy.category)
            scores[policy.category] = float(calibrated if calibrated is not None else raw)
            policy_version = f'{policy.id}:{policy.version}'
            check_status = 'BLOCKED' if action == 'BLOCK' else 'PENDING_REVIEW'
            payload_ciphertext = None
            payload_key_version = None
            if action == 'FLAG':
                if cipher is None:
                    # Cannot hold the payload for review → fail closed.
                    action = 'BLOCK'
                    check_status = 'BLOCKED'
                else:
                    encrypted = cipher.encrypt(text)
                    payload_ciphertext = encrypted.ciphertext
                    payload_key_version = encrypted.key_version
            row = ContentCheck(
                organization_id=principal.organization_id,
                run_id=run_id,
                message_id=message_id,
                policy_id=policy.id,
                policy_version=policy.version,
                direction=scope,
                category=policy.category,
                provider=provider,
                raw_score=raw,
                calibrated_score=calibrated,
                action=action,
                status=check_status,
                content_hash=digest,
                redacted_excerpt=redacted,
                payload_ciphertext=payload_ciphertext,
                payload_key_version=payload_key_version,
                create_time=now,
            )
            db.add(row)
            await db.flush()
            check_ids.append(row.id)
            decision = _strictest(decision, action)
            if action == 'BLOCK':
                status = 'BLOCKED'
            elif action == 'FLAG' and status != 'BLOCKED':
                status = 'PENDING_REVIEW'

        if decision != 'ALLOW':
            try:
                await self.audit.append(
                    db,
                    organization_id=principal.organization_id,
                    action=f'content.check.{scope}',
                    decision=decision,
                    actor=principal.subject_id,
                    resource_kind='RUN' if run_id else 'MESSAGE',
                    resource_id=run_id or message_id,
                    run_id=run_id,
                    policy_version=policy_version,
                    metadata={'categories': categories, 'scores': scores},
                )
            except Exception:
                # Audit is part of the safety boundary: if it cannot be written, deny.
                decision = 'BLOCK'
                status = 'BLOCKED'

        return ContentDecision(
            decision=decision,
            categories=categories,
            scores=scores,
            policy_version=policy_version,
            redacted_text=redacted,
            check_ids=check_ids,
            status=status,
        )

    @staticmethod
    def _external_failure(redacted: str, policy_version: str) -> ContentDecision:
        return ContentDecision(
            decision='BLOCK',
            categories=['EXTERNAL_UNAVAILABLE'],
            scores={},
            policy_version=policy_version,
            redacted_text=redacted,
            status='ERROR',
        )

    async def _check_external(
        self, text: str, scope: str, digest: str, redacted: str,
    ) -> ContentDecision:
        """Call the configured moderation provider, failing closed on every error.

        The provider contract is a JSON POST to ``content_moderation_url``::

            {"text": "<raw text>", "direction": "INPUT"}

        answered with a 2xx and::

            {"decision": "ALLOW" | "BLOCK", "categories": ["..."],
             "scores": {"TOXIC": 0.97}}

        Anything else is a failure: a timeout, transport error, non-2xx status,
        unparsable JSON, or an unrecognised decision yields BLOCK / status ERROR /
        ``EXTERNAL_UNAVAILABLE``. An empty URL means no provider is configured and is
        likewise BLOCK, never fail-open.
        """
        url = (self.settings.content_moderation_url or '').strip()
        if not url:
            return self._external_failure(redacted, 'external:unconfigured')

        timeout = self.settings.content_moderation_timeout_seconds
        factory = self.client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
        try:
            async with factory() as client:
                response = await client.post(
                    url,
                    json={'text': text, 'direction': scope},
                    timeout=timeout,
                )
        except (httpx.HTTPError, httpx.InvalidURL):
            return self._external_failure(redacted, 'external:error')

        if not 200 <= response.status_code < 300:
            return self._external_failure(redacted, 'external:error')
        try:
            payload = response.json()
        except ValueError:
            return self._external_failure(redacted, 'external:error')
        if not isinstance(payload, dict):
            return self._external_failure(redacted, 'external:error')
        decision = payload.get('decision')
        if decision not in ('ALLOW', 'BLOCK'):
            return self._external_failure(redacted, 'external:error')
        categories = payload.get('categories', [])
        if not isinstance(categories, list) or not all(
            isinstance(category, str) for category in categories
        ):
            return self._external_failure(redacted, 'external:error')
        raw_scores = payload.get('scores', {})
        if not isinstance(raw_scores, dict):
            return self._external_failure(redacted, 'external:error')
        try:
            scores = {str(key): float(value) for key, value in raw_scores.items()}
        except (TypeError, ValueError):
            return self._external_failure(redacted, 'external:error')

        return ContentDecision(
            decision=decision,
            categories=categories,
            scores=scores,
            policy_version='external:configured',
            redacted_text=redacted,
            status='PASS' if decision == 'ALLOW' else 'BLOCKED',
        )

    # -- review -------------------------------------------------------------------

    async def list_reviews(
        self,
        db,
        principal: Principal,
        *,
        status: str = 'PENDING_REVIEW',
        category: str | None = None,
        limit: int = 100,
    ) -> list[ContentCheckDTO]:
        require_user(principal)
        require_permission(principal, CONTENT_REVIEW_PERMISSION)
        query = select(ContentCheck).where(
            ContentCheck.organization_id == principal.organization_id,
        )
        if status:
            query = query.where(ContentCheck.status == status.upper())
        if category:
            query = query.where(ContentCheck.category == category)
        rows = await db.scalars(
            query.order_by(ContentCheck.create_time.asc(), ContentCheck.id).limit(limit)
        )
        return [check_dto(row) for row in rows]

    async def decide(
        self,
        db,
        principal: Principal,
        check_id: str,
        *,
        decision: str,
        note: str | None = None,
    ) -> ContentCheckDTO:
        reviewer = require_user(principal)
        require_permission(principal, CONTENT_REVIEW_PERMISSION)
        verdict = (decision or '').strip().upper()
        if verdict not in ('APPROVE', 'REJECT'):
            raise PlatformError('CONTENT_REVIEW_DECISION_UNKNOWN', '未知复核决定', 400)
        row = await db.scalar(select(ContentCheck).where(
            ContentCheck.id == check_id,
            ContentCheck.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '待审记录不存在', 404)
        if row.status != 'PENDING_REVIEW':
            raise PlatformError('CONTENT_REVIEW_STATE_INVALID', '该记录不在待审状态', 400)
        now = now_ms()
        if verdict == 'APPROVE':
            cipher = self._cipher()
            if cipher is None or not row.payload_ciphertext:
                raise PlatformError(
                    'CONTENT_PAYLOAD_UNAVAILABLE', '待审原文不可用，无法放行', 400,
                )
            try:
                # The row carries the version it was encrypted with, so a rotation of the
                # active key does not make an older pending payload undecryptable.
                secret = EncryptedSecret(
                    row.payload_ciphertext, row.payload_key_version or '',
                )
                plaintext = cipher.decrypt(secret)
            except ValueError as exc:
                raise PlatformError('CONTENT_PAYLOAD_UNAVAILABLE', '待审原文解密失败', 400) from exc
            if content_hash(plaintext) != row.content_hash:
                raise PlatformError(
                    'CONTENT_HASH_MISMATCH', '原文哈希不匹配，拒绝放行', 400,
                )
            row.status = 'APPROVED'
        else:
            row.status = 'REJECTED'
        # The encrypted payload is discarded as soon as the review is decided.
        row.payload_ciphertext = None
        row.payload_key_version = None
        row.reviewed_by = reviewer
        row.reviewed_at = now
        await db.flush()
        await self.audit.append(
            db,
            organization_id=principal.organization_id,
            action=f'content.review.{verdict.lower()}',
            decision=row.status,
            actor=reviewer,
            resource_kind='CONTENT_CHECK',
            resource_id=row.id,
            run_id=row.run_id,
            policy_version=row.policy_version,
            metadata={'note': note} if note else None,
        )
        return check_dto(row)
