"""Harte Dublettensperre – ohne KI-Urteil.

Warum: Die KI-Prüfung allein hat Wiederholungen immer wieder als „Folgemeldung“ durchgewunken
(24.12.: WSW-App dreimal, 28./29.12.: Überfälle Elberfeld zweimal, 21.12.: „12 verletzte“ / „zehn verletzte
in barmen“). Diese Prüfung vergleicht die unterscheidenden Wörter eines Themas mit allem, was in den letzten Tagen
lief oder bereitliegt. Allerweltswörter (wuppertal, polizei, stadt …) zählen kaum, seltene Wörter (luisenstraße,
schusswaffe, wsw-app) zählen viel.
"""
from __future__ import annotations

import math
import re

STOP = set("""
der die das den dem des ein eine einer eines einem einen und oder aber auch nicht noch schon nur mehr sehr wie was
wer wo wann warum weil wenn dann als bei mit von vom zum zur zu im in ins an am auf aus für über unter nach vor seit
bis durch gegen ohne um ist sind war waren wird werden wurde wurden hat haben hatte hatten kann können soll sollen
muss müssen will wollen gibt gab geht ging kommt kam sein seine ihr ihre ihren unser unsere euch eure man sich sie er
es wir ihr dass da hier jetzt heute morgen gestern dieser diese dieses jahr jahre uhr mal ganz neue neuer neues
wieder immer alle allen viele etwa rund gut erst doch denn nun so ja nein kein keine keinen getz wat
wuppertal wuppertaler wuppertals tal stadt polizei feuerwehr elberfeld barmen
zwei drei vier fünf sechs mehrere einige beiden erste ersten neuen etwas dort sucht sagt laut seit
""".split())


def tokens(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-zäöüß0-9][a-zäöüß0-9\-]{2,}", (text or "").lower()):
        w = w.strip("-")
        if w in STOP or len(w) < 4 and not w.isdigit():
            continue
        if w.isdigit() and len(w) < 2:
            continue
        out.add(w[:7])                # grober Wortstamm: überfall/überfälle/überfällen → „überfal“/„überfäl“
    return out


def idf(korpus: list[set[str]]) -> dict[str, float]:
    n = max(1, len(korpus))
    df: dict[str, int] = {}
    for t in korpus:
        for w in t:
            df[w] = df.get(w, 0) + 1
    return {w: math.log((n + 1) / (c + 0.5)) for w, c in df.items()}


def aehnlich(a: set[str], b: set[str], gew: dict[str, float]) -> float:
    """Gewichtete Überdeckung: wie viel vom kleineren Thema steckt im anderen?"""
    if not a or not b:
        return 0.0
    g = lambda ws: sum(gew.get(w, 3.0) for w in ws)   # unbekannte Wörter sind selten → hohes Gewicht
    return g(a & b) / max(1e-6, min(g(a), g(b)))


def finde(kandidat: tuple[str, str], frueher: list[tuple[str, str, str]], korpus: list[set[str]],
          schwelle_titel: float = 0.6, schwelle_text: float = 0.38) -> tuple[str, float] | None:
    """kandidat: (Titel, Volltext). frueher: (Bezeichnung, Titel, Volltext).
    Dublette, wenn die Titel (Geschichte/Thema/Hook) dasselbe sagen ODER die Texte stark überlappen.
    Gibt (Bezeichnung, Ähnlichkeit) des stärksten Treffers."""
    ta, xa = tokens(kandidat[0]), tokens(kandidat[0] + " " + kandidat[1])
    if len(xa) < 2:
        return None
    gew = idf(korpus + [xa] + [tokens(t + " " + x) for _, t, x in frueher])
    best = None
    for name, titel, text in frueher:
        tb, xb = tokens(titel), tokens(titel + " " + text)
        s_t = aehnlich(ta, tb, gew) if len(ta & tb) >= 2 else 0.0
        s_x = aehnlich(xa, xb, gew) if len(xa & xb) >= 4 else 0.0
        s = max(s_t if s_t >= schwelle_titel else 0.0, s_x if s_x >= schwelle_text else 0.0)
        if s and (best is None or s > best[1]):
            best = (name, round(s, 2))
    return best


def verdacht(kandidat: tuple[str, str], frueher: list[tuple[str, str, str]], korpus: list[set[str]],
             max_anteil: float = 0.02) -> list[str]:
    """Frühere Posts, die mit dem Kandidaten ein seltenes Ankerwort teilen (z. B. „wsw-app“, „luisens“, „alligat“).
    Selten = kommt in höchstens 2 % der Meldungen der letzten Wochen vor. Das ist noch keine Dublette – die KI
    entscheidet dann nur noch, ob es DIESELBE SACHE ist (nicht, ob es eine erlaubte Folgemeldung sein könnte)."""
    xa = tokens(kandidat[0] + " " + kandidat[1])
    n = max(1, len(korpus))
    df: dict[str, int] = {}
    for t in korpus:
        for w in t & xa:
            df[w] = df.get(w, 0) + 1
    selten = {w for w in xa if df.get(w, 0) <= max(1, int(n * max_anteil)) and not w.isdigit()}
    out = []
    for name, titel, text in frueher:
        if selten & tokens(titel + " " + text):
            out.append(name)
    return out
