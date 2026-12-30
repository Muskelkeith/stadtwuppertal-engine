"""Lernschleife: Was funktioniert bei unseren Leuten – und was nicht?

Jeder Post bekommt beim Posten seine Merkmale (Schublade, Format, Layout, Bildart, Hook-Art, Tageszeit, Farbe).
Jeden Abend kommen die Zahlen von Instagram dazu (Reichweite, Likes, Kommentare, Speichern, Teilen). Daraus rechnet
die Engine für jedes Merkmal aus, ob es über oder unter unserem Schnitt liegt – vorsichtig, damit drei Zufallsposts
keine Regel machen. Gelöschte Posts zählen als klarer Fehlschlag.

Das Ergebnis steuert:
- die Themenplanung (Schubladen, die ziehen, bekommen Vorrang – nie ausschließlich, es wird weiter ausprobiert),
- die Layoutwahl (gute Layouts öfter, aber jedes kommt regelmäßig dran, damit es nicht wieder eintönig wird),
- das Regelbuch, das Texter und Ideenfinder lesen (lernstand_text).
"""
from __future__ import annotations

import math
import random
import re

MERKMALE = ("kat", "rubrik", "layout", "bild", "hook_art", "zeit", "farbe", "slides")
PRIOR_N = 4.0          # so viele „Durchschnittsposts“ denkt sich die Engine zu jedem Merkmal dazu (gegen Zufall)


def hook_art(hook: str) -> str:
    h = (hook or "").strip().lower()
    if re.search(r"\d", h):
        return "zahl"
    if h.endswith("?"):
        return "frage"
    if re.search(r"\b(oder|vs\.?|gegen)\b", h):
        return "entweder-oder"
    return "aussage"


def zeitfenster(stunde: int) -> str:
    return "morgen" if stunde < 11 else "mittag" if stunde < 15 else "nachmittag" if stunde < 18 else "abend"


def merkmale(p: dict, pkg: dict, stunde: int) -> dict:
    hook = " ".join(pkg.get("hook") or p.get("hook") or [])
    return {"kat": p.get("kat") or "", "rubrik": pkg.get("rubric") or p.get("rubric") or "",
            "layout": pkg.get("layout") or "klassik", "bild": pkg.get("bildart") or ("foto" if pkg.get("foto") else "keins"),
            "hook_art": hook_art(hook), "zeit": zeitfenster(stunde), "farbe": pkg.get("hauptfarbe") or "",
            "slides": str(min(4, len(pkg.get("slides") or [])))}


def wert(stats: dict | None, geloescht: bool) -> float | None:
    """Ein Wert pro Post: Reichweite UND wie sehr Leute reagieren. Kommentare, Speichern, Teilen zählen extra."""
    if geloescht:
        return -1.0
    if not stats or not stats.get("reach"):
        return None
    r = float(stats.get("reach") or 0)
    akt = (float(stats.get("likes") or 0) + 3 * float(stats.get("comments") or 0)
           + 3 * float(stats.get("saved") or 0) + 4 * float(stats.get("shares") or 0))
    if not akt:
        akt = float(stats.get("total_interactions") or 0)
    return 0.5 * math.log1p(r) + 0.5 * math.log1p(100 * akt / max(r, 1.0))


def auswerten(posted: list[dict], stats: dict) -> dict:
    werte = []
    for p in posted:
        if p.get("kind") not in ("feed", "reel") or not p.get("merkmale"):
            continue
        w = wert(stats.get(p.get("ig") or ""), bool(p.get("geloescht")))
        if w is not None:
            werte.append((p["merkmale"], w))
    if len(werte) < 6:
        return {"n": len(werte), "mittel": None, "merkmal": {}}
    ws = [w for _, w in werte]
    mittel = sum(ws) / len(ws)
    sd = (sum((w - mittel) ** 2 for w in ws) / len(ws)) ** 0.5 or 1.0
    agg: dict[str, dict[str, list[float]]] = {}
    for m, w in werte:
        for k in MERKMALE:
            v = m.get(k)
            if v:
                agg.setdefault(k, {}).setdefault(v, []).append((w - mittel) / sd)
    out = {}
    for k, vals in agg.items():
        out[k] = {v: {"n": len(z), "effekt": round(sum(z) / (len(z) + PRIOR_N), 3)} for v, z in vals.items()}
    return {"n": len(werte), "mittel": round(mittel, 3), "merkmal": out}


def bonus(buch: dict, merkmal: str, wert_: str, staerke: float = 2.0) -> float:
    """Planungs-Bonus für ein Merkmal: +/- bis ca. 1.5 Punkte."""
    e = ((buch or {}).get("merkmal", {}).get(merkmal, {}).get(wert_ or "", {}) or {}).get("effekt", 0.0)
    return max(-1.5, min(1.5, staerke * e))


def waehle(buch: dict, merkmal: str, optionen: list[str], rnd: random.Random, letzte: list[str] = (),
           neugier: float = 0.25) -> str:
    """Wählt eine Option (z. B. ein Layout): was gut läuft öfter, aber mit Neugier – und nie dasselbe wie zuletzt."""
    opts = [o for o in optionen if o not in list(letzte)[-2:]] or list(optionen)
    if rnd.random() < neugier:
        return rnd.choice(opts)
    ws = [math.exp(2.0 * bonus(buch, merkmal, o, staerke=1.0)) for o in opts]
    return rnd.choices(opts, weights=ws, k=1)[0]


def lernstand_text(buch: dict, max_zeilen: int = 10) -> str:
    """Kurzfassung fürs Regelbuch: was über, was unter dem Schnitt liegt (nur mit genug Beispielen)."""
    if not buch or not buch.get("merkmal"):
        return ""
    namen = {"kat": "Schublade", "rubrik": "Rubrik", "layout": "Layout", "bild": "Bild", "hook_art": "Hook-Art",
             "zeit": "Uhrzeit", "farbe": "Farbe", "slides": "Anzahl Folgekacheln"}
    zeilen = []
    for k, vals in buch["merkmal"].items():
        for v, d in vals.items():
            if d["n"] >= 3 and abs(d["effekt"]) >= 0.15:
                zeilen.append((abs(d["effekt"]), f"{namen.get(k, k)} „{v}“: {'läuft besser' if d['effekt'] > 0 else 'läuft schlechter'} "
                                                 f"als unser Schnitt (n={d['n']})"))
    zeilen.sort(reverse=True)
    return "\n".join(z for _, z in zeilen[:max_zeilen])
