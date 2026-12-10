"""A2: beat schedule, Celery task registration, compose service and config defaults."""

from __future__ import annotations

from pathlib import Path

import yaml

import app.jobs.tasks  # noqa: F401  registers the tasks on the Celery app
from app.jobs.celery_app import celery_app
from app.settings import Settings


def test_retention_task_is_registered():
    assert 'langnexa.retention_cleanup' in celery_app.tasks


def test_beat_schedule_targets_retention_queue():
    entry = celery_app.conf.beat_schedule['langnexa.retention_cleanup']
    assert entry['task'] == 'langnexa.retention_cleanup'
    assert entry['options']['queue'] == 'langnexa'
    # Daily at the configured UTC hour (default 03:00).
    assert '0 3 * * *' in str(entry['schedule'])


def test_compose_defines_beat_service_and_retention_defaults():
    root = Path(__file__).resolve().parents[3]
    text = (root / 'compose.yaml').read_text(encoding='utf-8')
    compose = yaml.safe_load(text)
    beat = compose['services']['beat']
    command = [str(part) for part in beat['command']]
    assert command[0] == 'celery'
    assert 'app.jobs.celery_app:celery_app' in command
    assert 'beat' in command
    assert '${LANGNEXA_RETENTION_ENABLED:-true}' in text
    assert '${LANGNEXA_RETENTION_DRY_RUN:-false}' in text


def test_retention_settings_defaults_match_matrix():
    settings = Settings(_env_file=None)
    assert settings.retention_enabled is False
    assert settings.retention_dry_run is False
    assert settings.retention_batch_size == 200
    assert settings.retention_memory_days == 180
    assert settings.retention_checkpoint_days == 7
    assert settings.retention_run_event_days == 90
    assert settings.retention_model_call_days == 365
    assert settings.retention_security_event_days == 365
    assert settings.retention_workspace_media_days == 90
    assert settings.retention_backup_days == 30
    assert settings.retention_cleanup_hour_utc == 3
