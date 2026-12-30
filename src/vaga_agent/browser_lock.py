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


def has_live_chromium_process() -> bool:
    """Checks Linux /proc to see if any real Chromium/Chrome process is currently alive."""
    proc = Path("/proc")
    if not proc.exists():
        return False
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore").lower()
            if ("chromium" in cmd or "chrome" in cmd) and "python" not in cmd:
                return True
        except Exception:
            continue
    return False


def clear_stale_chromium_locks(profile_dir: Path) -> bool:
    """
    Removes leftover SingletonLock/Socket/Cookie symlinks left behind when a Docker container
    is recreated or killed mid-session, ONLY when no live Chromium process is running.
    """
    if has_live_chromium_process():
        return False
    removed = False
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = profile_dir / name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
                removed = True
            except OSError:
                pass
    return removed
