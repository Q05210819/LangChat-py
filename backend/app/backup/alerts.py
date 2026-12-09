"""Failure alert hook shared by the backup, verify and restore-drill commands.

The operator configures a command (``--alert-command`` or
``LANGCHAT_BACKUP_ALERT_COMMAND``); on failure the JSON report path is appended as the last
argument. Only names, statuses and digests reach the command — never a key, password or
ciphertext.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path


def run_alert(command: str, report_path: Path) -> dict:
    """Run ``command <report_path>`` and return a JSON-safe outcome description."""
    if not command.strip():
        return {'configured': False}
    argv = shlex.split(command, posix=True)
    if not argv:
        return {'configured': False}
    try:
        result = subprocess.run(
            [*argv, str(report_path)], capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=120,
        )
        return {
            'configured': True,
            'exitCode': result.returncode,
            'output': (result.stdout + result.stderr).strip()[-1000:],
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'configured': True, 'exitCode': None, 'output': type(exc).__name__}


__all__ = ['run_alert']
