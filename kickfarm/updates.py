"""Checks GitHub for a newer release. Shared by the menu-bar icon and the dashboard."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

import kickfarm

log = logging.getLogger(__name__)
CHECK_EVERY = 12 * 3600
_lock = threading.RLock()
_state: Dict[str, Any] = {"checked": 0.0, "latest": None, "url": None, "error": None}


def ver(v: str) -> Tuple[int, ...]:
    out = []
    for part in (v or "").lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits or 0))
    return tuple(out)


def _fetch() -> Optional[Tuple[str, str]]:
    """(version, release page) of the newest published release."""
    from curl_cffi import requests
    repo = kickfarm.REPO
    r = requests.get(f"https://api.github.com/repos/{repo}/releases/latest", timeout=15,
                     headers={"Accept": "application/vnd.github+json",
                              # GitHub rejects API requests without a User-Agent
                              "User-Agent": f"KickFarmer/{kickfarm.__version__}"})
    if r.status_code == 404:  # no releases yet
        return None
    r.raise_for_status()
    data = r.json()
    tag = (data.get("tag_name") or "").lstrip("vV")
    return (tag, data.get("html_url") or f"https://github.com/{repo}/releases/latest") if tag else None


def check(force: bool = False) -> Dict[str, Any]:
    """Ask GitHub (at most every 12 hours unless forced) and return info()."""
    if not kickfarm.REPO:
        return info()
    with _lock:
        if not force and time.time() - _state["checked"] < CHECK_EVERY:
            return info()
        _state["checked"] = time.time()  # also stops parallel callers from re-asking
    try:
        found = _fetch()
        with _lock:
            _state["latest"], _state["url"] = found if found else (None, None)
            _state["error"] = None
        if found and ver(found[0]) > ver(kickfarm.__version__):
            log.info("Update available: %s", found[0])
    except Exception as e:  # offline, rate limited, ...
        with _lock:
            _state["error"] = str(e) or e.__class__.__name__
        log.debug("update check failed: %s", e)
    return info()


def stale() -> bool:
    return bool(kickfarm.REPO) and time.time() - _state["checked"] >= CHECK_EVERY


def info(skipped: str = "") -> Dict[str, Any]:
    """current/latest version, whether it's newer, and whether the user skipped it."""
    with _lock:
        latest, url = _state["latest"], _state["url"]
        out = {"current": kickfarm.__version__, "latest": latest, "url": url,
               "checked": _state["checked"] or None, "error": _state["error"]}
    out["available"] = bool(latest and ver(latest) > ver(kickfarm.__version__))
    out["skipped"] = bool(out["available"] and skipped and ver(skipped) >= ver(latest))
    out["releases"] = f"https://github.com/{kickfarm.REPO}/releases" if kickfarm.REPO else None
    return out
