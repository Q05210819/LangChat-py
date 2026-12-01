from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LANGCHAT_", env_file=".env", extra="ignore")

    database_url: str = Field(
        default="postgresql+psycopg://langchat@localhost:5432/langchat", repr=False
    )
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)
    encryption_master_key: SecretStr | None = None
    encryption_key_version: str = Field(default="v1", min_length=1, max_length=50)
    default_organization_id: str = "org_default"
    bootstrap_admin_username: str = Field(default="admin", min_length=1, max_length=100)
    bootstrap_admin_password: SecretStr | None = None
    session_ttl_seconds: int = Field(default=86400, gt=0, le=2592000)
    file_root: Path = Path("data/files")
    health_timeout_seconds: float = Field(default=2, gt=0, le=30)
    run_timeout_seconds: int = Field(default=180, gt=0)
    model_idle_timeout_seconds: int = Field(default=60, gt=0)
    tool_timeout_seconds: int = Field(default=30, gt=0)
    max_tool_calls: int = Field(default=8, gt=0)
    graph_recursion_limit: int = Field(default=32, gt=0)
    global_run_limit: int = Field(default=5, gt=0)
    principal_run_limit: int = Field(default=2, gt=0)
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
    celery_enabled: bool = False
    index_embed_batch_size: int = Field(default=16, gt=0, le=256)
    skill_archive_max_bytes: int = Field(default=20 * 1024 * 1024, gt=0)
    skill_unpacked_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    skill_max_files: int = Field(default=1000, gt=0)
    skill_workspace_root: Path | None = None
    tool_result_max_chars: int = Field(default=200_000, gt=0)

    @property
    def skill_root(self) -> Path:
        """Directory holding immutable skill version snapshots."""
        return self.skill_workspace_root or self.file_root / 'skills'
