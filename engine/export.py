"""Nur lesen: die letzten geposteten Beiträge mit Text, Rubrik, Foto-Herkunft und Arbeitsprotokoll ausgeben
(für die Redaktionsauswertung). Ändert nichts am Gedächtnis. Gibt nur aus, was ohnehin öffentlich gepostet wurde,
plus interne Arbeitsschritte – keine Zugangsdaten."""
from __future__ import annotations

import json
import os


def run(secrets, n=10):
    from .gitstore import GitStore
    key = secrets.STATE_KEY or secrets.TELEGRAM_TOKEN or secrets.IG_TOKEN or "stadtwuppertal"
    st = GitStore(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"], key, wait_public=False) \
        .read_json("_engine/state.json", {}) or {}
    queue = {q["id"]: q for q in st.get("queue", [])}
    posted = [p for p in st.get("posted", []) if p.get("kind") in ("feed", "reel")][-n:]
    out = []
    for p in posted:
        q = queue.get(p["qid"], {})
        pkg = q.get("pkg") or {}
        story = st.get("stories", {}).get(q.get("story") or "", {})
        out.append({
            "tag": p.get("day"), "art": p.get("kind"), "modus": p.get("mode"), "rubrik": p.get("rubric"),
            "hook": " ".join(p.get("hook") or []), "schild": pkg.get("schild"), "slides": pkg.get("slides"),
            "caption": q.get("caption"), "foto_nachweis": q.get("credit"), "foto_text": pkg.get("foto_text"),
            "person": pkg.get("person"), "farbe": p.get("farbe"), "stats": st.get("stats", {}).get(p.get("ig") or "", {}),
            "story": {k: story.get(k) for k in ("title", "score", "herkunft", "zeitkritisch")} if story else None,
            "quellen": [st.get("items", {}).get(i, {}).get("source") if isinstance(i, str) else i.get("source")
                        for i in story.get("items", [])][:5] if story else None,
            "qa": q.get("qa_note"), "review": q.get("review_note") or q.get("draft_note"),
        })
    print("===EXPORT===")
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    print("===LOG===")
    print("\n".join(str(x) for x in st.get("log", [])[-150:]))
