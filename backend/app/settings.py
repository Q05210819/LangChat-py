import re
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# A key version is a label stored next to each ciphertext; it is not key material and may
# appear in logs and error messages. The pattern keeps it safe to embed in SQL in the
# migration that backfills ``aigc_content_check.payload_key_version``.
KEY_VERSION_RE = re.compile(r'^[A-Za-z0-9._-]{1,50}$')


def _secret_text(value: SecretStr | str | None) -> str | None:
    """Return a secret's plaintext without ever putting it in ``repr``/logs."""
    if value is None:
        return None
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return str(value)


def parse_key_ring(raw: str) -> dict[str, str]:
    """Parse ``v1:<key>,v2:<key>`` into an ordered version→key mapping.

    Fernet keys are URL-safe base64 and therefore contain no ``:``, so the first colon
    is an unambiguous separator. Error messages name the position/version at most — never
    the key value.
    """
    ring: dict[str, str] = {}
    items = raw.split(',')
    if not raw.strip():
        raise ValueError('加密密钥环为空：LANGCHAT_ENCRYPTION_KEYS 需为 version:key,... 格式')
    for position, item in enumerate(items, start=1):
        item = item.strip()
        if not item:
            raise ValueError(f'加密密钥环第 {position} 项为空')
        version, separator, key = item.partition(':')
        version, key = version.strip(), key.strip()
        if not separator or not version or not key:
            raise ValueError(
                f'加密密钥环第 {position} 项格式错误：应为 version:key'
            )
        if not KEY_VERSION_RE.fullmatch(version):
            raise ValueError(
                f'加密密钥环第 {position} 项的版本号不合法：仅允许字母、数字和 . _ -（1-50 字符）'
            )
        if version in ring:
            raise ValueError(f'加密密钥环中版本 {version} 重复')
        ring[version] = key
    return ring


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LANGCHAT_", env_file=".env", extra="ignore")

    database_url: str = Field(
        default="postgresql+psycopg://langchat@localhost:5432/langchat", repr=False
    )
    # CD-02: the LangGraph checkpoint saver shares one connection pool per worker process
    # instead of opening (and tearing down) a fresh connection on every workflow run.
    checkpoint_pool_min_size: int = Field(default=1, gt=0)
    checkpoint_pool_max_size: int = Field(default=10, gt=0)
    checkpoint_pool_timeout_seconds: float = Field(default=30, gt=0)
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)
    # Legacy single-key configuration. Still supported: when only this is set it becomes
    # version ``encryption_key_version`` in the ring and is also the active version.
    encryption_master_key: SecretStr | None = None
    encryption_key_version: str = Field(default="v1", min_length=1, max_length=50)
    # Key ring for rotation: ``v1:<fernet key>,v2:<fernet key>``. Every version listed can
    # decrypt existing rows; only ``encryption_active_version`` encrypts new writes.
    encryption_keys: SecretStr | None = None
    encryption_active_version: str | None = Field(default=None, min_length=1, max_length=50)
    default_organization_id: str = "org_default"
    bootstrap_admin_username: str = Field(default="admin", min_length=1, max_length=100)
    bootstrap_admin_password: SecretStr | None = None
    session_ttl_seconds: int = Field(default=86400, gt=0, le=2592000)
    file_root: Path = Path("data/files")
    health_timeout_seconds: float = Field(default=2, gt=0, le=30)
    # Application logger level for the stdout handler installed at startup. Uvicorn keeps
    # its own logger/access-log configuration; this only governs ``app.*`` records.
    log_level: Literal['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'] = 'INFO'
    run_timeout_seconds: int = Field(default=180, gt=0)
    model_idle_timeout_seconds: int = Field(default=60, gt=0)
    tool_timeout_seconds: int = Field(default=30, gt=0)
    max_tool_calls: int = Field(default=8, gt=0)
    graph_recursion_limit: int = Field(default=32, gt=0)
    global_run_limit: int = Field(default=5, gt=0)
    principal_run_limit: int = Field(default=2, gt=0)
    analysis_query_timeout_seconds: float = Field(default=30, gt=0, le=300)
    analysis_connect_timeout_seconds: float = Field(default=5, gt=0, le=60)
    analysis_max_rows: int = Field(default=1000, gt=0, le=100000)
    # WS9: approvals expire; predicate compiler bounds stop a malformed scope rule from
    # generating an unbounded expression tree or an oversized IN list.
    query_review_expiry_seconds: int = Field(default=3600, gt=0, le=604800)
    analysis_max_predicate_depth: int = Field(default=8, gt=0, le=32)
    analysis_max_predicate_nodes: int = Field(default=128, gt=0, le=1024)
    analysis_max_in_values: int = Field(default=100, gt=0, le=1000)
    max_file_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    file_url_ttl_seconds: int = Field(default=300, gt=0, le=86400)
    file_signing_secret: SecretStr | None = None
    max_attachments: int = Field(default=6, gt=0)
    job_lease_seconds: int = Field(default=120, gt=0)
    job_heartbeat_seconds: int = Field(default=15, gt=0)
    job_max_attempts: int = Field(default=3, gt=0)
    job_reconcile_seconds: int = Field(default=30, gt=0)
    job_stale_seconds: int = Field(default=60, gt=0)
    job_soft_timeout_seconds: int = Field(default=540, gt=0)
    job_hard_timeout_seconds: int = Field(default=600, gt=0)
    job_visibility_timeout_seconds: int = Field(default=900, gt=0)
    job_poll_seconds: float = Field(default=2, gt=0)
    jobs_inline_worker: bool = True
    job_inline_concurrency: int = Field(default=2, gt=0, le=64)
    celery_enabled: bool = False
    index_embed_batch_size: int = Field(default=16, gt=0, le=256)
    vector_backend: Literal['PGVECTOR', 'MILVUS'] = 'PGVECTOR'
    # CD-08: build an HNSW cosine index on each pgvector collection embedding column so
    # retrieval is approximate-nearest-neighbour instead of an exact scan. Enabled by
    # default; disabling it stops new collections from being indexed and forces exact
    # scan at query time (index scans are switched off for that transaction), so a
    # deployment that prefers exactness can opt out without dropping existing indexes.
    knowledge_vector_hnsw_enabled: bool = True
    milvus_uri: str = ''
    milvus_token: SecretStr | None = None
    milvus_timeout_seconds: float = Field(default=10, gt=0, le=120)
    file_storage: Literal['LOCAL', 'S3'] = 'LOCAL'
    s3_endpoint: str = ''
    s3_region: str = 'us-east-1'
    s3_bucket: str = ''
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    s3_prefix: str = ''
    s3_force_path_style: bool = True
    s3_timeout_seconds: float = Field(default=30, gt=0, le=300)
    document_parser: Literal['BUILTIN', 'DOCLING', 'AUTO'] = 'BUILTIN'
    docling_url: str = ''
    docling_api_key: SecretStr | None = None
    docling_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    # M4 optional local parsing/OCR services. Empty means "not deployed": selecting one of
    # these profiles then fails visibly instead of silently falling back to another engine.
    local_docling_url: str = ''
    local_docling_api_key: SecretStr | None = None
    local_docling_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    mineru_url: str = ''
    mineru_api_key: SecretStr | None = None
    mineru_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    ocr_url: str = ''
    ocr_api_key: SecretStr | None = None
    ocr_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    remote_ocr_url: str = ''
    remote_ocr_api_key: SecretStr | None = None
    remote_ocr_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    reranker_url: str = ''
    reranker_api_key: SecretStr | None = None
    reranker_model_id: str = ''
    reranker_timeout_seconds: float = Field(default=30, gt=0, le=300)
    retrieval_rrf_k: int = Field(default=60, gt=0, le=100)
    office_converter_command: str = ''
    office_conversion_timeout_seconds: float = Field(default=120, gt=0, le=1800)
    skill_archive_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    skill_unpacked_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    skill_max_files: int = Field(default=1000, gt=0)
    skill_workspace_root: Path | None = None
    tool_result_max_chars: int = Field(default=200_000, gt=0)
    # M3 connector safety limits. Response bodies are capped before they reach the model,
    # and the default timeout applies when a connector row has none.
    connector_timeout_seconds: float = Field(default=30, gt=0, le=600)
    connector_max_response_bytes: int = Field(default=2 * 1024 * 1024, gt=0)
    a2a_poll_interval_seconds: float = Field(default=0.2, ge=0, le=30)
    mcp_connect_timeout_seconds: float = Field(default=15, gt=0, le=120)
    mcp_tool_timeout_seconds: float = Field(default=30, gt=0, le=600)
    mcp_max_tools_per_server: int = Field(default=100, gt=0, le=1000)
    mcp_engine_enabled: bool = False
    mcp_engine_docker_host: str = ''
    mcp_engine_cert_path: str = ''
    mcp_engine_tls_verify: bool = True
    mcp_engine_allowed_images: tuple[str, ...] = ()
    mcp_engine_memory_limit: str = Field(default='512m', max_length=20)
    mcp_engine_cpus: float = Field(default=1.0, gt=0, le=8)
    mcp_engine_pids_limit: int = Field(default=256, gt=0, le=4096)
    mcp_engine_concurrency: int = Field(default=1, gt=0, le=4)
    # M2 workflow hard caps. Validation uses these values; a definition that exceeds them
    # cannot be saved, published or run.
    workflow_max_nodes: int = Field(default=100, gt=0, le=1000)
    workflow_max_edges: int = Field(default=300, gt=0, le=5000)
    workflow_max_depth: int = Field(default=32, gt=0, le=256)
    workflow_max_steps: int = Field(default=100, gt=0, le=1000)
    workflow_max_expression_depth: int = Field(default=8, gt=0, le=64)
    workflow_max_operands: int = Field(default=32, gt=0, le=256)
    workflow_max_top_k: int = Field(default=50, gt=0, le=500)
    # Security defaults (§1.4): terminal run events live 90 days, terminal checkpoints 7.
    run_event_retention_seconds: int = Field(default=90 * 86400, gt=0)
    workflow_checkpoint_retention_seconds: int = Field(default=7 * 86400, gt=0)
    # M4 long-term memory. Extraction stays off unless a user opts in through settings;
    # organization sharing additionally requires this explicit administrator policy.
    memory_default_retention_days: int = Field(default=180, gt=0, le=3650)
    memory_org_sharing_enabled: bool = False
    memory_extract_max_candidates: int = Field(default=20, gt=0, le=200)
    memory_embedding_model_id: str = ''
    memory_embedding_dimension: int = Field(default=0, ge=0, le=100000)
    memory_cleanup_batch_size: int = Field(default=100, gt=0, le=1000)
    memory_context_budget_ratio: float = Field(default=0.15, gt=0, le=1)
    memory_summary_schema_version: int = Field(default=1, gt=0)
    # M5 WS8 governance. External moderation is fail-closed: an empty URL means the
    # provider is not deployed, and any request that requires it is blocked rather than
    # allowed through unchecked. Security events are append-only within this window and
    # purged by the retention handler afterwards.
    content_moderation_url: str = ''
    content_moderation_timeout_seconds: float = Field(default=10, gt=0, le=60)
    security_event_retention_seconds: int = Field(default=365 * 86400, gt=0)
    content_flag_retention_seconds: int = Field(default=7 * 86400, gt=0)

    # A2: periodic data-retention / deletion matrix (docs/08-phase2-plan.md §5). The master
    # switch defaults off in code so tests and local dev never delete data implicitly; the
    # production compose/.env sets it on. ``retention_dry_run`` only counts candidates and
    # leaves every row and object byte in place. These day values are the source of truth
    # for the periodic Celery beat cleanup; the ``*_retention_seconds`` fields above remain
    # for the older inline helpers and are untouched.
    retention_enabled: bool = False
    retention_dry_run: bool = False
    retention_batch_size: int = Field(default=200, gt=0, le=10_000)
    retention_memory_days: int = Field(default=180, gt=0, le=3650)
    retention_checkpoint_days: int = Field(default=7, gt=0, le=3650)
    retention_run_event_days: int = Field(default=90, gt=0, le=3650)
    retention_model_call_days: int = Field(default=365, gt=0, le=3650)
    retention_security_event_days: int = Field(default=365, gt=0, le=3650)
    retention_workspace_media_days: int = Field(default=90, gt=0, le=3650)
    retention_backup_days: int = Field(default=30, gt=0, le=3650)
    retention_cleanup_hour_utc: int = Field(default=3, ge=0, le=23)

    # M6 WS7 sandbox execution. Disabled by default (owner decision 3): the API refuses to
    # create execution jobs and no ``sandbox.exec`` handler is registered, so nothing runs.
    # When enabled the runner still requires a real Docker daemon, a seccomp profile and an
    # allowlisted image; a missing runtime is a hard 503, never a local-subprocess fallback.
    sandbox_enabled: bool = False
    sandbox_egress_allowlist: list[str] = Field(default_factory=list)
    sandbox_max_log_bytes: int = Field(default=1024 * 1024, gt=0)
    sandbox_allowed_images: tuple[str, ...] = ()
    sandbox_image: str = ''
    sandbox_seccomp_profile: str = ''
    sandbox_cpu_limit: float = Field(default=1.0, gt=0, le=8)
    sandbox_memory_limit: str = Field(default='256m', max_length=20)
    sandbox_pids_limit: int = Field(default=64, gt=0, le=4096)
    sandbox_disk_limit_mb: int = Field(default=64, gt=0, le=4096)
    sandbox_timeout_seconds: int = Field(default=60, gt=0, le=1800)
    sandbox_output_limit_bytes: int = Field(default=1024 * 1024, gt=0)
    sandbox_max_script_bytes: int = Field(default=256 * 1024, gt=0)

    # SaaS Wave 1-G: self-service signup, invitations and anti-abuse. All switches default
    # to the safe/offline behaviour a single-node dev deployment needs: no real mail is sent
    # (LOG backend), Turnstile is dev-permissive only while it is visibly unconfigured, and
    # seats are unlimited.
    app_base_url: str = "http://localhost:8000"
    signup_enabled: bool = True
    slug_min_length: int = Field(default=3, ge=1, le=80)
    slug_max_length: int = Field(default=40, ge=1, le=80)
    seats_per_organization: int = Field(default=0, ge=0)  # 0 = unlimited
    # Cloudflare Turnstile server-side verification. Empty secret => dev-permissive mode.
    turnstile_secret: SecretStr | None = None
    turnstile_verify_url: str = (
        "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    )
    turnstile_timeout_seconds: float = Field(default=5, gt=0, le=30)
    # Outbound mail. LOG never touches the network; SMTP refuses to drop mail silently.
    mail_backend: Literal['LOG', 'SMTP'] = 'LOG'
    mail_from: str = "no-reply@langchat.local"
    smtp_host: str = ''
    smtp_port: int = Field(default=587, gt=0, le=65535)
    smtp_username: str = ''
    smtp_password: SecretStr | None = None
    smtp_use_tls: bool = True
    email_verification_ttl_seconds: int = Field(default=86400, gt=0)
    invitation_ttl_seconds: int = Field(default=7 * 86400, gt=0)
    # One-time free trial per account; the (account_id, plan_code) unique constraint is the
    # hard backstop that makes a second grant impossible even under a race.
    trial_enabled: bool = True
    trial_plan_code: str = "TRIAL"
    trial_days: int = Field(default=14, ge=0, le=365)
    # Redis-backed fixed-window rate limiting and login lockout.
    rate_limit_enabled: bool = True
    signup_rate_limit: int = Field(default=10, gt=0)
    signup_rate_window_seconds: int = Field(default=3600, gt=0)
    login_rate_limit: int = Field(default=20, gt=0)
    login_rate_window_seconds: int = Field(default=300, gt=0)
    login_max_failed_attempts: int = Field(default=5, gt=0)
    login_lockout_seconds: int = Field(default=900, gt=0)
    disposable_email_domains: tuple[str, ...] = ()

    # Billing provider abstraction (Wave 4-B). The default is deliberately unconfigured:
    # every provider call fails closed with BILLING_PROVIDER_UNCONFIGURED/503 rather than
    # pretending a payment succeeded. A deployment explicitly selects the deterministic
    # ``fake`` provider for development and sets a webhook secret to sign deliveries.
    billing_provider: Literal['unset', 'fake'] = 'unset'
    billing_webhook_secret: SecretStr | None = None
    billing_currency: str = "CNY"
    billing_period_days: int = Field(default=30, gt=0, le=366)
    # After the paid period ends, PAST_DUE is usable for ``billing_grace_days``; suspension
    # follows after an optional additional ``billing_suspend_after_days``.
    billing_grace_days: int = Field(default=7, ge=0, le=365)
    billing_suspend_after_days: int = Field(default=0, ge=0, le=365)
    billing_cancel_after_days: int = Field(default=30, ge=0, le=3650)
    billing_tick_seconds: int = Field(default=60, gt=0)

    # M6 WS4 media generation. Disabled by default with no provider (owner decision 4): the
    # routes return an explicit MEDIA_PROVIDER_UNAVAILABLE/503 instead of fabricating output.
    # Enabling requires a deployment to register a MediaAdapter for the selected provider.
    media_enabled: bool = False
    media_provider: str = ''
    media_model: str = ''
    media_max_image_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    media_max_video_input_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    media_max_video_seconds: int = Field(default=10, gt=0, le=600)
    media_poll_interval_seconds: float = Field(default=2, gt=0, le=60)
    media_poll_timeout_seconds: int = Field(default=600, gt=0, le=3600)

    # SaaS Wave 5: tenant lifecycle / GDPR. A soft delete schedules the physical purge
    # ``tenant_deletion_grace_days`` out so an accidental request can be cancelled; a hard
    # delete / erasure runs immediately. The purge job works through resumable steps under a
    # wall-clock budget, retrying a failed step with exponential backoff up to
    # ``tenant_purge_max_attempts``. Export is chunked and capped so a large tenant streams
    # instead of buffering everything in memory.
    tenant_deletion_grace_days: int = Field(default=30, ge=0, le=3650)
    tenant_purge_step_budget_seconds: int = Field(default=20, gt=0, le=600)
    tenant_purge_max_attempts: int = Field(default=5, gt=0, le=50)
    tenant_purge_retry_seconds: int = Field(default=30, gt=0, le=3600)
    tenant_export_max_rows: int = Field(default=1000, gt=0, le=1_000_000)
    tenant_export_chunk_rows: int = Field(default=500, gt=0, le=100_000)
    # DSAR download tokens are single-use and time-limited. The raw value exists only in
    # the response body once; the database keeps its SHA-256 hash.
    dsar_download_ttl_seconds: int = Field(default=3600, gt=0, le=2_592_000)
    dsar_export_chunk_rows: int = Field(default=500, gt=0, le=100_000)
    tenant_metrics_flush_seconds: int = Field(default=30, gt=0, le=3600)
    tenant_metrics_retention_days: int = Field(default=30, gt=0, le=3650)
    tenant_backup_chunk_rows: int = Field(default=1000, gt=0, le=1_000_000)
    tenant_backup_max_seconds: int = Field(default=3600, gt=0, le=86400)

    # M2 deployment backup/restore drill. Only names, never values, are documented; the
    # encryption key is read exclusively from LANGCHAT_BACKUP_ENCRYPTION_KEY.
    backup_root: Path = Path('data/backups')
    backup_encryption_key: SecretStr | None = None
    backup_encryptor: Literal['auto', 'aes-256-gcm', 'age'] = 'auto'
    backup_age_recipient: str = ''
    backup_age_identity: str = ''
    backup_pg_container: str = ''
    backup_files_volume: str = ''
    backup_files_source: str = 'auto'
    backup_scratch_prefix: str = Field(
        default='langchat_restore_drill_', min_length=1, max_length=40,
    )
    backup_alert_command: str = ''
    # Verify/drill refuse a backup older than this unless the operator passes the explicit
    # ``--allow-stale`` opt-in. 48h catches a nightly job that stopped without turning a
    # stale restore into a green drill.
    backup_max_age_hours: float = Field(default=48, gt=0)

    @property
    def encryption_key_ring(self) -> dict[str, SecretStr]:
        """Configured version→key ring, derived from the legacy field when needed.

        Parsing happens on every access instead of being cached so ``model_copy(update=...)``
        in tests and tooling observes the updated configuration.
        """
        if self.encryption_keys is not None:
            raw = _secret_text(self.encryption_keys) or ''
            return {
                version: SecretStr(key) for version, key in parse_key_ring(raw).items()
            }
        master = _secret_text(self.encryption_master_key)
        if master:
            return {self.encryption_key_version: SecretStr(master)}
        return {}

    @property
    def active_encryption_version(self) -> str:
        """Version used for new ciphertext; falls back to the legacy label."""
        return self.encryption_active_version or self.encryption_key_version

    @model_validator(mode='after')
    def _validate_encryption_key_ring(self):
        if self.encryption_keys is not None and _secret_text(self.encryption_master_key):
            raise ValueError(
                'LANGCHAT_ENCRYPTION_KEYS 与 LANGCHAT_ENCRYPTION_MASTER_KEY 不能同时配置；'
                '迁移到密钥环后请移除旧的主密钥变量'
            )
        # Fail fast on an unparseable ring. The property raises a message with positions
        # and version labels only, never key values.
        ring = self.encryption_key_ring
        if self.encryption_active_version is not None:
            if not KEY_VERSION_RE.fullmatch(self.encryption_active_version):
                raise ValueError(
                    'LANGCHAT_ENCRYPTION_ACTIVE_VERSION 不合法：仅允许字母、数字和 . _ -'
                    '（1-50 字符）'
                )
            if not ring:
                raise ValueError(
                    '配置了 LANGCHAT_ENCRYPTION_ACTIVE_VERSION，但未配置加密密钥环'
                )
            if self.encryption_active_version not in ring:
                raise ValueError(
                    'LANGCHAT_ENCRYPTION_ACTIVE_VERSION 必须存在于 LANGCHAT_ENCRYPTION_KEYS 中'
                )
        elif ring and self.encryption_key_version not in ring:
            # A ring without the legacy label needs an explicit active version; guessing
            # would silently pick the wrong key.
            raise ValueError(
                '加密密钥环中不包含默认版本 '
                f'{self.encryption_key_version}，请设置 LANGCHAT_ENCRYPTION_ACTIVE_VERSION'
            )
        return self

    @property
    def skill_root(self) -> Path:
        """Directory holding immutable skill version snapshots."""
        return self.skill_workspace_root or self.file_root / 'skills'
