from __future__ import annotations

import threading

# Shared lock so WhatsAppGroupsCollector and BrowserApplier never open
# Playwright's persistent Chromium user_data_dir simultaneously.
BROWSER_PROFILE_LOCK = threading.Lock()
