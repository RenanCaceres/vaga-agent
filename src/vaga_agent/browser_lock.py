from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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


SESSION_COOKIES_FILENAME = "browser_session_cookies.json"


def save_browser_session_state(context: Any, data_dir: Path) -> int:
    """
    Captures ALL browser cookies — INCLUDING session-only cookies (`expires == -1`) that Chromium
    normally wipes on `context.close()` (such as Gupy SSO / Cognito / login session cookies!).
    Returns total number of saved cookies.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / SESSION_COOKIES_FILENAME
    cookies = context.cookies()
    path.write_text(json.dumps(cookies, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return len(cookies)


def restore_browser_session_state(context: Any, data_dir: Path) -> int:
    """Restores previously captured cookies (including session cookies expires=-1) into a fresh Chromium context."""
    path = data_dir / SESSION_COOKIES_FILENAME
    if not path.exists():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, list) or not raw:
            return 0
        allowed_keys = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")
        cleaned = [{k: c[k] for k in allowed_keys if k in c} for c in raw if isinstance(c, dict) and c.get("name") and c.get("domain")]
        if cleaned:
            context.add_cookies(cleaned)
            return len(cleaned)
    except Exception:
        pass
    return 0
