from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

# Shared in-process lock so WhatsAppGroupsCollector and BrowserApplier never open
# Playwright's persistent Chromium user_data_dir simultaneously.
BROWSER_PROFILE_LOCK = threading.Lock()

MANUAL_LOCK_FILENAME = "MANUAL_CONTROL.lock"


def manual_control_lock_path(data_dir: Path) -> Path:
    return data_dir / MANUAL_LOCK_FILENAME


def is_manual_control_active(data_dir: Path) -> bool:
    return manual_control_lock_path(data_dir).exists()


def set_manual_control(data_dir: Path, active: bool, reason: str = "manual noVNC session") -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = manual_control_lock_path(data_dir)
    if active:
        ts = datetime.now(timezone.utc).isoformat()
        lock_file.write_text(f"{ts} | {reason}\n", encoding="utf-8")
    elif lock_file.exists():
        lock_file.unlink()
    return lock_file
