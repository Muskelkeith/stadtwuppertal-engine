"""Wachhund: läuft alle 30 Minuten als eigener kleiner GitHub-Lauf, unabhängig von der Engine.

Hat die Engine seit über drei Stunden nichts mehr gespeichert (Gedächtnis-Branch `daten` nicht aktualisiert),
hängt sie oder ist aus. Dann: Nachricht an dich im Telegram-Bot und die Engine einmal neu starten.
Der Wachhund liest nur – er ändert nie das Gedächtnis.
"""
from __future__ import annotations

import os
import time
from datetime import datetime

import requests

API = "https://api.github.com"


def _gh(path, method="GET", **kw):
    h = {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"}
    r = requests.request(method, f"{API}/repos/{os.environ['GITHUB_REPOSITORY']}{path}", headers=h, timeout=30, **kw)
    r.raise_for_status()
    return r.json() if r.text else {}


def letzte_speicherung() -> float:
    c = _gh("/commits/daten")
    return datetime.fromisoformat(c["commit"]["committer"]["date"].replace("Z", "+00:00")).timestamp()


def laeuft_gerade() -> bool:
    runs = _gh("/actions/workflows/takt.yml/runs?per_page=5").get("workflow_runs", [])
    return any(r["status"] in ("in_progress", "queued") for r in runs)


def chat_id(secrets, root):
    """Chat-ID aus dem (verschlüsselten) Gedächtnis lesen – nur lesen."""
    from .gitstore import GitStore
    key = secrets.STATE_KEY or secrets.TELEGRAM_TOKEN or secrets.IG_TOKEN or "stadtwuppertal"   # wie make_store
    st = GitStore(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"], key, wait_public=False)
    return (st.read_json("_engine/state.json", {}) or {}).get("chat_id")


def run(cfg, secrets, root, now=None, schwelle_min=180):
    now = now or time.time()
    alter = (now - letzte_speicherung()) / 60
    print(f"wachhund: letzte speicherung vor {alter:.0f} min")
    if alter < schwelle_min:
        return "ok"
    # melden: beim ersten Mal und danach alle 6 Stunden, damit es nicht nervt
    melden = alter < schwelle_min + 60 or int(alter) % 360 < 60
    lief = laeuft_gerade()
    if not lief:
        _gh("/actions/workflows/takt.yml/dispatches", method="POST", json={"ref": "main", "inputs": {"befehl": "dienst"}})
    if melden and secrets.TELEGRAM_TOKEN:
        try:
            cid = chat_id(secrets, root)
        except Exception as e:      # noqa: BLE001
            cid = None
            print("wachhund: chat-id nicht lesbar", e)
        if cid:
            text = (f"⚠️ Die Engine hat seit {alter / 60:.1f} Std. nichts mehr gespeichert – sie hängt oder ist aus. "
                    + ("Ich habe sie neu gestartet." if not lief else "Ein Lauf ist aktiv, hängt aber offenbar."))
            requests.post(f"https://api.telegram.org/bot{secrets.TELEGRAM_TOKEN}/sendMessage",
                          data={"chat_id": cid, "text": text}, timeout=30)
    return "neu gestartet" if not lief else "läuft, aber hängt"
