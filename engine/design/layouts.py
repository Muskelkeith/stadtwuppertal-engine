"""Layout-Familie v2 (Entwurf 30.12.): mehr Abwechslung, bessere Typografie – im selben CD „hängt.“.

Bisher sah jeder Post gleich aus (Schiene, Foto-Cover mit Schild, Textkacheln mit Kasten-Überschrift, Fotokachel).
Jetzt gibt es mehrere Cover und mehrere Folgekacheln. Welches passt, hängt vom Inhalt ab (eine starke Zahl → zahl,
kein passendes Foto → poster, Geschichte mit Archivfoto → damals, Geschmacksfrage → lager, Ranking → liste,
O-Ton → zitat). Welche davon bei unseren Leuten ziehen, lernt die Engine mit (lernen.py).

Schriften:
- Bricolage Grotesque (variabel): Display eng und fett (wdth 75, wght 800), Fließtext offener (wdth 92, wght 480,
  optische Größe klein) – so unterscheiden sich Headline und Text deutlich.
- Instrument Serif (Regular/Italic, OFL): nur für Geschichte (Jahreszahlen, damals) und Zitate – die zweite Stimme.
"""
from __future__ import annotations

import re

from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import cd

C = cd.C
W, H, M, S = cd.W, cd.H, cd.M, cd.S


def serif(size, italic=False):
    return ImageFont.truetype(cd.FD + ("InstrumentSerif-Italic.ttf" if italic else "InstrumentSerif-Regular.ttf"), size)


def text_font(size):
    """Fließtext: offener, leichter, optische Größe für Lesetext."""
    return cd.brico(size, 480, 92, 14)


def _fit_line(text, font_fn, width, top=420, low=80):
    for size in range(top, low - 1, -4):
        f = font_fn(size)
        if cd.tracked_len(text, f, cd.track_for(size)) <= width:
            return size
    return low


def _block(lines, font, fill, lead=0.86, track=None):
    return cd.Block(lines, font, fill, lead=lead, track=track)


def _label_rail(img, ink, bg, rubric):
    return cd.rail(img, ink, cd.LABELS.get(rubric, cd.LABELS["news"]), bg)


def _paste(img, im, x, y):
    img.paste(im, (int(x), int(y)), im)


def _plate(text, size, fg, bg, pad=(0.18, 0.12)):
    b = _block([text], cd.brico(size), fg, track=cd.track_for(size))
    ph, pv = round(size * pad[0]), round(size * pad[1])
    out = Image.new("RGBA", (b.im.width + 2 * ph, b.im.height + 2 * pv), bg + (255,))
    out.paste(b.im, (ph, pv), b.im)
    return out


# ── Cover ────────────────────────────────────────────────────
def zahl(pkg, bg, ink, accent, more=False):
    """Die Zahl IST die Schlagzeile: riesig, dazu eine Zeile, was sie bedeutet."""
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    z = str(pkg["zahl"])
    size = _fit_line(z, lambda s: cd.brico(s, 800, 75), W - 2 * M, top=1000)
    while size > 200 and _block([z], cd.brico(size, 800, 75), accent).im.height > 540:
        size -= 10
    zb = _block([z], cd.brico(size, 800, 75), accent, lead=1.0)
    y = ry + S["xl"]
    _paste(img, zb.im, M - 4, y)
    y += zb.im.height + S["l"]
    lines = [l for l in pkg.get("hook") or [] if l.strip()][:3]
    hs = min(150, _fit_line(max(lines, key=len), cd.brico, W - 2 * M - 40, top=150))
    hb = _block(lines, cd.brico(hs), ink, lead=0.9)
    _paste(img, hb.im, M, y)
    if pkg.get("schild"):
        fg, sbg = (C["brombeer"], accent) if accent != C["brombeer"] else (C["creme"], accent)
        # als Aufkleber unter die Zeile (links), leicht schräg – rechts unten sitzt der Wisch-Hinweis
        st = cd.schild_block(pkg["schild"].lower()[:24], 80, fg=fg, bg=sbg).rotate(3, expand=True, resample=Image.BICUBIC)
        _paste(img, st, M - 6, y + hb.im.height + S["m"])
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img)


def poster(pkg, bg, ink, accent, more=False):
    """Typo-Poster ohne Foto: jede Zeile füllt die Breite, die letzte steht auf einer Platte. Für alles, wofür es kein
    Foto gibt, das wirklich das Thema zeigt – lieber starke Schrift als ein beliebiges Bild."""
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    lines = [l.strip() for l in pkg.get("hook") or [] if l.strip()][:4]
    width = W - 2 * M
    blocks = []
    for i, l in enumerate(lines):
        last = i == len(lines) - 1 and len(lines) > 1
        s = _fit_line(l, cd.brico, width - (60 if last else 0), top=330)
        blocks.append((_plate(l, s, bg, ink) if last else _block([l], cd.brico(s), ink, lead=1.0).im, last))
    total = sum(b.height for b, _ in blocks) + S["s"] * (len(blocks) - 1)
    avail_top, avail_bot = ry + S["xl"], H - (S["3xl"] + S["xl"] if more else S["3xl"])
    y = avail_top + max(0, (avail_bot - avail_top - total) * 0.35)
    for b, last in blocks:
        _paste(img, b, M - (0 if not last else 0), y)
        y += b.height + S["s"]
    if pkg.get("schild"):
        fg, sbg = (C["brombeer"], accent) if accent != C["brombeer"] else (C["creme"], accent)
        s = cd.schild_block(pkg["schild"].lower()[:24], 84, fg=fg, bg=sbg)
        cd.hang(img, s, (W - M - s.width / 2 - 20, y - S["s"] - 6), angle=5, length=S["l"], color=ink)
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img)


def damals(pkg, photo, bg=None, ink=None, more=False):
    """Geschichte: echtes Archivfoto ungefiltert (schwarzweiß, wie es war), Jahreszahl groß in der Serif."""
    bg, ink = bg or C["creme"], ink or C["brombeer"]
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, "history")
    lines = [l for l in pkg.get("hook") or [] if l.strip()][:2]
    hs = min(116, _fit_line(max(lines, key=len), cd.brico, W - 2 * M, top=116))
    hb = _block(lines, cd.brico(hs), ink, lead=0.9)
    jahr = str(pkg.get("jahr") or "")
    jb = _block([jahr], serif(220, italic=True), C["kirsche"], lead=1.0, track=-0.01) if jahr else None
    unten = S["3xl"] + (S["xl"] if more else 0)
    rest = (jb.im.height + S["s"] if jb else 0) + hb.im.height + S["l"] + unten
    ph_h = max(int(H * 0.36), min(int(H * 0.52), H - ry - rest))
    foto = ImageOps.fit(photo.convert("L"), (W, ph_h), Image.LANCZOS, centering=pkg.get("fokus", (0.5, 0.45)))
    foto = ImageOps.autocontrast(foto, cutoff=1)
    foto = ImageOps.colorize(foto, (28, 22, 30), (250, 244, 232))     # neutrales, warmes Schwarzweiß – kein Duoton
    img.paste(foto, (0, ry))
    y = ry + ph_h + S["l"]
    if jb:
        _paste(img, jb.im, M - 6, y)
        y += jb.im.height + S["s"]
    _paste(img, hb.im, M, y)
    if more:
        cd.swipe_hint(img, bg, ink=ink)
    return cd.grain(img, 0.02)


def lager(pkg, a_bg, a_ink, b_bg, b_ink, more=False):
    """Geschmacksfrage: die Stadt in zwei Lager. Oben das eine, unten das andere, in der Mitte die Frage."""
    img = Image.new("RGB", (W, H), a_bg)
    ry = _label_rail(img, a_ink, a_bg, "poll")
    mid = ry + (H - ry) // 2
    ImageDraw.Draw(img).rectangle((0, mid, W, H), fill=b_bg)
    a, b = [o.lower() for o in (pkg.get("options") or ["", ""])][:2]
    for word, y0, y1, ink in ((a, ry, mid, a_ink), (b, mid, H, b_ink)):
        s = _fit_line(word, cd.brico, W - 2 * M, top=300)
        wb = _block([word], cd.brico(s), ink, lead=1.0)
        _paste(img, wb.im, (W - wb.im.width) / 2, y0 + (y1 - y0 - wb.im.height) / 2 + (S["l"] if y0 == ry else -S["m"]))
    frage = (pkg.get("frage") or "oder?").lower()
    st = _plate(frage, 92, C["brombeer"], C["zitrone"], pad=(0.3, 0.16))
    st = st.rotate(-4, expand=True, resample=Image.BICUBIC)
    _paste(img, st, (W - st.width) / 2, mid - st.height / 2)
    if more:
        cd.swipe_hint(img, b_bg, plate=b_ink, ink=b_ink)
    return cd.grain(img)


def liste(pkg, bg, ink, accent, more=False):
    """Ranking/Rekorde: Titel oben, dann nummerierte Plätze – Nummern groß, Text knapp."""
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "fact"))
    lines = [l for l in pkg.get("hook") or [] if l.strip()][:2]
    hs = min(130, _fit_line(max(lines, key=len), cd.brico, W - 2 * M, top=130))
    hb = _block(lines, cd.brico(hs), ink, lead=0.9)
    y = ry + S["l"]
    _paste(img, hb.im, M, y)
    y += hb.im.height + S["xl"]
    eintraege = (pkg.get("liste") or [])[:5]
    nf, tf = cd.brico(120, 800, 75), cd.brico(58, 700, 85, 36)
    row = (H - y - S["3xl"]) // max(1, len(eintraege))
    d = ImageDraw.Draw(img)
    for i, e in enumerate(eintraege):
        nb = _block([str(i + 1)], nf, accent, lead=1.0)
        _paste(img, nb.im, M, y + (row - nb.im.height) / 2)
        tl = cd.wrap(e.lower(), tf, W - 2 * M - 150)[:2]
        tb = _block(tl, tf, ink, lead=1.05)
        _paste(img, tb.im, M + 150, y + (row - tb.im.height) / 2)
        if i < len(eintraege) - 1:
            d.line((M + 150, y + row, W - M, y + row), fill=cd.tint(bg, 0.12), width=3)
        y += row
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img)


def zitat(pkg, bg, ink, accent, more=False):
    """O-Ton: das Zitat groß in der Serif, wer es gesagt hat klein darunter."""
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "spotlight"))
    q = pkg.get("zitat", "")
    y = ry + S["xl"]
    qm = _block(["“"], serif(330), accent, lead=1.0)
    _paste(img, qm.im, M - 10, y - 40)
    y += qm.im.height - 30
    for size in range(104, 58, -4):
        f = serif(size)
        lines = cd.wrap(q, f, W - 2 * M)
        if len(lines) * size * 1.02 < H - y - 300:
            break
    qb = _block(lines, f, ink, lead=1.02, track=-0.005)
    _paste(img, qb.im, M, y)
    y += qb.im.height + S["l"]
    wer = (pkg.get("wer") or "").lower()
    if wer:
        cd.draw_tracked(ImageDraw.Draw(img), (M, y), "— " + wer, cd.brico(48, 700, 85, 36), ink, 0.01)
    if more:
        cd.swipe_hint(img, bg, ink=ink)
    return cd.grain(img)


# ── Folgekacheln ─────────────────────────────────────────────
def fakt_slide(pkg, slide, bg, ink, accent, more=False):
    """Ein Fakt pro Kachel: das Schlüsselwort/die Zahl groß, ein bis zwei Sätze darunter."""
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    key = (slide.get("key") or slide.get("head") or "").lower()
    s = _fit_line(key, lambda x: cd.brico(x, 800, 75), W - 2 * M, top=360)
    kb = _block(cd.wrap(key, cd.brico(s, 800, 75), W - 2 * M)[:2], cd.brico(s, 800, 75), accent, lead=0.92)
    y = ry + S["xl"]
    _paste(img, kb.im, M - 4, y)
    y += kb.im.height + S["l"]
    head = (slide.get("head") or "").lower() if slide.get("key") else ""
    if head:
        hs = min(72, _fit_line(head, cd.brico, W - 2 * M, top=72))
        hb = _block(cd.wrap(head, cd.brico(hs), W - 2 * M), cd.brico(hs), ink, lead=0.92)
        _paste(img, hb.im, M, y)
        y += hb.im.height + S["m"]
    _body(img, slide.get("body", ""), ink, y, more, sizes=range(58, 42, -2))
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img)


def text_slide(pkg, slide, bg, ink, accent, more=False):
    """Textkachel v2: Überschrift als kräftige Zeile ohne Kasten, Fließtext größer und luftiger, kurze Akzentlinie."""
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    head = (slide.get("head") or "").lower()
    y = ry + S["xl"]
    if head:
        hs = 120 if len(head) <= 22 else 104       # Überschrift kräftig, bei Bedarf zweizeilig
        hl = cd.wrap(head, cd.brico(hs), W - 2 * M)
        while len(hl) > 2 and hs > 72:
            hs -= 8
            hl = cd.wrap(head, cd.brico(hs), W - 2 * M)
        hb = _block(hl, cd.brico(hs), ink, lead=0.92)
        _paste(img, hb.im, M, y)
        y += hb.im.height + S["m"]
        ImageDraw.Draw(img).rectangle((M, y, M + 120, y + 12), fill=accent)
        y += 12 + S["l"]
    _body(img, slide.get("body", ""), ink, y, more, sizes=range(68, 40, -2))
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img)


def _body(img, body, ink, y, more, sizes):
    avail = H - y - (S["3xl"] + S["xl"] if more else S["3xl"])
    d = ImageDraw.Draw(img)
    for size in sizes:
        f = text_font(size)
        lh = int(size * 1.32)
        paras = [cd.wrap(p, f, W - 2 * M) for p in (body or "").split("\n") if p.strip()]
        need = sum(len(p) * lh for p in paras) + S["m"] * max(0, len(paras) - 1)
        if need <= avail:
            break
    for p in paras:
        for line in p:
            d.text((M, y), line, font=f, fill=ink)
            y += lh
        y += S["m"]
    return y


LAYOUTS_COVER = ("foto", "zahl", "poster", "damals", "lager", "liste", "zitat")
LAYOUTS_SLIDE = ("text", "fakt")


def passende_cover(pkg: dict, hat_foto: bool) -> list[str]:
    """Welche Cover-Layouts passen zu diesem Inhalt? (Die Engine wählt dann unter diesen – auch nach dem Lernbuch.)"""
    out = []
    if pkg.get("options") and len(pkg["options"]) == 2:
        out.append("lager")
    if pkg.get("liste") and len(pkg["liste"]) >= 3:
        out.append("liste")
    if pkg.get("zitat") and pkg.get("wer"):
        out.append("zitat")
    if pkg.get("zahl") and re.search(r"\d", str(pkg["zahl"])) and len(str(pkg["zahl"])) <= 7:
        out.append("zahl")
    if hat_foto:
        if pkg.get("rubric") == "history" and pkg.get("jahr"):
            out.append("damals")
        else:
            out += ["band", "fenster", "duoton"]
    else:
        out.append("poster")
    return out
