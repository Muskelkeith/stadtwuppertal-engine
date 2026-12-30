"""Ideenpool: zeitlose, starke Wuppertal-Themen aus Recherche – belegt mit Wikipedia, geprüft vor dem Schreiben.

Alle 2 Tage (oder wenn der Pool leer wird) schlägt Claude Themen vor (Kurioses, Nischenwissen, Damals, Menschen &
Orte). Zu jedem Vorschlag holt die Engine den passenden Wikipedia-Artikel als Faktengrundlage. Nur was belegt ist
und die harte Themenprüfung besteht, kommt in den Pool."""
from __future__ import annotations

import requests

UA = {"User-Agent": "stadtwuppertal-engine/1.0 (Lokaljournalismus-Bot; github.com/Muskelkeith)"}
API = "https://de.wikipedia.org/w/api.php"


def wiki(title: str, chars: int = 8000) -> dict | None:
    """Artikeltext (Klartext) zu einem Wikipedia-Titel, oder None, wenn es den Artikel nicht gibt."""
    try:
        r = requests.get(API, headers=UA, timeout=20, params={
            "action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1, "format": "json",
            "titles": title, "exchars": chars})
        pages = r.json().get("query", {}).get("pages", {})
        for p in pages.values():
            if p.get("missing") is not None or not p.get("extract"):
                return None
            return {"titel": p["title"], "text": p["extract"],
                    "url": f"https://de.wikipedia.org/wiki/{p['title'].replace(' ', '_')}"}
    except Exception:      # noqa: BLE001
        return None
    return None


def bekannt(st, n_hooks=80) -> tuple[list[str], list[str]]:
    """Was schon da war, in zeitlicher Reihenfolge (früher: list(set) – zufällige 60, das Gedächtnis war ein Würfel):
    benutzte Pool-Titel, gepostete Hooks, Vorrat. Dazu getrennt: was der Chef gelöscht hat."""
    used = list(dict.fromkeys(st.get("pool_used", [])))[-120:]
    qs = {q.get("id"): q for q in st.get("queue", [])}

    def thema(p):
        if p.get("thema"):
            return p["thema"]
        q = qs.get(p.get("qid")) or {}
        t = (st.get("stories", {}).get(q.get("story") or "") or {}).get("title") or (q.get("idea") or {}).get("thema", "")
        return " — ".join(x for x in (" ".join(p.get("hook") or []), t) if x)
    hooks = [f"{p.get('day', '')}: {thema(p)}" for p in st.get("posted", [])
             if p.get("kind") in ("feed", "reel") and not p.get("geloescht")][-n_hooks:]
    vorrat = ["BEREIT: " + " — ".join(x for x in (" ".join((q.get("pkg") or {}).get("hook") or []),
                                                (st.get("stories", {}).get(q.get("story") or "") or {}).get("title")
                                                or (q.get("idea") or {}).get("thema", "")) if x)
              for q in st.get("queue", []) if q.get("status") in ("vorrat", "waiting", "ready")]
    geloescht = [" ".join(p.get("hook") or []) for p in st.get("posted", []) if p.get("geloescht")][-40:]
    return [x for x in used + hooks + vorrat if x], geloescht


def refill(brain, st, now_ts, vorbild_note: str = "", heute: str = "", anderswo: str = "", extra=None) -> int:
    """Pool auffüllen. Gibt die Zahl der neu aufgenommenen Themen zurück. Wiederholungen (auch anders formuliert)
    und Motive, die der Chef gelöscht hat, fliegen in der Themenkonferenz raus – auch aus dem schon vorhandenen Pool."""
    pool = st.setdefault("pool", [])
    schon, geloescht = bekannt(st)
    ideas = brain.pool_ideas({"schon_gemacht": schon + [p["titel"] for p in pool], "geloescht": geloescht,
                              "vorbild": vorbild_note[:1500], "heute": heute, "anderswo": anderswo[:1800],
                              **(extra or {})})
    cands = []
    diag = {"ohne_quelle": 0, "ohne_aufhaenger": 0, "zu_schwach": []}
    st["pool_diag"] = diag
    for i, it in enumerate(ideas.get("themen") or []):
        src = None
        for t in (it.get("wiki") or [])[:2]:      # beide Artikel lesen: oft steht die Auflösung erst im zweiten
            w = wiki(t)
            if w and not src:
                src = w
            elif w:
                src = {**src, "text": src["text"] + "\n\n" + w["titel"] + ":\n" + w["text"][:5000]}
        if not src and str(it.get("fund") or "").startswith("http"):
            # bei der Netz-Recherche gefunden (Lokalzeit, Rundschau …): die Fundstelle selbst ist die Faktenbasis
            try:
                from . import sources
                txt = sources.fetch_article(it["fund"], requests)
            except Exception:      # noqa: BLE001
                txt = ""
            if len(txt) > 300:
                src = {"titel": it.get("titel", ""), "text": txt, "url": it["fund"]}
        if it.get("rubrik") in ("kreativ", "debatte"):       # Community-Frage: Fakten nur, wenn es einen Artikel zum Aufhänger gibt
            if not (it.get("aufhaenger") or "").strip():
                diag["ohne_aufhaenger"] += 1
                continue                       # nackte Frage ohne Aufhänger: gar nicht erst in den Pool
            src = src or {"titel": "", "text": "", "url": ""}
        if not src:
            diag["ohne_quelle"] += 1
            continue
        cands.append({"id": f"p{int(now_ts)}-{i}", "titel": it.get("titel", ""), "rubrik": it.get("rubrik", "fact"),
                      "dreh": it.get("dreh", ""), "datum": it.get("datum", ""), "quelle": src,
                      "aufhaenger": it.get("aufhaenger", ""), "bild": it.get("bild", "")})
    # alter Pool wird einmal mitgeprüft (dort lagen sieben Varianten von „Wuppertal ist steil“)
    alt = [p for p in pool if not p.get("gepr2")]
    pruef = cands + alt
    if not pruef:
        return 0
    verdict = {v.get("id"): v for v in (brain.topic_gate(
        [{"id": c["id"], "titel": c["titel"], "rubrik": c["rubrik"], "dreh": c["dreh"],
          "aufhaenger": c.get("aufhaenger", ""), "fakten": c["quelle"]["text"][:500]} for c in pruef],
        bekannt=schon, geloescht=geloescht).get("urteile") or [])}
    added = 0
    for c in alt:
        v = verdict.get(c["id"])
        if v is not None and (v.get("score") or 0) < 6:
            pool.remove(c)
        else:
            c["gepr2"] = True
    for c in cands:
        v = verdict.get(c["id"]) or {}
        if (v.get("score") or 0) < 6:
            diag["zu_schwach"].append(f"{c['titel'][:40]} ({v.get('score')})")
        if (v.get("score") or 0) >= 6:      # 6 reicht (Ibach-Klaviere, Reißverschluss, Sambatrasse flogen mit 6 raus)
            c.update(score=v["score"], dreh=v.get("dreh") or c["dreh"], ts=now_ts, gepr2=True)
            pool.append(c)
            added += 1
    # Sieb über den ganzen Pool: gleiche Motive (auch anders formuliert) und schon Gelaufenes raus. Eigener Schritt,
    # weil die Themenkonferenz am 13.12. die sieben „Wuppertal ist steil“- und drei Silvester-Varianten durchließ.
    if len(pool) > 1:
        try:
            sieb = brain.pool_sieb([p["titel"] for p in pool], schon, geloescht)
            raus = {int(i) for i in sieb.get("raus") or [] if str(i).isdigit() and int(i) < len(pool)}
        except Exception:      # noqa: BLE001
            raus = set()
        if raus:
            st.setdefault("pool_used", []).extend(pool[i]["titel"] for i in raus)
            pool[:] = [p for i, p in enumerate(pool) if i not in raus]
            st["pool_sieb"] = len(raus)
    st["pool_vorschlaege"] = len(ideas.get("themen") or [])
    st["pool"] = sorted(pool, key=lambda p: -p.get("score", 0))[:40]
    return added


def take(st, rubriken, today_mmdd: str = "") -> dict | None:
    """Bestes Pool-Thema für eine der Rubriken nehmen (und als benutzt markieren). Ein Jahrestag von heute geht vor."""
    pool = st.get("pool", [])
    for p in pool:
        if today_mmdd and p.get("rubrik") == "jahrestag" and p.get("datum") == today_mmdd:
            pool.remove(p)
            st.setdefault("pool_used", []).append(p["titel"])
            return p
    for p in pool:
        if p["rubrik"] == "jahrestag":
            continue          # Jahrestage nur an ihrem Tag
        if p["rubrik"] in rubriken:
            pool.remove(p)
            st.setdefault("pool_used", []).append(p["titel"])
            st["pool_used"] = st["pool_used"][-200:]
            return p
    return None
