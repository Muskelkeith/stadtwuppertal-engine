"""Foto-Layouts v2 (Entwurf 30.12., noch nicht verdrahtet).

Das alte Foto-Cover (Duoton über das ganze Bild, Hook oben drauf) war die einzige Art, ein Foto zu zeigen.
Hier mehrere Bildsprachen – echte Fotos bleiben dabei möglichst ungefiltert (Menschen nie gefiltert):
- band:     Foto in echten Farben oben, die Schlagzeile auf einer Farbfläche darunter – nichts liegt auf dem Foto.
- fenster:  Farbfläche mit dem Foto als Fenster (Rahmen in Schriftfarbe), Schlagzeile groß darunter.
- duoton:   das alte Duoton, aufgeräumt: Schlagzeile unten links auf ruhigem, gestauchtem Bildbereich.
- foto_unterzeile (Folgekachel): Foto oben, Überschrift und zwei Sätze darunter.
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageOps

from . import cd
from .layouts import _block, _fit_line, _label_rail, _paste, _plate, _body

C = cd.C
W, H, M, S = cd.W, cd.H, cd.M, cd.S


def _faces(im):
    try:
        from .render import _faces as f
        return f(im)
    except Exception:      # noqa: BLE001
        return []


def _fit_frei(photo, size, frei_oben):
    """Wie _fit, aber kein Gesicht darf oben unter der Schiene liegen: Ausschnitt so weit verschieben, bis die
    Gesichter darunter sind. Klappt es nicht, wird das Foto oben mit Hintergrundfläche aufgefüllt (nach unten gesetzt)."""
    im = _fit(photo, size)
    for cy in (0.35, 0.2, 0.0):
        fs = _faces(im)
        if not fs or min(y for x, y, w, h in fs) > frei_oben + 10:
            return im, 0
        im = ImageOps.fit(photo.convert("RGB"), size, Image.LANCZOS, centering=(0.5, cy))
    fs = _faces(im)
    if not fs:
        return im, 0
    shift = frei_oben + 10 - min(y for x, y, w, h in fs)
    return ImageOps.fit(photo.convert("RGB"), (size[0], size[1] - shift), Image.LANCZOS, centering=(0.5, 0.0)), shift


def _fit(photo, size, fokus=None):
    """Bild auf Größe schneiden – Gesichter bleiben drin (Fokus auf die Gesichter, sonst Mitte)."""
    if fokus is None:
        probe = ImageOps.fit(photo.convert("RGB"), (size[0], int(size[0] * photo.height / photo.width)), Image.LANCZOS)
        fs = _faces(probe)
        if fs:
            cx = sum(x + w / 2 for x, y, w, h in fs) / len(fs) / probe.width
            cy = sum(y + h / 2 for x, y, w, h in fs) / len(fs) / probe.height
            fokus = (cx, max(0.2, cy - 0.05))
    return ImageOps.fit(photo.convert("RGB"), size, Image.LANCZOS, centering=fokus or (0.5, 0.5))


# Ruhige Schildfarben: Ton in Ton mit der Kachel, höchstens drei Farben pro Kachel (30.12.: Pink + Brombeer-Rahmen +
# Kirsch-Schild bzw. Brombeer-Schild auf Kirsch-Duoton waren zu wild). Schild-Hintergrund, Schild-Schrift.
RUHIG = {"bubblegum": ("brombeer", "bubblegum"), "creme": ("kirsche", "creme"), "zitrone": ("brombeer", "zitrone"),
         "brombeer": ("zitrone", "brombeer"), "kirsche": ("creme", "kirsche")}


def _name(c):
    return next((k for k, v in C.items() if tuple(v) == tuple(c)), "")


def ruhig(bg):
    sbg, sfg = RUHIG.get(_name(bg), ("zitrone", "brombeer"))
    return C[sfg], C[sbg]          # Schrift, Fläche


def _hook_block(lines, ink, width, top=170):
    lines = [l for l in lines if l.strip()][:3]
    s = min(top, _fit_line(max(lines, key=len), cd.brico, width, top=top))
    return _block(lines, cd.brico(s), ink, lead=0.9), s


def _schild(img, text, x, y, fg, bg, angle=-3):
    st = cd.schild_block(text.lower()[:24], 78, fg=fg, bg=bg).rotate(angle, expand=True, resample=Image.BICUBIC)
    _paste(img, st, x, y)
    return st


def band(pkg, photo, bg, ink, accent, more=False):
    img = Image.new("RGB", (W, H), bg)
    hb, s = _hook_block(pkg.get("hook") or [], ink, W - 2 * M, top=210)
    unten = hb.im.height + S["xl"] + S["3xl"] + (S["xl"] if more else 0)
    ph_h = max(int(H * 0.55), min(int(H * 0.70), H - unten))
    foto, shift = _fit_frei(photo, (W, ph_h), cd.RAIL_Y + cd.RAIL_H)
    img.paste(foto, (0, shift))
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    y = ph_h + S["xl"]
    _paste(img, hb.im, M, y)
    if pkg.get("schild"):
        fg, sbg = ruhig(bg)
        _schild(img, pkg["schild"], M - 4, ph_h - 60, fg, sbg, angle=-3)   # klebt auf der Bildkante
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img, 0.012)


def fenster(pkg, photo, bg, ink, accent, more=False):
    img = Image.new("RGB", (W, H), bg)
    ry = _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    x0, y0 = M, ry + S["l"]
    fw, fh = W - 2 * M, int(H * 0.44)
    img.paste(_fit(photo, (fw, fh)), (x0, y0))
    hb, s = _hook_block(pkg.get("hook") or [], ink, W - 2 * M, top=170)
    y = y0 + fh + S["xl"]
    _paste(img, hb.im, M, y)
    if pkg.get("schild"):
        fg, sbg = ruhig(bg)
        st = cd.schild_block(pkg["schild"].lower()[:24], 78, fg=fg, bg=sbg).rotate(4, expand=True, resample=Image.BICUBIC)
        _paste(img, st, x0 + fw - st.width + 20, y0 + fh - st.height // 2)
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img, 0.015)


def duoton(pkg, photo, bg, ink, accent, more=False):
    lum = lambda c: 0.3 * c[0] + 0.59 * c[1] + 0.11 * c[2]
    dark, light = sorted((bg, ink), key=lum)
    if lum(dark) > 120:
        dark = C["brombeer"]
    base, shift = _fit_frei(photo, (W, H), cd.RAIL_Y + cd.RAIL_H)
    if shift:
        b2 = Image.new("RGB", (W, H), dark)
        b2.paste(base, (0, shift))
        base = b2
    img = cd.duotone(base, dark, light, hi=0.85)
    # unten, wo die Schrift steht, den Tonwert stauchen (dunkler, ruhiger) – kein Verlauf, eine harte Zone
    hb, s = _hook_block(pkg.get("hook") or [], C["creme"], W - 2 * M, top=190)
    zone_top = H - hb.im.height - S["3xl"] - S["xl"] - (S["xl"] if more else 0)
    unten = cd.duotone(base.crop((0, zone_top, W, H)), dark, light, lo=0.0, hi=0.38)
    img.paste(unten, (0, zone_top))
    _label_rail(img, dark, light, pkg.get("rubric", "news"))
    y = zone_top + S["xl"]
    _paste(img, hb.im, M, y)
    if pkg.get("schild"):
        st = cd.schild_block(pkg["schild"].lower()[:24], 78, fg=dark, bg=light)
        st = st.rotate(-3, expand=True, resample=Image.BICUBIC)
        _paste(img, st, M - 4, zone_top - st.height // 2)
    if more:
        cd.swipe_hint(img, dark, plate=light, ink=dark)
    return cd.grain(img, 0.015)


def foto_unterzeile(pkg, slide, photo, bg, ink, accent, more=False):
    img = Image.new("RGB", (W, H), bg)
    ph_h = int(H * 0.56)
    foto, shift = _fit_frei(photo, (W, ph_h), cd.RAIL_Y + cd.RAIL_H)
    img.paste(foto, (0, shift))
    _label_rail(img, ink, bg, pkg.get("rubric", "news"))
    y = ph_h + S["l"]
    head = (slide.get("head") or "").lower()
    if head:
        hs = min(84, _fit_line(head, cd.brico, W - 2 * M, top=84))
        hb = _block(cd.wrap(head, cd.brico(hs), W - 2 * M), cd.brico(hs), ink, lead=0.92)
        _paste(img, hb.im, M, y)
        y += hb.im.height + S["m"]
    _body(img, slide.get("body", ""), ink, y, more, sizes=range(50, 38, -2))
    if more:
        cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
    return cd.grain(img, 0.012)


def duoton_frei(pkg, photo) -> bool:
    """Darf die Schlagzeile unten auf dem Foto liegen? Nicht, wenn dort ein Gesicht ist."""
    im = _fit(photo, (W, H))
    return not any(y + h > H * 0.55 for x, y, w, h in _faces(im))
