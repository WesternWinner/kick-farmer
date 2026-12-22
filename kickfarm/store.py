"""Files under ./data: settings, session token (0600), XP history, claim records.

Each Kick account has its own folder (a Store): the first account uses the data folder
itself, later ones data/accounts/<id>. Module-level functions use the first account's."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List

DATA = Path(os.environ.get("KICKFARM_DATA", Path(__file__).resolve().parent.parent / "data"))

DEFAULT_SETTINGS: Dict[str, Any] = {
    "priority": [],          # campaign ids, highest first
    "disabled": [],          # campaign ids never farmed
    "skip_unlinked": False,  # skip campaigns whose game account isn't linked
    "idle_watch": True,      # with no drop to farm, keep watching for XP + daily reward
    "idle_channels": [],     # preferred channels for idle watching (else followed, else top)
    # "instant": claim finished drops and reward chests and open them right away.
    # "backup": leave them for you to claim and open on Kick; claim them just before they'd
    #           expire if you haven't. Claiming is the only step: the prize goes straight into
    #           your Kick inventory (Kick's case animation only plays when you claim on Kick).
    "claim_mode": "instant",
    "port": 8787,
    "skip_version": "",      # update the user chose to skip in the menu (still shown in Settings)
}


class Store:
    """One account's files."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path(self, name: str) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root / name

    def read_json(self, name: str, default: Any) -> Any:
        try:
            return json.loads(self._path(name).read_text())
        except (OSError, ValueError):
            return default

    def write_json(self, name: str, value: Any, private: bool = False) -> None:
        p = self._path(name)
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=1)
        os.replace(tmp, p)

    def load_settings(self) -> Dict[str, Any]:
        saved = self.read_json("settings.json", {})
        s = dict(DEFAULT_SETTINGS)
        s.update(saved)
        if "claim_mode" not in saved and "auto_claim" in saved:
            # before 1.4 there were two switches; anyone who turned either off claims on Kick
            s["claim_mode"] = "instant" if saved.get("auto_claim", True) and \
                saved.get("auto_unbox", True) else "backup"
        if s.get("claim_mode") not in ("instant", "backup"):
            s["claim_mode"] = "instant"
        return s

    def save_settings(self, s: Dict[str, Any]) -> None:
        self.write_json("settings.json", {k: s[k] for k in DEFAULT_SETTINGS if k in s})

    def load_token(self) -> str:
        return (self.read_json("session.json", {}) or {}).get("token") or ""

    def save_token(self, token: str) -> None:
        self.write_json("session.json", {"token": token, "saved_at": time.time()}, private=True)

    def clear_token(self) -> None:
        try:
            self._path("session.json").unlink()
        except OSError:
            pass

    def append_event(self, e: Dict[str, Any]) -> None:
        with open(self._path("activity.jsonl"), "a") as f:
            f.write(json.dumps(e) + "\n")

    def load_events(self, keep: int = 500) -> List[Dict[str, Any]]:
        """Last `keep` activity entries; trims the file when it grows past 4x that."""
        p = self._path("activity.jsonl")
        try:
            lines = p.read_text().splitlines()
        except OSError:
            return []
        if len(lines) > keep * 4:
            tmp = p.with_suffix(".tmp")
            tmp.write_text("\n".join(lines[-keep:]) + "\n")
            os.replace(tmp, p)
        out = []
        for line in lines[-keep:]:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def append_xp(self, sample: Dict[str, Any]) -> None:
        with open(self._path("xp_history.jsonl"), "a") as f:
            f.write(json.dumps(sample) + "\n")

    def load_xp(self, days: int = 30) -> List[Dict[str, Any]]:
        cutoff = time.time() - days * 86400
        out = []
        try:
            with open(self._path("xp_history.jsonl")) as f:
                for line in f:
                    try:
                        s = json.loads(line)
                    except ValueError:
                        continue
                    if s.get("ts", 0) >= cutoff:
                        out.append(s)
        except OSError:
            pass
        return out

    def compact_xp(self, samples: List[Dict[str, Any]]) -> None:
        """Rewrite the history keeping only what load_xp returns (called once a day)."""
        p = self._path("xp_history.jsonl")
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w") as f:
            for s in samples:
                f.write(json.dumps(s) + "\n")
        os.replace(tmp, p)


def default() -> Store:
    return Store(DATA)


def _wrap(name: str):
    def f(*a, **k):
        return getattr(Store(DATA), name)(*a, **k)
    f.__name__ = name
    return f


for _n in ("read_json", "write_json", "load_settings", "save_settings", "load_token", "save_token",
           "clear_token", "append_event", "load_events", "append_xp", "load_xp", "compact_xp"):
    globals()[_n] = _wrap(_n)
