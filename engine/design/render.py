"""Macht aus einem Post-Paket (JSON vom Redaktions-Modul) fertige Bilder im CD „hängt.“.

Paket-Felder, die hier zählen:
  rubric   news | history | events | poll | warum | fact | platt | quiz | photo
  hook     1–3 kurze Zeilen, klein geschrieben (die große Headline)
  schild   kurzer Text am gelben Schild (optional)
  options  zwei Antworten bei poll/warum (statt Schild)
  slides   [{head, body}] → Karussell-Folgeseiten
"""
from __future__ import annotations

import re

import contextlib
import io
import random

from PIL import Image, ImageDraw, ImageOps

from . import cd

C = cd.C
PALETTES = {      # Hintergrund, Schrift
    "news": ("creme", "kirsche"), "history": ("kirsche", "creme"), "events": ("brombeer", "bubblegum"),
    "poll": ("bubblegum", "brombeer"), "warum": ("bubblegum", "brombeer"), "fact": ("creme", "brombeer"),
    "platt": ("kirsche", "creme"), "quiz": ("zitrone", "brombeer"), "photo": ("creme", "brombeer"),
}
# Alle Candy-Paare, die gut lesbar sind – die Engine wechselt sie ab, damit das Raster knallt
CANDY = [("creme", "kirsche"), ("kirsche", "creme"), ("bubblegum", "brombeer"), ("brombeer", "bubblegum"),
         ("zitrone", "brombeer"), ("brombeer", "zitrone"), ("creme", "brombeer"), ("bubblegum", "kirsche"),
         ("kirsche", "zitrone")]
# Ausreißer: erlaubte Paare, die im System bleiben, aber überraschen
WAGNIS = [("zitrone", "kirsche"), ("brombeer", "zitrone"), ("kirsche", "zitrone"), ("bubblegum", "kirsche"),
          ("zitrone", "brombeer"), ("creme", "bubblegum")]


def hauptfarbe(farbe, foto: bool) -> str:
    """Die Farbe, die man im Raster sieht: Textkachel = Hintergrund, Foto = Duoton-Schattenfarbe (dunklere des Paars)."""
    bgk, ink = (list(farbe) + ["kirsche", "creme"])[:2]
    if not foto:
        return bgk
    lum = lambda k: 0.3 * C[k][0] + 0.59 * C[k][1] + 0.11 * C[k][2]
    dark = min((bgk, ink), key=lum)
    return "brombeer" if lum(dark) > 120 else dark


@contextlib.contextmanager
def canvas(w, h):
    old = cd.W, cd.H
    cd.W, cd.H = w, h
    try:
        yield
    finally:
        cd.W, cd.H = old


def palette(rubric: str, wagnis: bool = False, rnd: random.Random | None = None, farbe=None):
    if farbe and len(farbe) == 2 and farbe[0] in C and farbe[1] in C:
        return C[farbe[0]], C[farbe[1]]
    if wagnis:
        bgk, ink = (rnd or random).choice(WAGNIS)
    else:
        bgk, ink = PALETTES.get(rubric, PALETTES["news"])
    return C[bgk], C[ink]


# Schildfarben, die zur jeweiligen Kachelfarbe passen (Schild-Hintergrund, Schild-Schrift). Nicht immer Gelb:
# jeder Post bekommt eine passende Kombination, abgeleitet aus seiner Überschrift.
SCHILD_PASST = {
    "kirsche": [("zitrone", "brombeer"), ("bubblegum", "brombeer"), ("creme", "kirsche"), ("brombeer", "zitrone")],
    "creme": [("zitrone", "brombeer"), ("kirsche", "creme"), ("bubblegum", "brombeer"), ("brombeer", "zitrone")],
    "bubblegum": [("zitrone", "brombeer"), ("brombeer", "bubblegum"), ("kirsche", "creme"), ("creme", "kirsche")],
    "zitrone": [("brombeer", "zitrone"), ("kirsche", "creme"), ("bubblegum", "brombeer")],
    "brombeer": [("zitrone", "brombeer"), ("bubblegum", "brombeer"), ("kirsche", "creme"), ("creme", "brombeer")],
}


def schild_colors(bg, ink, key=""):
    """Schildfarbe passend zur Kachel, je Post verschieden (key = Überschrift). Ohne key: klassisch Gelb."""
    name = next((k for k, v in C.items() if tuple(v) == tuple(bg)), None)
    opts = SCHILD_PASST.get(name)
    if not opts:
        return cd.SCHILD_TXT, cd.SCHILD
    if not key:
        sbg, sfg = opts[0]
    else:
        import zlib
        sbg, sfg = opts[zlib.crc32(key.encode()) % len(opts)]
    return C[sfg], C[sbg]        # fg, bg


def fit_size(lines, max_w, max_h, top=300, low=110):
    for size in range(top, low - 1, -6):
        b = cd.Block(lines, cd.brico(size), (0, 0, 0))
        if b.im.width <= max_w and b.im.height <= max_h:
            return size
    return low


def _hook(img, lines, ink, ry, hcolor=None, max_h=None, schild=None):
    """Größte Headline, die passt – inklusive Schild, das am letzten Zeichen hängt und nicht aus dem Bild darf."""
    lines = [l for l in lines if l.strip()][:3] or ["wuppertal."]
    size = fit_size(lines, cd.W - 2 * cd.M - 40, max_h or int(cd.H * 0.48))
    while schild and size > 110:
        b = cd.Block(lines, cd.brico(size), (0, 0, 0))
        ax, _ = b.anchor(*cd.last_char(b), "bottom")
        sw = cd.schild_block(schild, max(84, min(128, int(size * 0.6)))).width
        if cd.M + ax + sw / 2 + 48 <= cd.W:
            break
        size -= 6
    return cd.headline(img, lines, ink, ry, size, hcolor=hcolor), size


def cover(pkg: dict, photo: Image.Image | None = None, more: bool = False, wagnis=False, rnd=None, w=1080, h=1350):
    rubric = pkg.get("rubric", "news")
    with canvas(w, h):
        bg, ink = palette(rubric, wagnis, rnd, pkg.get("farbe"))
        label = cd.LABELS.get(rubric, cd.LABELS["news"])
        if photo is not None:
            # Duoton aus dem gewählten Farbpaar: dunkle Farbe für die Schatten, helle für die Lichter – so sieht
            # nicht jedes Fotocover gleich lila aus.
            lum = lambda c: 0.3 * c[0] + 0.59 * c[1] + 0.11 * c[2]
            dark, light = sorted((bg, ink), key=lum)
            if lum(dark) > 120:                       # zwei helle Farben → Brombeer als Schatten
                dark = C["brombeer"]
            img = cd.duotone(ImageOps.fit(photo.convert("RGB"), (w, h), Image.LANCZOS), dark, light, hi=0.8)
            rail_ink, text_c = dark, C["creme"]
            ry = cd.rail(img, rail_ink, label, light, y0=_rail_y(h))
            hb, size = _hook(img, pkg["hook"], text_c, ry, hcolor=rail_ink, schild=_sch(pkg))
            fg, sbg = schild_colors(light, rail_ink, " ".join(pkg.get("hook") or []))
            hint_bg, plate = rail_ink, light
        else:
            img = Image.new("RGB", (w, h), bg)
            ry = cd.rail(img, ink, label, bg, y0=_rail_y(h))
            hb, size = _hook(img, pkg["hook"], ink, ry, schild=_sch(pkg))
            rail_ink = ink
            fg, sbg = schild_colors(bg, ink, " ".join(pkg.get("hook") or []))
            hint_bg, plate = bg, (ink if bg in (C["bubblegum"], C["zitrone"]) else None)
        hook_txt = " ".join(pkg.get("hook") or []).lower()
        def doppelt(t):      # Schild wiederholt nur, was in der Überschrift schon steht → weglassen
            w = [x for x in re.findall(r"[a-zäöüß0-9]+", (t or "").lower()) if len(x) > 2]
            return bool(w) and all(x in hook_txt for x in w)
        opts = [o for o in (pkg.get("options") or []) if o][:2]
        if any(doppelt(o) for o in opts):
            opts = []
        if doppelt(pkg.get("schild")):
            pkg = {**pkg, "schild": ""}
        ssize = max(84, min(128, int(size * 0.6)))
        if len(opts) == 2 and len(hb[0].lines) >= 1:
            b = hb[0]
            li = len(b.lines) - 1
            first = b.letters(li)[0] if b.letters(li) else 0
            a = cd.chain(img, hb, li, first, opts[0].lower(), rail_ink, size=ssize - 20, angle=4, fg=fg, bg=sbg)
            cd.chain(img, hb, *cd.last_char(b), opts[1].lower(), rail_ink, size=ssize - 20, angle=-5,
                     fg=sbg, bg=rail_ink, length=cd.CHAIN + a.height + cd.S["m"])
        elif pkg.get("schild"):
            cd.chain(img, hb, *cd.last_char(hb[0]), pkg["schild"][:22], rail_ink, size=ssize, fg=fg, bg=sbg)
        if more:
            cd.swipe_hint(img, hint_bg, plate=plate, ink=rail_ink)
        return cd.grain(img, 0.015 if photo is not None else 0.025)


def _sch(pkg):
    """Längster Schild-Text, der an der letzten Zeile hängt (Schild oder zweite Antwort)."""
    opts = [o for o in (pkg.get("options") or []) if o][:2]
    return opts[1].lower() if len(opts) == 2 else (pkg.get("schild") or "")[:22] or None


def _rail_y(h):
    return 250 if h > 1500 else cd.RAIL_Y          # Stories/Reels: Schiene unterhalb der Instagram-Kopfzeile


def follow(pkg: dict, slide: dict, more: bool, wagnis=False, rnd=None):
    rubric = pkg.get("rubric", "news")
    with canvas(1080, 1350):
        bg, ink = palette(rubric, wagnis, rnd, pkg.get("farbe"))
        img = Image.new("RGB", (cd.W, cd.H), bg)
        ry = cd.rail(img, ink, cd.LABELS.get(rubric, cd.LABELS["news"]), bg)
        head = (slide.get("head") or "").strip().lower()
        bottom = cd.boxed_hook(img, [head], ink, bg, ry, _boxed_size(head)) if head else ry
        body = (slide.get("body") or "").strip()
        avail = cd.H - bottom - cd.S["xl"] - (150 if more else 90)
        for size in range(64, 37, -2):
            f = cd.brico(size, 600, 90, 24)
            lh = int(size * 1.28)
            paras = [cd.wrap(p, f, cd.W - 2 * cd.M) for p in body.split("\n") if p.strip()]
            need = sum(len(p) * lh for p in paras) + cd.S["m"] * max(0, len(paras) - 1)
            if need <= avail:
                break
        d = ImageDraw.Draw(img)
        y = bottom + cd.S["xl"]
        for p in paras:
            for line in p:
                d.text((cd.M, y), line, font=f, fill=ink)
                y += lh
            y += cd.S["m"]
        if more:
            cd.swipe_hint(img, bg, plate=(ink if bg in (C["bubblegum"], C["zitrone"]) else None), ink=ink)
        return cd.grain(img)


def _boxed_size(head):
    f = 96
    while f > 60 and cd.Block([head], cd.brico(f), (0, 0, 0)).im.width > 1080 - 2 * cd.M - 60:
        f -= 4
    return f


GLYPHEN = {"→": "–", "⇒": "–", "➜": "–", "➔": "–", "←": "–", "↔": "–", "•": "·", "✓": "", "✔": "", "★": ""}


def _glyphen(x):
    """Zeichen, die die Hausschrift nicht hat (sonst leere Kästchen auf der Kachel), durch passende ersetzen."""
    if isinstance(x, str):
        for a, b in GLYPHEN.items():
            x = x.replace(a, b)
        return x
    if isinstance(x, list):
        return [_glyphen(v) for v in x]
    if isinstance(x, dict):
        d = {k: (_glyphen(v) if k not in ("caption", "sources", "hashtags") else v) for k, v in x.items()}
        # Hook und Schild immer klein (12.12.: „Friedrich-Ebert-Str.“ fiel aus dem Stil)
        if isinstance(d.get("schild"), str):
            d["schild"] = d["schild"].lower()
        if isinstance(d.get("hook"), list):
            d["hook"] = [h.lower() if isinstance(h, str) else h for h in d["hook"]]
        return d
    return x


def akzent(bg, ink):
    """Dritte Farbe für Zahl/Liste/Zitat/Fakt: kräftig, gut lesbar auf dem Hintergrund, nicht die Schriftfarbe."""
    name = lambda c: next((k for k, v in C.items() if tuple(v) == tuple(c)), "")
    b, i = name(bg), name(ink)
    vorschlag = {"creme": ["kirsche", "brombeer"], "zitrone": ["kirsche", "brombeer"], "bubblegum": ["kirsche", "brombeer"],
                 "kirsche": ["zitrone", "creme"], "brombeer": ["zitrone", "bubblegum"]}.get(b, ["kirsche"])
    for k in vorschlag:
        if k != i:
            return C[k]
    return ink


def carousel(pkg: dict, photo=None, wagnis=False, seed=None, credit=None) -> list[Image.Image]:
    pkg = _glyphen(pkg)
    rnd = random.Random(seed)
    slides = [s for s in (pkg.get("slides") or []) if (s.get("body") or s.get("head"))][:6]
    layout = pkg.get("layout") or "foto"
    if layout == "foto" and photo is None:
        layout = "poster"
    from . import foto_layouts as FL
    if layout == "duoton" and photo is not None and not FL.duoton_frei(pkg, photo):
        layout = "band"                      # Gesicht im unteren Bildteil: Schrift nicht drüberlegen
    # Band und Fenster zeigen das Foto schon in echten Farben – eine extra Fotokachel wäre doppelt
    fotoslide = photo is not None and (credit or pkg.get("fotoslide") is True) and pkg.get("fotoslide", True) \
        and _photo_ok(photo) and layout not in ("damals", "band", "fenster")   # nur Fotos mit Nachweis
    more = bool(slides) or bool(fotoslide)
    bg, ink = palette(pkg.get("rubric", "news"), wagnis, rnd, pkg.get("farbe"))
    acc = akzent(bg, ink)
    from . import layouts as L
    try:
        if layout == "zahl" and pkg.get("zahl"):
            first = L.zahl(pkg, bg, ink, acc, more=more)
        elif layout == "poster":
            first = L.poster(pkg, bg, ink, acc, more=more)
        elif layout == "damals" and photo is not None:
            first = L.damals(pkg, photo, more=more)
        elif layout == "band" and photo is not None:
            first = FL.band(pkg, photo, bg, ink, acc, more=more)
        elif layout == "fenster" and photo is not None:
            first = FL.fenster(pkg, photo, bg, ink, acc, more=more)
        elif layout == "duoton" and photo is not None:
            first = FL.duoton(pkg, photo, bg, ink, acc, more=more)
        elif layout == "lager" and len(pkg.get("options") or []) == 2:
            first = L.lager({**pkg, "frage": pkg.get("frage") or " ".join(pkg.get("hook") or [])[:28]},
                            bg, ink, ink, bg, more=more)
        elif layout == "liste" and len(pkg.get("liste") or []) >= 3:
            first = L.liste(pkg, bg, ink, acc, more=more)
        elif layout == "zitat" and pkg.get("zitat"):
            first = L.zitat(pkg, bg, ink, acc, more=more)
        else:
            first = cover_ohne_gesichter(pkg, photo, more=more, wagnis=wagnis, seed=seed)
    except Exception:      # noqa: BLE001 – ein neues Layout darf nie den Post kosten
        first = cover_ohne_gesichter(pkg, photo, more=more, wagnis=wagnis, seed=seed)
    out = [first]
    for i, s in enumerate(slides):
        m = i < len(slides) - 1 or bool(fotoslide)
        if s.get("key") and len(str(s["key"])) <= 14:
            out.append(L.fakt_slide(pkg, s, bg, ink, acc, more=m))
        else:
            out.append(L.text_slide(pkg, s, bg, ink, acc, more=m))
    if fotoslide:          # das Bild einmal richtig zeigen: echte Farben – hinten, nicht direkt nach dem Cover
        out.append(photo_slide(pkg, photo, credit, more=False, wagnis=wagnis, rnd=random.Random(seed)))
    return out


def _verdeckt(pkg, photo, more, wagnis, seed, w=1080, h=1350):
    """Welche Gesichter verdeckt die Schrift? Trick: Kachel einmal mit Foto, einmal mit leerem Foto rendern – wo beide
    gleich sind, liegt Schrift, Schiene oder Schild drüber. Liefert (verdeckte Gesichter, Maske-Zeilenende je Gesicht)."""
    import numpy as np
    fit = ImageOps.fit(photo.convert("RGB"), (w, h), Image.LANCZOS)
    faces = _faces(fit)
    if not faces:
        return [], fit
    a = np.asarray(cover(pkg, fit, more=more, wagnis=wagnis, rnd=random.Random(seed)).convert("L"), dtype=np.int16)
    leer = Image.new("RGB", (w, h), (128, 128, 128))
    b = np.asarray(cover(pkg, leer, more=more, wagnis=wagnis, rnd=random.Random(seed)).convert("L"), dtype=np.int16)
    same = np.abs(a - b) < 10
    photo_var = np.asarray(fit.convert("L"), dtype=np.int16)
    same &= np.abs(photo_var - 128) > 12          # wo das Foto selbst grau ist, sagt der Vergleich nichts
    hits = []
    for (x, y, fw, fh) in faces:
        box = same[y:y + fh, x:x + fw]
        if box.size and box.mean() > 0.18:
            rows = np.where(same[:, x:x + fw].mean(axis=1) > 0.25)[0]
            unten = int(rows[rows < y + fh].max()) if len(rows[rows < y + fh]) else y
            hits.append((x, y, fw, fh, unten))
    return hits, fit


def cover_ohne_gesichter(pkg, photo, more=True, wagnis=False, seed=None):
    """Titelkachel, bei der Überschrift und Schild keine Gesichter verdecken (6.12.: Schild über den Gesichtern der
    Schwimmoper-Gründer). Erst Foto nach unten schieben, sonst das Schild weglassen."""
    rnd = lambda: random.Random(seed)
    if photo is None:
        return cover(pkg, photo, more=more, wagnis=wagnis, rnd=rnd())
    try:
        hits, fit = _verdeckt(pkg, photo, more, wagnis, seed)
    except Exception:      # noqa: BLE001
        hits = []
    if not hits:
        return cover(pkg, photo, more=more, wagnis=wagnis, rnd=rnd())
    w, h = fit.size
    dy = max(u + 40 - y for (x, y, fw, fh, u) in hits)
    if dy <= int(h * 0.55):
        # Foto tiefer setzen, oben mit dem gespiegelten Bildrand auffüllen
        moved = Image.new("RGB", (w, h))
        moved.paste(fit, (0, dy))
        # oben auffüllen: obersten Bildstreifen weich gezogen statt gespiegelt (Spiegeln zeigte kopfstehende Gesichter)
        from PIL import ImageFilter
        top = fit.crop((0, 0, w, max(8, min(40, h)))).resize((w, dy)).filter(ImageFilter.GaussianBlur(18))
        moved.paste(top, (0, 0))
        hits2, _ = _verdeckt(pkg, moved, more, wagnis, seed)
        if not hits2:
            return cover(pkg, moved, more=more, wagnis=wagnis, rnd=rnd())
    ohne = {**pkg, "schild": "", "options": []}
    hits3, _ = _verdeckt(ohne, fit, more, wagnis, seed)
    if not hits3:
        return cover(ohne, fit, more=more, wagnis=wagnis, rnd=rnd())
    # Nichts ist ganz frei: die Variante nehmen, die am wenigsten Gesicht verdeckt (verschoben und/oder ohne Schild)
    varianten = [(pkg, fit), (ohne, fit)]
    if dy <= int(h * 0.55):
        varianten += [(pkg, moved), (ohne, moved)]

    def verdeckt(v):
        hs, _ = _verdeckt(v[0], v[1], more, wagnis, seed)
        return sum(max(0, min(fh, u - y)) * fw for (x, y, fw, fh, u) in hs)
    best = min(varianten, key=verdeckt)
    return cover(best[0], best[1], more=more, wagnis=wagnis, rnd=rnd())


def _photo_ok(photo):
    """Nur Fotos, die groß genug sind, um unverfiltert gezeigt zu werden."""
    return min(photo.size) >= 600


def _faces(img):
    """Gesichter im Foto (Rechtecke). Ohne OpenCV: keine – dann entscheidet die Bildruhe allein."""
    try:
        import cv2
        import numpy as np
        g = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2GRAY)
        out = []
        g = cv2.equalizeHist(g)            # alte, flaue Porträts (Domagk 10.12.) wurden sonst nicht erkannt
        for name, nb in (("haarcascade_frontalface_default.xml", 5), ("haarcascade_frontalface_alt2.xml", 4),
                         ("haarcascade_profileface.xml", 5)):
            casc = cv2.CascadeClassifier(cv2.data.haarcascades + name)
            out += [tuple(int(v) for v in f) for f in casc.detectMultiScale(g, 1.1, nb, minSize=(44, 44))]
        return out
    except Exception:      # noqa: BLE001
        return []


def _busy(img, box):
    """Wie unruhig ist ein Bildbereich (Kanten)? Text gehört auf ruhige Flächen."""
    from PIL import ImageFilter, ImageStat
    return ImageStat.Stat(img.crop(box).convert("L").filter(ImageFilter.FIND_EDGES)).mean[0]


def photo_slide(pkg: dict, photo: Image.Image, credit: str = "", more=True, wagnis=False, rnd=None):
    """Fotokachel: das Foto groß und in echten Farben. Darauf ein fetter Titel ohne Kasten (Größe wie die
    Unterzeilen), oben oder unten – dort, wo kein Gesicht ist und das Bild ruhig ist. Nachweis steht in der Caption."""
    rubric = pkg.get("rubric", "news")
    with canvas(1080, 1350):
        bg, ink = palette(rubric, wagnis, rnd, pkg.get("farbe"))
        img = ImageOps.fit(photo.convert("RGB"), (cd.W, cd.H), Image.LANCZOS, centering=(0.5, 0.45))
        ry = cd.rail(img, ink, cd.LABELS.get(rubric, cd.LABELS["news"]), bg)
        titel = (pkg.get("foto_text") or "").strip().lower()
        if titel:
            f = cd.brico(104, 800, 75, 96)
            lines = cd.wrap(titel, f, cd.W - 2 * cd.M)[:3]
            while len(lines) > 2 and f.size > 76:
                f = cd.brico(f.size - 8, 800, 75, 96)
                lines = cd.wrap(titel, f, cd.W - 2 * cd.M)[:3]
            lh = int(f.size * 0.98)
            th = lh * len(lines)
            zonen = {"oben": (0, ry + 40, cd.W, ry + 40 + th + 40),
                     "unten": (0, cd.H - 190 - th, cd.W, cd.H - 150)}
            faces = _faces(img)

            def kosten(z):
                x0, y0, x1, y1 = zonen[z]
                hit = sum(max(0, min(y1, fy + fh) - max(y0, fy)) * max(0, min(x1, fx + fw) - max(x0, fx))
                          for fx, fy, fw, fh in faces)
                return hit * 10 + _busy(img, zonen[z])
            z = min(zonen, key=kosten)
            x0, y0, x1, y1 = zonen[z]
            # weicher Schatten hinter der Schrift, damit sie auf jedem Foto lesbar ist
            scrim = Image.new("L", (cd.W, y1 - y0 + 160), 0)
            ds = ImageDraw.Draw(scrim)
            for k in range(scrim.height):
                mid = abs(k - scrim.height / 2) / (scrim.height / 2)
                # kräftiger als zuvor (120): helle Schrift auf hellem Himmel war zweimal zu schwach
                ds.line((0, k, cd.W, k), fill=int(185 * (1 - mid) ** 1.3))
            dark = Image.new("RGB", scrim.size, C["brombeer"])
            img.paste(dark, (0, y0 - 80), scrim)
            d = ImageDraw.Draw(img)
            y = y0 + 10
            for line in lines:
                d.text((cd.M, y), line, font=f, fill=C["creme"])
                y += lh
        if more:
            cd.swipe_hint(img, C["creme"], plate=C["brombeer"])
        return cd.grain(img, 0.01)

def story(pkg: dict, photo=None, wagnis=False, seed=None) -> Image.Image:
    return cover(pkg, photo, more=False, wagnis=wagnis, rnd=random.Random(seed), w=1080, h=1920)


def damals(pkg: dict, old: Image.Image, new: Image.Image | None, more=True) -> list[Image.Image]:
    """damals/heute: oben das alte Foto, darunter das neue – beide hängen an der Schiene, wie alles bei uns."""
    with canvas(1080, 1350):
        ink, bg = C["brombeer"], C["creme"]
        img = Image.new("RGB", (cd.W, cd.H), bg)
        ry = cd.rail(img, ink, cd.LABELS["history"], bg)
        gap, couple = cd.HANG, 26
        h_each = (cd.H - ry - gap - couple - cd.S["l"]) // 2
        w = cd.W - 2 * cd.M
        boxes = [(old, f"damals · {pkg.get('schild') or 'früher'}"), (new, "heute")] if new is not None else [(old, f"damals · {pkg.get('schild') or 'früher'}")]
        if new is None:
            h_each = cd.H - ry - gap - cd.S["xl"]
        d = ImageDraw.Draw(img)
        y = ry + gap
        prev_bottom = ry
        for i, (photo, label) in enumerate(boxes):
            ph = ImageOps.fit(photo.convert("RGB"), (w, h_each), Image.LANCZOS)
            for gx in (cd.M + cd.S["l"], cd.M + w - cd.S["l"]):     # Aufhänger hinter dem Foto
                d.line((gx, prev_bottom - (0 if i == 0 else 10), gx, y + 10), fill=ink, width=cd.STROKE)
                if i == 0:
                    cd.bracket(img, gx, ry, ink)
            img.paste(ph, (cd.M, y))
            fg, sbg = (ink, C["zitrone"])
            s = cd.schild_block(label, 72, fg=fg, bg=sbg)
            img.paste(s, (cd.M + cd.S["m"], y + h_each - s.height - cd.S["m"]), s)
            prev_bottom = y + h_each
            y += h_each + couple
        if more and pkg.get("slides"):
            cd.swipe_hint(img, bg, ink=ink)
        return [cd.grain(img, 0.015)]


def community(photo: Image.Image, credit: str) -> Image.Image:
    """Echte Fotos von echten Leuten: kein Filter, nur die Schiene. Credit steht in der Caption."""
    with canvas(1080, 1350):
        img = ImageOps.fit(photo.convert("RGB"), (cd.W, cd.H), Image.LANCZOS)
        cd.rail(img, C["brombeer"], cd.LABELS["photo"], C["creme"])
        return img


def jpeg(img: Image.Image, q=92) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=q, optimize=True)
    return buf.getvalue()


def with_illustration(cover, pkg, name):
    """Piktogramm unten auf die Titelkachel setzen (Platz unter Hook und Schild)."""
    from . import illus
    bg, ink = palette(pkg.get("rubric", "news"), False, None, pkg.get("farbe"))
    ill = {"signal_for_help": illus.signal_for_help}[name](ink, bg, width=820)
    im = cover.convert("RGBA")
    x = (im.width - ill.width) // 2
    y = im.height - ill.height - 150
    im.alpha_composite(ill, (x, y))
    return im.convert("RGB")
