"""Ein Takt der Engine (läuft alle 10 Minuten über GitHub Actions).

Ablauf: Gedächtnis laden → Telegram lesen → sammeln & sichten → planen → produzieren → posten
→ Tagesaufgaben (Radar, Statistik, Bericht) → Gedächtnis speichern. Jeder Schritt ist für sich
abgesichert: Wenn eine Quelle oder ein Schritt hakt, läuft der Rest weiter und du bekommst einen Alarm.
"""
from __future__ import annotations

import json
import time
import random
import re
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml
from PIL import Image

from . import pool as ideenpool, vorbild, commons, radar, sources, lernen
from .brain import Brain, stub
from .design import render
from .graph import GraphClient
from .llm import LLM
from .store import Store
from .telegram import Telegram

STATE = "_engine/state.json"
AD = re.compile(r"#(ad|anzeige|werbung|sponsored|gifted|kooperation)\b|\b(anzeige|werbung|rabattcode|gutscheincode)\b", re.I)
RULES = "_engine/regeln.md"
LESSONS = "_engine/gelernt.md"     # selbst gelernte Regeln (Bildkontrolle + deine Kritik)


def _fp(token) -> str:
    """Fingerabdruck des ganzen Schlüssels (die ersten Zeichen sind bei Meta-Schlüsseln oft gleich)."""
    import hashlib
    return "h" + hashlib.sha256((token or "").encode()).hexdigest()[:16]


def make_store(secrets, root):
    """Auf GitHub: alles in GitHub (Pages + verschlüsseltes Gedächtnis). Lokal: Ordner local_store/."""
    import os
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if repo and token:
        from .gitstore import GitStore
        from .config import state_keys
        key = state_keys(secrets)
        return GitStore(repo, token, key, pages_dir=root / "pages")
    return Store(secrets, root / "local_store")


def default_state():
    return {"v": 3, "ig_user_id": None, "chat_id": None, "tg_offset": 0, "paused": False, "seen": {}, "items": {},
            "stories": {}, "queue": [], "posted": [], "done": {}, "radar": [], "accounts": {}, "stats": {},
            "ideen": [], "entdeckt": {}, "kandidaten": {}, "kurs": "",
            "used": [], "used_photos": [], "log": [], "alerts": {}, "followers": {}, "bildfreigaben": {},
            "angefragt": {}, "anfragen": {}, "dm_seen": {}, "ratings": {}, "abgelehnt": {}}


def dhash(raw: bytes) -> int:
    """64-Bit-Bildfingerabdruck: gleiche Fotos (auch verkleinert/leicht beschnitten) haben fast denselben Wert."""
    import io
    im = Image.open(io.BytesIO(raw)).convert("L").resize((9, 8), Image.LANCZOS)
    px = list(im.getdata())
    v = 0
    for y in range(8):
        for x in range(8):
            v = (v << 1) | (px[y * 9 + x] > px[y * 9 + x + 1])
    return v


BLAU = re.compile(r"festnahm|festgenommen|polizei|brand|feuer|unfall|raub|messer|tot\b|leiche|überfall|einbruch|"
                  r"ermittl|verletz|schüss|staatsanwalt|tatverdächt|gewalt|razzia", re.I)

WTAL = re.compile(r"wupper|elberfeld|barmen|vohwinkel|cronenberg|ronsdorf|beyenburg|langerfeld|oberbarmen|"
                  r"schwebebahn|nordbahntrasse|döppersberg|ölberg|uellendahl|heckinghausen|sonnborn|katernberg|"
                  r"talzeit|\btal\b|wsw|bergische uni", re.I)


class Engine:
    def __init__(self, cfg, secrets, *, store=None, graph=None, llm=None, telegram=None, http=requests,
                 now: datetime | None = None, dry=False):
        self.cfg, self.s, self.http, self.dry = cfg, secrets, http, dry
        self.root = Path(cfg["_root"])
        self.tz = ZoneInfo(cfg.get("timezone", "Europe/Berlin"))
        self._now = now
        self.store = store or make_store(secrets, self.root)
        self.st = {**default_state(), **self.store.read_json(STATE, {})}
        if graph is not None:
            self.graph = graph
        elif secrets.IG_TOKEN:
            # verlängerter Token aus dem Gedächtnis hat Vorrang, solange er zum Secret gehört
            tok = secrets.IG_TOKEN
            if self.st.get("ig_token") and self.st.get("ig_token_from") == _fp(secrets.IG_TOKEN):
                tok = self.st["ig_token"]
            self.graph = GraphClient(tok, self.st.get("ig_user_id"), cfg["account"]["graph_api_version"])
        else:
            self.graph = None
        live_llm = secrets.CLAUDE_CODE_OAUTH_TOKEN or secrets.ANTHROPIC_API_KEY
        self.llm = llm or LLM(secrets, cfg["llm"], stub=None if (live_llm and not dry) else stub)
        rules = (self.root / "data/redaktion.md").read_text(encoding="utf-8")
        learned = (self.store.get(RULES) or b"").decode("utf-8")
        lessons = (self.store.get(LESSONS) or b"").decode("utf-8")
        # Selbst gelernte Bildregeln, die der Fotokachel widersprechen (Cover eingefärbt + dasselbe Foto in echten
        # Farben ist gewollt): raus. Am 9.–12.12. hat so eine Lehre 4 von 11 Posts unnötig zurückgewiesen.
        widerspruch = re.compile(r"(dasselbe|selbe|gleiche)s? (Foto|Bild)|Foto-?Wiederhol|Doppler|Dopplung", re.I)
        if lessons and any(widerspruch.search(z) for z in lessons.splitlines()):
            raus = [z for z in lessons.splitlines() if widerspruch.search(z)]
            lessons = "\n".join(z for z in lessons.splitlines() if not widerspruch.search(z)) + "\n"
            try:
                self.store.put(LESSONS, lessons.encode("utf-8"))
            except Exception:      # noqa: BLE001
                pass
            self._lehren_raus = raus
        vb = self.st.get("vorbild") or ""
        self.brain = Brain(self.llm, cfg, rules + ("\n" + learned if learned else "")
                           + ("\n\nSELBST GELERNT (aus Bildkontrolle und Kritik, verbindlich)\n" + lessons if lessons else "")
                           + ("\n\nVORBILD-STUDIE (was bei unseren Vorbildern gut läuft – Muster übernehmen, nie Texte)\n" + vb
                              if vb else ""))
        self.tg = telegram or Telegram(secrets.TELEGRAM_TOKEN, self.st, http=http, dry=dry)
        self.errors: list[str] = []
        self.k = cfg["takt"]

    # ── Hilfen ──────────────────────────────────────────────
    def now(self):
        return (self._now or datetime.now(timezone.utc)).astimezone(self.tz)

    def ts(self):
        return self.now().timestamp()

    def today(self):
        return self.now().date().isoformat()

    def log(self, msg):
        # Zugangsdaten nie ins (öffentliche) Protokoll: Telegram-Bot-Token in URLs, access_token-Parameter …
        msg = re.sub(r"bot\d{6,}:[A-Za-z0-9_-]{20,}", "bot<geheim>", str(msg))
        msg = re.sub(r"(access_token|token|key)=[^&\s'\"]+", r"\1=<geheim>", msg)
        print(f"  · {msg}", flush=True)       # auch ins GitHub-Protokoll, damit man sieht, woran es hakt
        self.st["log"].append(f"{self.now():%m-%d %H:%M} {msg}")
        self.st["log"] = self.st["log"][-400:]

    def step(self, name, fn, *a):
        try:
            return fn(*a)
        except Exception as e:      # noqa: BLE001 – ein Schritt darf den Takt nicht stoppen
            self.errors.append(f"{name}: {e}")
            self.log(f"FEHLER {name}: {e}")
            if self.dry:
                traceback.print_exc()

    def at(self, hhmm: str) -> datetime:
        h, m = map(int, hhmm.split(":"))
        return self.now().replace(hour=h, minute=m, second=0, microsecond=0)

    def once(self, key) -> bool:
        """True genau einmal pro Tag und Schlüssel."""
        k = f"{self.today()}:{key}"
        if self.st["done"].get(k):
            return False
        self.st["done"][k] = True
        return True

    def feed_today(self):
        return [p for p in self.st["posted"] if p["day"] == self.today() and p["kind"] in ("feed", "reel")]

    # ── Takt ────────────────────────────────────────────────
    def tick(self):
        self.step("setup", self.setup)
        self.step("telegram", self.read_telegram)
        h = self.now().hour + self.now().minute / 60
        active = self.k["active_hours"][0] <= h < self.k["active_hours"][1]
        bound = self.st.get("chat_id") or not self.tg.live      # ohne verbundenen Chat wird nichts gepostet
        if not bound and self.once("hinweis-start"):
            self.log("warte auf /start im Telegram-Bot")
        if not self.st["paused"] and active and bound:
            self.step("sammeln", self.collect)
            self.step("planen", self.plan)
            self.step("postfach", self.check_dms)
            self.step("repost-kommentare", self.check_repost_comments)
            self.step("kommentare", self.check_comments)
            self.step("gelöscht", self.gelöscht_merken)
            self.step("resonanz", self.resonanz_scan)
            self.step("ideenpool", self.refill_pool)
            self.step("vorbild-puls", self.snapshot_models)
            self.step("vorbild", self.study_models)
            self.step("hashtags", self.scout_hashtags)
            self.step("produzieren", self.produce)
            self.step("vorrat", self.fill_vorrat)
            self.step("fotopool", self.refresh_tagpool)
            self.step("posten", self.publish_due)
        self.step("tagesaufgaben", self.daily)
        self.step("werkstatt-wache", self.werkstatt_wache)
        if bound:
            self.step("hashtag-wache", self.run_wache)
        self.alarm()
        self.cleanup()
        self.save_state()
        self.store.close()
        return self.errors

    def save_state(self, push=False):
        """Gedächtnis schreiben – darf nie an einem einzelnen nicht speicherbaren Wert scheitern, sonst wiederholt der
        nächste Takt schon Erledigtes (so am 28.11.: drei Mal derselbe Post). push=True schiebt es sofort hoch."""
        try:
            self.store.write_json(STATE, self.st)
        except TypeError:
            bad = []

            def clean(x, path):
                if isinstance(x, dict):
                    return {k: clean(v, f"{path}.{k}") for k, v in x.items()}
                if isinstance(x, (list, tuple)):
                    return [clean(v, f"{path}[{i}]") for i, v in enumerate(x)]
                if x is None or isinstance(x, (str, int, float, bool)):
                    return x
                bad.append(f"{path} ({type(x).__name__})")
                return None
            self.st = clean(self.st, "st")
            self.log(f"gedächtnis: nicht speicherbare Werte entfernt: {', '.join(bad[:5])}")
            self.store.write_json(STATE, self.st)
        if push and hasattr(self.store, "close"):
            try:
                self.store.close()        # sofort sichern (Medien + Gedächtnis)
            except Exception as e:      # noqa: BLE001
                self.log(f"gedächtnis: sofortiges Sichern fehlgeschlagen ({str(e)[:80]})")

    def setup(self):
        for z in getattr(self, "_lehren_raus", None) or []:
            self.log(f"lehre entfernt (widerspricht der Fotokachel): {z.strip()[:120]}")
        self._lehren_raus = []
        new_secret = _fp(self.s.IG_TOKEN) != self.st.get("ig_token_from") and not self.st.get("ig_direct")
        if self.graph is not None and (not self.st.get("ig_user_id") or new_secret):
            keep = self.st.get("ig_token")
            try:
                if new_secret:                # neuer Schlüssel im Secret → frisch verbinden
                    self.graph.token, self.graph.page_token = self.s.IG_TOKEN, None
                if self.s.APP_SECRET and not getattr(self.graph, "ig_login", False):
                    self.graph.exchange_long_lived(str(self.cfg["account"].get("meta_app_id", "")), self.s.APP_SECRET)
                ig, name = self.graph.discover_ig_user()
            except Exception:
                if not keep:
                    raise
                # Schlüssel im Secret schon verbraucht/abgelaufen, aber der Dauer-Schlüssel steht noch: weiter mit dem
                self.graph.token, self.graph.page_token = keep, None
                ig, name = self.graph.discover_ig_user()
                self.st["ig_user_id"], self.st["ig_token_from"] = ig, _fp(self.s.IG_TOKEN)
                self.st["page_id"] = getattr(self.graph, "page_id", None) or self.st.get("page_id")
                self.graph.token = getattr(self.graph, "page_token", None) or keep
                self.st["ig_token"] = self.graph.token
                return
            self.st["ig_user_id"] = ig
            self.st["ig_direct"] = bool(getattr(self.graph, "ig_login", False))
            self.st["ig_token"], self.st["ig_token_from"] = None, _fp(self.s.IG_TOKEN)
            if getattr(self.graph, "page_token", None) and not self.st["ig_direct"]:
                # Nutzer-Token läuft nach 60 Tagen ab, der Seiten-Token daraus nie → ab jetzt den nehmen
                self.st["page_id"] = self.graph.page_id
                self.st["ig_token"], self.st["ig_token_from"] = self.graph.page_token, _fp(self.s.IG_TOKEN)
                self.graph.token = self.graph.page_token
            self.log(f"Instagram verbunden: @{name} ({ig})")
            self.tg.say(f"Instagram ist verbunden (@{name}). Ab jetzt poste ich selbst.")
        if self.graph is not None:
            self.graph.ig = self.st["ig_user_id"]
            if self.st.get("page_id") and not getattr(self.graph, "page_token", None):
                self.graph.page_id, self.graph.page_token = self.st["page_id"], self.graph.token
            if self.st.get("ig_direct") and not getattr(self.graph, "ig_login", True):
                self.graph.ig_login = True        # Portfolio-Schlüssel: direkt über graph.instagram.com
                self.graph.base = "https://graph.instagram.com/" + self.graph.base.rsplit("/", 1)[1]
        if hasattr(self.store, "ensure_pages") and self.once("pages"):
            if not self.store.ensure_pages():
                self.log("GitHub Pages ist aus – bitte in Settings → Pages einschalten (Branch gh-pages)")

    # ── Ideen-Postfach ──────────────────────────────────────
    def add_idea(self, ev):
        if isinstance(ev, str):
            ev = {"type": "idea", "text": ev}
        text = ev.get("text", "")
        if ev["type"] == "voice":
            try:
                from .voice import transcribe
                text = transcribe(self.tg.download(ev["file_id"]))
            except Exception as e:      # noqa: BLE001
                self.log(f"sprachnachricht: {str(e)[:120]}")
                self.tg.say("Deine Sprachnachricht konnte ich gerade nicht abhören. Schick sie bitte nochmal oder schreib sie kurz als Text.")
                return
        if not text.strip():
            return
        self.st["ideen"].append({"id": f"i{int(self.ts())}", "text": text.strip()[:2000], "ts": self.ts(), "status": "offen"})
        n = sum(1 for i in self.st["ideen"] if i["status"] == "offen")
        kurz = text.strip() if len(text.strip()) <= 160 else text.strip()[:160].rsplit(" ", 1)[0] + " …"
        self.tg.say(f"Idee notiert: „{kurz}“\nDaraus mache ich in den nächsten Tagen einen Post. Offene Ideen: {n}.")

    def understand(self, ev):
        """Freie Nachricht von dir: Idee? Befehl? Frage? Erst verstehen, dann handeln."""
        if ev["type"] == "voice":
            try:
                from .voice import transcribe
                ev = {"type": "idea", "text": transcribe(self.tg.download(ev["file_id"])), "voice": True}
            except Exception as e:      # noqa: BLE001
                self.log(f"sprachnachricht: {str(e)[:120]}")
                return self.tg.say("Deine Sprachnachricht konnte ich gerade nicht abhören. Schick sie bitte nochmal oder schreib sie kurz als Text.")
        text = (ev.get("text") or "").strip()
        if not text:
            return
        pend = self.pending_post()
        if pend and re.fullmatch(r"(passt|ok|okay|gut so|kann raus|raus damit|geht raus|top|perfekt)[ .!👍]*", text, re.I):
            return self.approve(pend)
        if pend and re.fullmatch(r"(weg damit|weg|nee|nein|verwerfen)[ .!]*", text, re.I):
            return self.reject(pend)
        ctx = {"status": self.status_text(), "letzte_schritte": self.st["log"][-12:],
               "verworfen": [{"was": " ".join(a["draft"].get("hook") or []), "grund": a.get("grund", "")[:200]}
                             for a in self.st.get("verworfen", [])[-3:]],
               "offene_ideen": [i["text"][:80] for i in self.st["ideen"] if i["status"] == "offen"][-8:]}
        if pend:
            pk = pend["pkg"]
            ctx["wartender_post"] = {"hook": " ".join(pk.get("hook") or []),
                                     "slides": [str(x)[:160] for x in (pk.get("slides") or [])][:6]}
        try:
            r = self.brain.understand(text, ctx)
        except Exception as e:      # noqa: BLE001 – im Zweifel nichts verlieren
            self.log(f"nachricht verstehen: {str(e)[:80]}")
            r = {"art": "aenderung" if pend and re.search(r"änder|statt|fehlt|mehr über|zu (lang|kurz)|schild|slide|kachel|caption", text, re.I) else "idee"}
        art, cmd = r.get("art", "idee"), r.get("befehl")
        if pend and art == "aenderung":
            self.tg.say("Verstanden, ich baue den wartenden Post mit deiner Änderung um. Die neue Fassung kommt gleich.")
            return self.revise({"text": text, "msg": str(pend["tg"])})
        if pend and art == "freigabe":
            return self.approve(pend)
        if pend and art == "verwerfen":
            return self.reject(pend)
        if art == "befehl" and cmd == "jetzt":
            return self.post_now()
        if art == "befehl" and cmd == "neu":
            return self.scrap_and_new(text)
        if art == "befehl" and cmd == "details":
            self.st["verbose"] = not self.st.get("verbose")
            return self.tg.say("Ab jetzt zeige ich dir jede Ablehnung mit Begründung." if self.st["verbose"]
                               else "Alles klar, ich arbeite ab jetzt leise und melde mich nur mit fertigen Posts.")
        if art == "befehl" and cmd == "verworfen":
            return self.show_dropped(2 if "alle" in text.lower() else 1)
        if art == "befehl" and cmd in ("status", "ideen", "tipps", "vorbild", "stopp", "weiter"):
            return self.read_telegram_cmd(cmd)
        if art == "regel" and r.get("regel"):
            return self.read_telegram_cmd("regel", r["regel"])
        if art == "frage" and r.get("antwort"):
            return self.tg.say(r["antwort"][:1500])
        # Nicht raten: klingt es nicht eindeutig nach einer neuen Idee (Kritik, Korrektur, „immer/nie/soll“, oder ein
        # Post wartet gerade), frag mit Knöpfen nach, statt es stumm als Idee abzulegen.
        klar_idee = re.match(r"\s*(idee|neuer post|post (über|zu|von)|mach (mal )?(einen|ne|nen) post)", text, re.I)
        unklar = pend or re.search(r"\b(immer|nie|niemals|soll|sollte|muss|falsch|scheiß|kacke|warum|wieso|nicht|zu "
                                    r"(lang|kurz|groß|klein)|besser|schlecht|hässlich|bitte)\b", text, re.I)
        if unklar and not klar_idee:
            rid = f"r{int(self.ts())}{random.randint(10, 99)}"
            self.st.setdefault("rueckfragen", {})[rid] = {"text": text, "pend": pend["id"] if pend else None,
                                                         "ts": self.ts()}
            knoepfe = [("💡 Idee", "ri"), ("📏 Regel", "rr"), ("✖️ nichts", "rx")]
            if pend:
                knoepfe.insert(1, ("✏️ Änderung", "ra"))
            self.tg.ask("Wie soll ich das nehmen?" + (f" (Wartender Post: „{' '.join(pend['pkg'].get('hook') or [])}“)"
                                                      if pend else ""), knoepfe, rid)
            return
        self.add_idea({"type": "idea", "text": text})

    def add_rule(self, text):
        old = (self.store.get(RULES) or b"").decode("utf-8")
        self.store.put(RULES, (old + f"- {text.strip()} ({self.today()})\n").encode("utf-8"))
        self.brain.rules += f"\n- {text.strip()}"
        self.tg.say("Regel gemerkt. Sie gilt ab dem nächsten Post.")

    def read_telegram_cmd(self, cmd, arg=""):
        """Kurzbefehle auch aus normalen Sätzen heraus ausführen."""
        if cmd == "regel":
            ev = {"type": "command", "cmd": "regel", "text": arg}
        else:
            ev = {"type": "command", "cmd": cmd}
        self.tg._inject = [ev]
        self.read_telegram()

    def pending_post(self):
        """Der zuletzt gezeigte Post, der auf deine Antwort wartet."""
        w = [x for x in self.st["queue"] if x["status"] == "waiting" and x.get("tg") and x.get("pkg")]
        return max(w, key=lambda x: x.get("timeout", 0)) if w else None

    def approve(self, q):
        q.update(status="ready", label=False, approved=True)
        self.tg.mark(q.get("tg"), "Freigegeben ✓")
        self.tg.say("Freigegeben, geht im nächsten Sendeplatz raus.")

    def reject(self, q):
        q["status"] = "dropped"
        self.tg.mark(q.get("tg"), "Verworfen")
        self.log(f"verworfen von dir: {q['id']}")
        self.tg.say("Verworfen.")

    def revise(self, ev):
        """Antwort auf eine Vorschau = Kritik. Post neu schreiben, neu prüfen, neue Vorschau schicken."""
        text = ev.get("text") or ""
        if ev.get("file_id"):
            from .voice import transcribe
            text = transcribe(self.tg.download(ev["file_id"]))
        if text.strip():
            self.st.setdefault("kritik", []).append(text.strip()[:500])
            self.st["kritik"] = self.st["kritik"][-60:]
        if re.search(r"langweilig|holzweg|interessiert (doch )?(keinen|niemanden)|neues thema|weg damit", text, re.I):
            return self.scrap_and_new(text)
        dropped_id = self.st.get("verworfen_msg", {}).get(str(ev.get("msg")))
        if dropped_id:
            old = next((x for x in self.st["queue"] if x["id"] == dropped_id), None)
            if old:
                old.update(status="new", qa_note=f"Der Chef will diesen verworfenen Post doch. Seine Kritik: {text}",
                           rv_try=0, qa_try=0, archiviert=False)
                return self.tg.say("Alles klar, ich baue ihn mit deiner Kritik neu. Die Vorschau kommt gleich.")
        q = next((x for x in self.st["queue"] if str(x.get("tg")) == ev["msg"] or ev["msg"] in (x.get("tg_extra") or [])), None)
        if not q or q["status"] not in ("waiting", "ready") or not q.get("pkg"):
            self.add_idea(f"Post neu machen. Kritik: {text}")
            self.tg.say("Der Post ist schon raus oder verworfen. Ich mache ihn mit deiner Kritik neu, er kommt in einem der nächsten Sendeplätze. "
                        "Soll das für alle Posts gelten, schreib „regel:“ davor.")
            return
        if ev.get("photo_id"):
            return self.photo_reply(q, text, self.tg.download(ev["photo_id"]))
        if not re.search(r"neu aufbauen|komplett neu|ganz neu|neu schreiben|von vorn", text, re.I):
            return self.edit_post(q, text)
        old = q["pkg"]
        mat = self.material(q)
        text_mat = {k: v for k, v in mat.items() if not k.startswith("_")} if isinstance(mat, dict) else mat
        note = (f"ÜBERARBEITUNG. Kritik vom Chef, unbedingt umsetzen: «{text}». "
                f"Bisherige Fassung (nicht wiederholen, besser machen): {json.dumps({k: old.get(k) for k in ('hook', 'schild', 'slides', 'caption')}, ensure_ascii=False)}")
        pkg = self.brain.write(q["mode"] if q["mode"] in ("meldung", "nachdreh", "warum", "rubrik", "damals", "events",
                                                          "kurios", "frag", "spotlight", "idee") else "meldung",
                               text_mat, note=note)
        rev = self.brain.review(pkg, text_mat)
        pkg.update(rev.get("fixes") or {})
        pkg["risk"] = max(pkg.get("risk", "gruen"), rev.get("risk", "gruen"), key=["gruen", "gelb", "rot"].index)
        pkg["public_interest"] = bool(rev.get("public_interest", pkg.get("public_interest")))
        self.tg.mark(q.get("tg"), "Überarbeitet, neue Version unten ↓")
        q["pkg"], q["status"] = pkg, "new"
        photo, credit = self.pick_photo(q, pkg)
        self.fix_rubric(q, pkg)
        imgs = render.carousel(pkg, photo, seed=q["id"] + "r")
        q["media"] = [self.store.media(f"{int(self.ts())}-{q['id']}-r{n}.jpg", render.jpeg(im)) for n, im in enumerate(imgs)]
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(imgs[0], 85)
        q["credit"] = credit
        q["approved_feedback"] = text
        # nach deiner Kritik immer erst wieder zeigen, nicht allein posten
        q["caption"] = self.caption(pkg, credit)
        q.update(status="waiting", on_timeout="drop", timeout=self.ts() + 6 * 3600)
        if getattr(self, "_video", {}).get(q["id"]):
            self.tg.video(self._video[q["id"]], "Reel" if q.get("kind") == "reel" else "Erste Kachel als Animation")
        q["tg"] = self.tg.preview(self._cover[q["id"]], f"neue fassung nach deiner kritik:\n\n{q['caption'][:800]}", q["id"])
        if self.tg.live and self.tg.chat and len(imgs) > 1:
            try:
                q["tg_extra"] = self.tg.album([render.jpeg(im, 80) for im in imgs[1:]], "Die weiteren Slides") or []
            except Exception:
                pass

    def photo_reply(self, q, text, data):
        """Du schickst ein Foto als Antwort auf die Vorschau: genau dieses Bild kommt in den Hintergrund.
        Fotograf: @name in der Bildunterschrift, sonst Rückfrage. „eigenes foto“ = ohne Nachweis."""
        q["foto_wartet"] = self.store.media(f"{int(self.ts())}-{q['id']}-eingang.jpg", data)
        if re.search(r"@[A-Za-z0-9._]{2,30}", text) or re.search(r"eigene?s? foto|ohne (credit|nachweis)", text, re.I):
            return self.edit_post(q, text or "Dieses Foto als Hintergrund nehmen.")
        self.tg.say("Foto ist angekommen. Von wem ist es? Antworte auf die Vorschau mit dem @Instagram-Namen "
                    "(oder „eigenes foto“, dann ohne Nachweis). Erst dann baue ich es ein.")

    def edit_post(self, q, text):
        """Deine Änderung genau umsetzen – Rest, Foto und Farben bleiben. „neu aufbauen“ schreibt ihn komplett neu."""
        import io
        old = q["pkg"]
        try:
            mat = self.material(q) if q["mode"] != "foto" else {}
        except Exception:      # noqa: BLE001
            mat = {}
        text_mat = {k: v for k, v in mat.items() if not k.startswith("_")} if isinstance(mat, dict) else mat
        named = re.search(r"@([A-Za-z0-9._]{2,30})", text)
        r = self.brain.edit(old, text, text_mat)
        h = named.group(1) if named else (r.get("credit_handle") or "").lstrip("@")
        if r.get("frage") and not h and not r.get("aenderungen"):
            self.tg.say(r["frage"] + " Antworte einfach auf die Vorschau, der Post wartet so lange.")
            return
        pkg = {**old, **{k: v for k, v in (r.get("aenderungen") or {}).items()
                         if k in ("hook", "schild", "slides", "caption", "options", "hashtags")}}
        credit = q.get("credit")
        if h:
            credit, q["tag_user"] = f"foto: @{h}", h
        photo = None
        eigen = re.search(r"eigene?s? foto|ohne (credit|nachweis)", text, re.I)
        if q.get("foto_wartet") and (h or eigen):          # dein geschicktes Foto, jetzt mit Fotograf
            try:
                photo = Image.open(io.BytesIO(self.fetch_bytes(q.pop("foto_wartet")))).convert("RGB")
                q["photo_url"] = self.store.media(f"{int(self.ts())}-{q['id']}-foto.jpg", render.jpeg(photo))
                if eigen and not h:
                    credit, q["tag_user"] = None, ""
            except Exception as e:      # noqa: BLE001
                self.log(f"änderung {q['id']}: geschicktes foto nicht lesbar ({str(e)[:60]})")
        elif r.get("neues_foto") or re.search(r"\b(hintergrund)?(bild|foto)\b", text, re.I) and \
                re.search(r"such|find|ander|neu|hintergrund|besser", text, re.I):
            wish = [r["photo_query"]] if r.get("photo_query") else []
            pkg["photo_queries"] = list(dict.fromkeys(wish + list(old.get("photo_queries") or [])))
            commons.ERRORS.clear()
            photo, c = self.pick_photo(q, pkg)
            if photo is None:
                # ehrlich sagen statt eine unveränderte Fassung als „gesucht“ zu verkaufen
                err = "; ".join(commons.ERRORS[-2:])
                self.tg.say("Ich habe kein passendes Foto mit Fotografen-Nachweis gefunden (gesucht: "
                            f"{', '.join(pkg['photo_queries'][:3]) or 'nichts Konkretes'}). "
                            + (f"Technisch hakte es: {err}. " if err else "")
                            + "Schick mir ein Foto als Antwort auf die Vorschau (am besten mit @Fotograf), "
                              "oder sag mir, wonach ich suchen soll. Der Post bleibt so lange liegen.")
                return
            credit = c or credit
            q["photo_url"] = self.store.media(f"{int(self.ts())}-{q['id']}-foto.jpg", render.jpeg(photo))
            if not any(r.get("aenderungen") or {}):
                r["was_geaendert"] = f"Hintergrundbild eingebaut ({(c or '').replace('foto: ', '')})"
        elif q.get("photo_url"):
            try:
                photo = Image.open(io.BytesIO(self.fetch_bytes(q["photo_url"]))).convert("RGB")
            except Exception as e:      # noqa: BLE001
                self.log(f"änderung {q['id']}: foto nicht mehr abrufbar ({str(e)[:60]})")
        if q["mode"] == "foto" and photo is not None:
            imgs = [render.community(photo, "")]
        else:
            imgs = render.carousel(pkg, photo, seed=q["id"] + "e")
        self.tg.mark(q.get("tg"), "Geändert, neue Version unten ↓")
        q["pkg"], q["credit"], q["approved_feedback"] = pkg, credit, text
        q["media"] = [self.store.media(f"{int(self.ts())}-{q['id']}-e{n}.jpg", render.jpeg(im)) for n, im in enumerate(imgs)]
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(imgs[0], 85)
        q["caption"] = self.caption(pkg, credit)
        q.update(status="waiting", on_timeout="drop", timeout=self.ts() + 6 * 3600)
        what = r.get("was_geaendert") or "geändert"
        if getattr(self, "_video", {}).get(q["id"]):
            self.tg.video(self._video[q["id"]], "Reel" if q.get("kind") == "reel" else "Erste Kachel als Animation")
        q["tg"] = self.tg.preview(self._cover[q["id"]], f"{what}:\n\n{q['caption'][:800]}", q["id"])
        if self.tg.live and self.tg.chat and len(imgs) > 1:
            try:
                q["tg_extra"] = self.tg.album([render.jpeg(im, 80) for im in imgs[1:]], "Die weiteren Slides") or []
            except Exception:      # noqa: BLE001
                pass

    def next_idea(self):
        if self.st["done"].get(f"{self.today()}:idee"):
            return None                     # höchstens eine Idee pro Tag, damit das Programm gemischt bleibt
        for i in self.st["ideen"]:
            if i["status"] == "offen":
                return i
        return None

    # ── Telegram ────────────────────────────────────────────
    def read_telegram(self):
        for ev in self.tg.poll():
            if ev["type"] in ("idea", "voice"):
                self.step("nachricht", self.understand, ev)
                continue
            if ev["type"] == "revise":
                self.step("überarbeiten", self.revise, ev)
                continue
            if ev["type"] == "photo_post":
                self.step("fotopost", self.photo_post, ev)
                continue
            if ev["type"] == "command" and ev["cmd"] == "jetzt":
                self.post_now()
                continue
            if ev["type"] == "command" and ev["cmd"] == "verworfen":
                self.show_dropped()
                continue
            if ev["type"] == "command" and ev["cmd"] == "tipps":
                t = self.st.get("tipps", [])[-15:]
                self.tg.say("Hinweise aus Instagram-Nachrichten (nur gesammelt, fließen nicht in die Themen ein):\n\n" +
                            "\n".join(f"• {x['tag']} @{x['von']}: {x['text'][:200]}" for x in t) if t
                            else "Noch keine Hinweise aus Instagram-Nachrichten.")
                continue
            if ev["type"] == "command" and ev["cmd"] == "vorbild":
                self.tg.say(("👀 Stand der Vorbild-Analyse:\n\n" + self.st["vorbild_fazit"]) if self.st.get("vorbild_fazit")
                            else "Die Vorbild-Analyse läuft beim nächsten Takt. Danach kannst du sie hier abrufen.")
                continue
            if ev["type"] == "command" and ev["cmd"] == "ideen":
                offen = [i for i in self.st["ideen"] if i["status"] == "offen"]
                self.tg.say("Deine offenen Ideen:\n" + "\n".join(f"• {i['text'][:120]}" for i in offen[-15:]) if offen
                            else "Gerade keine offenen Ideen. Schick mir einfach einen Text oder eine Sprachnachricht.")
                continue
            if ev["type"] == "command":
                if ev["cmd"] == "stopp":
                    self.st["paused"] = True
                    self.tg.say("Pause. Ich poste nichts mehr, bis du „weiter“ schreibst.")
                elif ev["cmd"] == "weiter":
                    self.st["paused"] = False
                    self.tg.say("Läuft wieder. Ich poste wie geplant weiter.")
                elif ev["cmd"] == "wache":
                    self.wache_config(ev.get("text", ""))
                elif ev["cmd"] == "regel" and re.search(r"@([A-Za-z0-9._]+)\s+ignorier", ev["text"]):
                    h = re.search(r"@([A-Za-z0-9._]+)", ev["text"]).group(1).lower()
                    self.st["entdeckt"].pop(h, None)
                    self.st["abgelehnt"][h] = self.today()
                    self.tg.say(f"Alles klar, @{h} lasse ich ab jetzt links liegen.")
                elif ev["cmd"] == "regel":
                    self.add_rule(ev["text"])
                else:
                    self.tg.say(self.status_text())
                continue
            if ev["code"] in ("wj", "wn"):
                regel = self.st.get("regelvorschlaege", {}).pop(ev["item"], None)
                if regel and ev["code"] == "wj":
                    self.add_rule(regel)
                elif regel:
                    self.tg.say("Okay, verworfen.")
                continue
            if ev["code"] in ("ri", "ra", "rr", "rx"):
                rf = self.st.get("rueckfragen", {}).pop(ev["item"], None)
                if not rf:
                    continue
                if ev["code"] == "ri":
                    self.add_idea({"type": "idea", "text": rf["text"]})
                elif ev["code"] == "ra":
                    pq = next((x for x in self.st["queue"] if x["id"] == rf.get("pend") and x["status"] == "waiting"), None)
                    if pq:
                        self.tg.say("Verstanden, ich baue den wartenden Post um. Die neue Fassung kommt gleich.")
                        self.revise({"text": rf["text"], "msg": str(pq["tg"])})
                    else:
                        self.tg.say("Der Post wartet nicht mehr – die Änderung kann ich nicht mehr einbauen.")
                elif ev["code"] == "rr":
                    try:
                        regel = (self.brain.understand(rf["text"], {"hinweis": "Formuliere daraus EINE klare Regel"})
                                 or {}).get("regel") or rf["text"]
                    except Exception:      # noqa: BLE001
                        regel = rf["text"]
                    self.add_rule(regel)
                else:
                    self.tg.say("Alles klar, ich mache nichts damit.")
                continue
            if ev["code"] in ("fa", "fn"):
                if ev["code"] == "fa":
                    self.st["bildfreigaben"][ev["item"]] = self.today()
                    self.tg.say(f"Gemerkt: Wir dürfen Fotos von @{ev['item']} nutzen, immer mit Namensnennung.")
                continue
            item = next((q for q in self.st["queue"] if q["id"] == ev["item"]), None)
            if not item or item["status"] != "waiting":
                continue
            if ev["code"] == "ok":
                item.update(status="ready", label=False, approved=True)
                self.tg.mark(item.get("tg"), "Freigegeben ✓")
            else:
                item["status"] = "dropped"
                self.tg.mark(item.get("tg"), "Verworfen")
                self.log(f"verworfen von dir: {item['id']}")

    def status_text(self):
        q = [x for x in self.st["queue"] if x["status"] in ("new", "ready", "waiting")]
        return (f"{'Pausiert. ' if self.st['paused'] else 'Läuft. '}Heute gepostet: {len(self.feed_today())}. "
                f"In Arbeit: {len(q)}.\nZuletzt: {self.st['log'][-1] if self.st['log'] else '–'}")

    # ── 1. Sammeln & sichten ────────────────────────────────
    def collect(self):
        last = self.st["done"].get("collect_ts", 0)
        if self.ts() - last < self.k["collect_every_min"] * 60:
            return
        self.st["done"]["collect_ts"] = self.ts()
        srcs = self.cfg["sources"] + self.cfg.get("event_sources", [])
        # Instagram nur alle 30 Minuten abfragen (Meta-Limit ~200 Abfragen/Stunde), Websites alle 10 Minuten
        ig_due = self.ts() - self.st["done"].get("ig_collect", 0) >= self.cfg["news"].get("ig_every_min", 30) * 60
        if self.st["done"].get("ig_limit_until", 0) > self.ts():
            ig_due = False
        if ig_due:
            self.st["done"]["ig_collect"] = self.ts()
        else:
            srcs = [x for x in srcs if x["type"] != "instagram"]
        if self.graph is not None and getattr(self.graph, "ig_login", False):
            srcs = [x for x in srcs if x["type"] != "instagram"]   # Account-Beobachtung erst mit Facebook-Weg
        if self.graph is not None and not getattr(self.graph, "ig_login", False):
            top = sorted(self.st["entdeckt"].items(), key=lambda x: -x[1].get("followers", 0))[:20]
            srcs = srcs + [{"name": a.get("name") or h, "type": "instagram", "handle": h, "limit": 6} for h, a in top]
        pz = self.st.setdefault("quellen_pause", {})          # Name → bis wann pausiert
        paused = {n for n, until in pz.items() if until > self.ts()}
        items, errs = sources.collect(srcs, self.cfg["news"], self.graph, self.http, now=self.now(), paused=paused)
        # Instagram-Accounts, die es nicht (mehr) als Business-/Creator-Account gibt: 7 Tage Pause, einmal melden
        fails = self.st.setdefault("quellen_fails", {})
        names_now = {e.split(":")[0].strip() for e in errs}
        gefragt = {x["name"] for x in srcs}
        for n in list(fails):
            # nur zurücksetzen, wenn die Quelle diesmal wirklich abgefragt wurde und klappte – Instagram läuft nur alle
            # 30 Min, die Website-Läufe dazwischen haben den Zähler bisher immer genullt (tote Accounts nie pausiert)
            if n in gefragt and n not in names_now:
                fails.pop(n)
        for e in errs:
            n = e.split(":")[0].strip()
            fails[n] = fails.get(n, 0) + 1
            if "Invalid user id" in e and fails[n] >= 3:
                pz[n] = self.ts() + 7 * 86400
                fails.pop(n)
                self.log(f"quelle pausiert (7 Tage): {n} – Instagram findet den Account nicht als Business-/Creator-Account")
        if any("request limit reached" in e for e in errs):
            self.st["done"]["ig_limit_until"] = self.ts() + 3600
            self.log("instagram: Meta-Abfragelimit erreicht – 1 Stunde Pause für Instagram-Quellen")
        before = {e.split(":")[0].strip() for e in (self.st["done"].get("source_errors") or [])}
        for e in errs:
            if e.split(":")[0].strip() not in before:
                self.log(f"quelle nicht erreichbar: {e[:160]}")
        self.st["done"]["source_errors"] = errs[-20:]
        if errs:
            k = f"{self.today()}:quellfehler"
            names = set(self.st["done"].get(k) or [])
            names |= {e.split(":")[0].strip() for e in errs}
            self.st["done"][k] = sorted(names)
        self.step("markierungen", self.scout_tags)
        new = [i for i in items if i["id"] not in self.st["seen"]]
        for i in new:
            self.st["seen"][i["id"]] = self.ts()
            self.st["items"][i["id"]] = {k: i.get(k) for k in ("id", "source", "title", "summary", "link",
                                                              "published", "likes", "comments", "kind", "image", "image_ok", "handle", "credits", "ask_source")}
            self.st["items"][i["id"]]["summary"] = (i.get("summary") or "")[:900]
            if any(i["source"] == e["name"] for e in self.cfg.get("event_sources", [])):
                self.st["items"][i["id"]]["event"] = True
        if not new:
            return
        recent_hooks = [" ".join(p.get("hook", [])) for p in self.st["posted"][-20:]]
        for chunk in range(0, len(new), 40):
            res = self.brain.triage(new[chunk:chunk + 40], self.st["stories"], self.st["radar"], recent_hooks)
            for r in res or []:
                if r.get("id") not in self.st["items"]:
                    continue
                slug = re.sub(r"[^a-z0-9-]", "", str(r.get("story", "x")).lower())[:40] or "x"
                old = self.st["stories"].get(slug)
                if old and old.get("queued") and r.get("folgemeldung"):
                    # Neue Entwicklung zu einer Geschichte, die wir schon gebracht haben (Festnahme, Ergebnis …)
                    base, n = slug, 2
                    while f"{base}-folge{n}" in self.st["stories"] and self.st["stories"][f"{base}-folge{n}"].get("queued"):
                        n += 1
                    slug = f"{base}-folge{n}"
                    self.st["stories"].setdefault(slug, {"title": r.get("title", ""), "score": 0, "items": [],
                                                         "first": self.ts(), "posted": False, "followup": None,
                                                         "breaking": False, "risk": "gruen", "rubric": "news",
                                                         "folge_von": base, "zeitkritisch": True, "herkunft": "akut"})
                s = self.st["stories"].setdefault(slug, {"title": r.get("title", ""), "score": 0, "items": [],
                                                         "first": self.ts(), "posted": False, "followup": None,
                                                         "breaking": False, "risk": "gruen", "rubric": "news"})
                s["items"] = list(dict.fromkeys(s["items"] + [r["id"]]))[-8:]
                s["score"] = max(s["score"], float(r.get("score", 0)))
                s["breaking"] = s.get("breaking", False) or bool(r.get("breaking"))
                s["zeitkritisch"] = s.get("zeitkritisch", False) or bool(r.get("zeitkritisch"))
                if r.get("herkunft") in ("akut", "redaktionell", "zeitlos"):
                    s["herkunft"] = r["herkunft"]
                s["rubric"] = r.get("rubric", s["rubric"])
                if r.get("risk") == "rot" or s["risk"] == "rot":
                    s["risk"] = "rot"
                s["last"] = self.ts()
        self.log(f"{len(new)} neue Meldungen gesichtet")

    # ── 2. Planen ───────────────────────────────────────────
    def enqueue(self, mode, kind="feed", story=None, idea=None, due=None, priority=False, base=None, note=""):
        qid = f"{int(self.ts())}-{mode}-{random.randint(100, 999)}"
        self.st["queue"].append({"id": qid, "mode": mode, "kind": kind, "story": story, "idea": idea,
                                 "due": due or self.ts(), "priority": priority, "status": "new",
                                 "created": self.ts(), "base": base, "note": note})
        if story:
            self.st["stories"][story]["queued"] = True
        return qid

    def plan(self):
        now = self.ts()
        stories = self.st["stories"]
        # Eilmeldung
        for slug, s in stories.items():
            fresh = now - s.get("first", now) < 6 * 3600
            if s.get("breaking") and s.get("score", 0) >= self.k["breaking_score"] and fresh and not s.get("queued"):
                self.enqueue("meldung", story=slug, priority=True)
                if s["score"] >= 7 and self.k.get("followup_after_h"):
                    s["followup"] = now + self.k["followup_after_h"] * 3600
        # Nachdreh fällig
        for slug, s in stories.items():
            if s.get("posted") and s.get("followup") and now >= s["followup"] and not s.get("followed"):
                s["followed"] = True
                self.enqueue("nachdreh", story=slug)
        self.load_sofort()
        # Nachrichten, sobald sie da sind – nicht erst im nächsten Sendeplatz
        self.plan_news_now()
        # feste Slots
        for hhmm, name in self.k["slots"].items():
            start = self.at(hhmm)
            if not (start <= self.now() < start + timedelta(minutes=90)) or not self.once(f"slot:{name}"):
                continue
            self.plan_slot_tagged(name)
        # Story und Reel des Tages
        # Kein Pflicht-Reel mehr: ein Reel nur, wenn es aus einem starken Karussell mit echtem Inhalt entsteht –
        # und nur, wenn Reels eingeschaltet sind (aus, bis Musik/Voice-over und neues Konzept stehen).
        if self.cfg.get("reels_aktiv", False) and self.at(self.k["reel_slot"]) <= self.now() and self.once("reel"):
            # Basis: das Karussell des Tages mit dem größten Nutzen für alle (Info/Service vor Boulevard,
            # Geschichte nur mit echten Bildern)
            rang = {"news": 0, "events": 1, "fact": 2, "spotlight": 4, "kurios": 5}
            heute = [p for p in self.st["posted"] if p["day"] == self.today() and p["kind"] == "feed" and p.get("reel_ok")
                     and (p.get("rubric") != "history" or p.get("reel_bilder"))]
            heute.sort(key=lambda p: (rang.get(p.get("rubric") or "", 3), -p["ts"]))
            if heute:
                self.enqueue("reel", kind="reel", base=heute[0]["qid"])

    def plan_news_now(self):
        """Aktuelles sofort raushauen, nicht auf den Sendeplatz warten:
        - zeitkritisch (Sperrung, Warnung, Ausfall, Termin heute): ab Prüfung 5, solange es frisch ist und noch gilt
        - sonstige starke Meldung: ab Prüfung 7, höchstens 3 solcher Extra-Posts am Tag."""
        now = self.ts()
        key = f"{self.today()}:news_now"
        if len(self.feed_today()) >= self.k["max_feed_per_day"] + 2:
            return
        if any(q["kind"] == "feed" and q["status"] == "new" for q in self.st["queue"]):
            return
        fresh = [(s, k) for k, s in self.st["stories"].items()
                 if not s.get("queued") and s.get("rubric") != "resonanz" and self.gilt_noch(k)]
        eilig = sorted([(s["score"], k) for s, k in fresh if s.get("zeitkritisch") and s["score"] >= 5
                        and now - s.get("first", now) < 3 * 3600], reverse=True)
        pick = self.gate_stories(eilig[:6], minimum=5)
        if not pick and self.st["done"].get(key, 0) < 3:
            stark = sorted([(s["score"], k) for s, k in fresh if s["score"] >= 7
                            and now - s.get("first", now) < 12 * 3600], reverse=True)
            pick = self.gate_stories(stark[:6], minimum=7)
            if pick:
                self.st["done"][key] = self.st["done"].get(key, 0) + 1
        if pick:
            k = pick[0][1]
            qid = self.enqueue("meldung", story=k)
            self.st["queue"][-1].update(sofort=bool(self.st["stories"][k].get("zeitkritisch")), eilig=True,
                                        kat=self.KAT.get(self.st["stories"][k].get("rubric", "news"), "info"))
            self.log(f"nachricht sofort: „{self.st['stories'][k].get('title', '')[:70]}“ ({qid})")

    def plan_slot_tagged(self, name, ersatz=0):
        n = len(self.st["queue"])
        self.plan_best(name)
        for q in self.st["queue"][n:]:
            q.update(slot=name, ersatz=ersatz)
        if len(self.st["queue"]) == n and not any(q.get("abgerufen") and q.get("slot") == name and q["status"] != "vorrat"
                                                   and self.ts() - q.get("due", 0) < 60 for q in self.st["queue"]):
            self.log(f"sendeplatz {name}: kein passendes Thema gefunden")
        return len(self.st["queue"]) > n or any(q.get("abgerufen") and q.get("slot") == name and self.ts() - q.get("due", 0) < 60
                                                for q in self.st["queue"])

    def replace_failed_slots(self):
        """Ist ein Post eines Sendeplatzes gescheitert, sofort Ersatz planen (bis zu 2×, innerhalb von 3 Stunden)."""
        for q in self.st["queue"]:
            if q["status"] != "dropped" or not q.get("slot") or q.get("ersetzt"):
                continue
            q["ersetzt"] = True
            if q.get("ersatz", 0) >= 2 or self.ts() - q.get("created", 0) > 3 * 3600:
                continue
            n = len(self.st["queue"])
            if self.plan_slot_tagged(q["slot"], q.get("ersatz", 0) + 1):
                for x in self.st["queue"][n:]:
                    x["sofort"] = q.get("sofort", False)
                self.log(f"sendeplatz {q['slot']}: Ersatz für {q['id']} geplant")
            elif q.get("sofort"):
                self.tg.say("Ich habe mehrere Themen geprüft, keins war gut genug. Schick mir eine Idee, dann baue ich daraus sofort einen Post.")

    # Kategorien für den Tagesmix
    KAT = {"news": "info", "events": "info", "kurios": "boulevard", "resonanz": "boulevard", "warum": "community",
           "fact": "wissen", "orte": "wissen", "history": "geschichte", "menschen": "geschichte", "jahrestag": "geschichte",
           "kreativ": "community", "frag": "community", "poll": "community", "damals": "geschichte", "idee": "idee",
           "spotlight": "kultur", "platt": "wissen", "rekord": "wissen", "initiative": "community",
           "anlaufstelle": "service", "lokal": "community", "popkultur": "kultur", "debatte": "community"}

    def plan_slot(self, name):
        return self.plan_best(name)

    def plan_free(self):
        return self.plan_best("jetzt")

    def candidates(self, name):
        """Alles, was gerade postbar ist, mit Wert. Nichts wird abgelehnt – das Beste gewinnt.
        Nur echter Schrott (Prüfung < 5) fliegt raus."""
        now = self.ts()
        out = []          # (wert, kategorie, art, payload)
        idee = self.next_idea() if name != "morgen" else None
        if idee:
            out.append((9.0, "idee", "idee", idee))
        st_c = sorted([(s["score"], k) for k, s in self.st["stories"].items()
                       if not s.get("queued") and now - s.get("last", now) < 26 * 3600 and s["score"] >= 4],
                      reverse=True)[:10]
        st_c = [(sc, k) for sc, k in st_c if self.gilt_noch(k)]
        for g, k in self.gate_stories(st_c, minimum=5):
            s = self.st["stories"][k]
            age_h = (now - s.get("first", now)) / 3600
            v = g + (0.5 if age_h < 6 else 0)
            if s.get("zeitkritisch"):
                v += 1.5 if age_h < 3 else max(-3.0, 1.5 - (age_h - 3))   # Aktuelles verliert jede Stunde an Wert
            out.append((v, self.KAT.get(s.get("rubric", "news"), "info"), "story", k))
        mmdd = self.now().strftime("%m-%d")
        for p in self.st.get("pool", []):
            if p["rubrik"] == "jahrestag" and p.get("datum") != mmdd:
                continue
            v = p.get("score", 7) - 0.5 + (1.5 if p["rubrik"] == "jahrestag" else 0)
            out.append((v, self.KAT.get(p["rubrik"], "wissen"), "pool", p))
        for q in self.st["queue"]:
            if q["status"] == "vorrat":
                out.append((q.get("wert", 7) + 0.5, q.get("kat", "wissen"), "vorrat", q))
        tag = self.aktionstag()
        if tag and not self.st["done"].get(f"{self.today()}:aktionstag"):
            out.append((9.5, "info", "aktionstag", tag))
        plan = self.k["rotation"].get(name, {}) if name in self.k["rotation"] else {}
        weekday = ["mo", "di", "mi", "do", "fr", "sa", "so"][self.now().weekday()]
        rubric = plan.get(weekday) if isinstance(plan, dict) else plan
        if rubric == "events":
            ev = [i for i in self.st["items"].values() if i.get("event")]
            if len(ev) >= 3:
                out.append((7.5, "info", "events", ev[-40:]))
        if rubric == "damals":
            out.append((7.0, "geschichte", "damals", None))
        if rubric == "spotlight":
            out.append((6.5, "kultur", "spotlight", None))
        return out, rubric

    def is_primary(self, item) -> bool:
        """Offizielle Mitteilung (Stadt, Polizei, Feuerwehr, OB, WSW, DWD, Autobahn, Institutionen) statt Medium/Account."""
        if item.get("kind") in ("warning", "autobahn"):
            return True
        name = f"{item.get('source', '')} {item.get('handle', '')}".lower()
        return any(p.lower() in name for p in self.cfg.get("primaerquellen", []))

    def aktionstag(self):
        """Ist heute ein wichtiger Gedenk-/Aktionstag (data/aktionstage.yaml)? Dann Stoff dafür zusammenstellen."""
        import yaml
        if self.st["done"].get(f"{self.today()}:aktionstag") or not getattr(self.tg, "live", False):
            return None
        path = Path(self.cfg["_root"], "data", "aktionstage.yaml")
        if not path.exists():
            return None
        tag = (yaml.safe_load(path.read_text()) or {}).get(self.now().strftime("%m-%d"))
        if not tag:
            return None
        rx = re.compile(tag.get("stichwort") or tag["name"], re.I)
        news = [f"{i.get('source', '')}: {i.get('title', '')} – {(i.get('volltext') or i.get('summary') or '')[:800]}"
                for i in self.st["items"].values() if rx.search(f"{i.get('title', '')} {i.get('summary', '')}")][-6:]
        w = ideenpool.wiki(tag["wiki"]) if tag.get("wiki") else None
        return {"_gepr": True, "thema": f"Heute: {tag['name']}", "rubrik": "aktionstag",
                "dreh": "Was heißt der Tag für Wuppertal? Konkret und nützlich: Wuppertal-Bezug, Aktionen hier, "
                        "Anlaufstellen – aber NUR, was im Material steht. Ernster, klarer Ton, keine Witze, "
                        "keine Frage an die Leser, wenn das Thema schwer ist.",
                "fakten": ((w or {}).get("text", "")[:4000] + "\n\nAKTUELLE MELDUNGEN:\n" + "\n".join(news)).strip(),
                "quelle": "Wikipedia" + (" und lokale Meldungen" if news else ""),
                "hinweis": "Nur Fakten aus 'fakten' verwenden. Keine Telefonnummern erfinden."}

    def gilt_noch(self, slug, puffer_min=45) -> bool:
        """Warnungen/Sperrungen mit Ablaufzeit: nur solange sie noch mindestens `puffer_min` gelten.
        Zeitkritisches ohne Ablaufzeit verliert nach 4 Stunden schnell an Wert (siehe candidates)."""
        s = self.st["stories"].get(slug or "") or {}
        ends = []
        for i in s.get("items") or []:
            g = (self.st["items"].get(i) or {}).get("gilt_bis")
            if g:
                try:
                    ends.append(datetime.fromisoformat(g).timestamp())
                except ValueError:
                    pass
        return not ends or max(ends) > self.ts() + puffer_min * 60

    def plan_best(self, name):
        """Ein Sendeplatz bekommt das beste, was da ist – mit Blick auf den Mix der letzten Posts."""
        if name != "jetzt" and any(q.get("priority") and q["kind"] == "feed" and q["status"] in ("new", "waiting", "ready")
                                   and self.ts() - q.get("created", 0) < 2 * 3600 for q in self.st["queue"]):
            return False                    # eine Eilmeldung füllt den Slot
        cands, rubric = self.candidates(name)
        last_titles = [" ".join(p.get("hook") or []) for p in self.st["posted"] if p.get("kind") == "feed"][-1:]
        last_blau = bool(last_titles and BLAU.search(last_titles[0]))
        last = [self.KAT.get(p.get("kat") or p.get("rubric") or "", p.get("kat") or "info")
                for p in self.st["posted"] if p.get("kind") == "feed"][-3:]
        want = self.KAT.get(rubric or "", None)

        today0 = self.at("00:00").timestamp()
        ever_today = sum(1 for p in self.st["posted"] if p.get("kind") == "feed" and p.get("ts", 0) >= today0
                         and p.get("evergreen"))
        ever_today += sum(1 for q in self.st["queue"] if q.get("evergreen") and q["status"] in ("waiting", "ready")
                          and q.get("created", 0) >= today0)

        def zeitlos(c):
            if c[2] in ("pool", "vorrat", "damals", "spotlight"):
                return not (c[2] == "pool" and c[3].get("rubrik") == "jahrestag")
            return False

        news_today = sum(1 for p in self.st["posted"] if p.get("kind") == "feed" and p.get("ts", 0) >= today0
                         and not p.get("evergreen") and p.get("mode") in ("meldung", "news"))
        news_today += sum(1 for q in self.st["queue"] if q.get("mode") == "meldung" and q["status"] in ("waiting", "ready")
                          and q.get("created", 0) >= today0)

        def wert(c):
            v, kat = c[0], c[1]
            # 30.12.: Seit dem 20.12. war JEDER Post eine Meldung, fast nur Blaulicht und Verwaltung. Jetzt: höchstens
            # zwei Nachrichten am Tag (außer es eilt), der Rest kommt aus den Schubladen (Rekorde, Initiativen,
            # Anlaufstellen, lokal, Popkultur, Debatten, Geschichte …). Zeitloses ist kein Lückenfüller mehr.
            eilig0 = c[2] == "story" and self.st["stories"].get(c[3], {}).get("zeitkritisch")
            if zeitlos(c):
                v += 0.5
            else:
                v += 1.5 if news_today == 0 else 0.0
                if news_today >= 2 and not (eilig0 and c[0] >= 8):
                    v -= 5.0
            if last and kat == last[-1] and kat != "info":
                v -= 1.5                    # nicht zweimal hintereinander dasselbe
            elif kat not in last:
                v += 1.0                    # Abwechslung
            if want and kat == want:
                v += 0.5                    # Wochenplan als sanfter Hinweis, kein Zwang
            blau = BLAU.search(self.cand_title(c)) is not None
            eilig = c[2] == "story" and self.st["stories"].get(c[3], {}).get("zeitkritisch")
            if name == "morgen":            # der Tag fängt schön an: Wissen, Geschichte, Kultur, Community, Fotos
                if blau and not eilig:
                    v -= 2.5
                if kat in ("geschichte", "wissen", "community", "kultur", "foto"):
                    v += 1.0
            if blau and last_blau and not eilig:
                v -= 1.5                    # nicht Blaulicht auf Blaulicht
            if blau and c[0] < 8:
                v -= 1.5                    # kleines Blaulicht (Pfefferspray im Gym) ist kein Post wert
            v += self.gelernt_bonus(kat=kat, art=c[2])
            return v
        cands = [c for c in cands if c[0] >= 5]
        if not cands:
            idea = self.pick_idea(prefer="history")
            if idea:
                self.enqueue("rubrik", idea=idea)
                return True
            return False
        v, kat, art, x = best = max(cands, key=wert)
        is_ever = zeitlos(best)
        if art == "idee":
            x["status"] = "geplant"
            self.st["done"][f"{self.today()}:idee"] = True
            qid = self.enqueue("idee", idea={"idee_von_jd": x["text"]})
        elif art == "story":
            qid = self.enqueue("meldung", story=x)
            if self.st["stories"][x].get("zeitkritisch"):
                self.st["queue"][-1]["sofort"] = True
        elif art == "pool":
            self.st["pool"].remove(x)
            if self.wiederholt(x["titel"] + " – " + (x.get("aufhaenger") or x.get("dreh") or ""), ausser=(x["titel"],)):
                self.st.setdefault("pool_used", []).append(x["titel"])
                return False
            self.st.setdefault("pool_used", []).append(x["titel"])
            qid = self.enqueue_pool(x)
        elif art == "vorrat":
            return self.activate(x, name)
        elif art == "aktionstag":
            self.st["done"][f"{self.today()}:aktionstag"] = True
            qid = self.enqueue("rubrik", idea=x)
        elif art == "events":
            qid = self.enqueue("events", idea={"events": x})
        elif art == "damals":
            qid = self.enqueue("damals")
        else:
            pick = self.spotlight_pick()
            if not pick:
                return False
            qid = self.enqueue("spotlight", idea=pick)
        self.st["queue"][-1].update(kat=kat, wert=round(v, 1), evergreen=is_ever)
        return True

    def cand_title(self, c):
        art, x = c[2], c[3]
        if art == "story":
            return self.st["stories"].get(x, {}).get("title", "")
        if art == "pool":
            return x.get("titel", "")
        if art == "vorrat":
            return " ".join((x.get("pkg") or {}).get("hook") or [])
        if art == "idee":
            return x.get("text", "")
        return ""

    # ── Vorrat: fertige Posts auf Halde, damit nie ein Sendeplatz leer bleibt ──
    def fill_vorrat(self):
        h = self.now().hour
        if not (7 <= h < 21) or any(q["status"] == "new" for q in self.st["queue"]):
            return
        vor = [q for q in self.st["queue"] if q["status"] == "vorrat"]
        for q in vor:
            if self.ts() - q.get("created", 0) > 2 * 86400:
                q["status"] = "dropped"
        vor = [q for q in vor if q["status"] == "vorrat"]
        if len(vor) >= self.k.get("vorrat", 2):
            return
        have = {q.get("kat") for q in vor}
        pool = [p for p in self.st.get("pool", []) if p["rubrik"] != "jahrestag"]
        pool.sort(key=lambda p: (self.KAT.get(p["rubrik"], "wissen") in have, -p.get("score", 0)))
        if not pool:
            return
        p = pool[0]
        self.st["pool"].remove(p)
        if self.wiederholt(p["titel"] + " – " + (p.get("aufhaenger") or p.get("dreh") or ""), ausser=(p["titel"],)):
            self.st.setdefault("pool_used", []).append(p["titel"])
            return
        self.st.setdefault("pool_used", []).append(p["titel"])
        self.enqueue_pool(p)
        self.st["queue"][-1].update(vorrat=True, kat=self.KAT.get(p["rubrik"], "wissen"), wert=p.get("score", 7))
        self.log(f"vorrat: baue „{p['titel'][:60]}“ auf Halde")

    def _fp_text(self, q, pkg=None) -> tuple[str, str]:
        """(Titel, Text) eines Posts für die Dublettensperre: Geschichte/Idee + Hook, dazu Meldungstitel und Caption."""
        s = self.st["stories"].get(q.get("story") or "") or {}
        idee = q.get("idea") or {}
        pkg = pkg or q.get("pkg") or {}
        # Hook nur, wenn es sonst nichts gibt – Hooks sind Wortspiel, nicht Thema
        idee_t = next((str(idee[k]) for k in ("thema", "titel", "title", "text", "name", "idee") if idee.get(k)), "")
        titel = " ".join(x for x in (s.get("title"), idee_t) if x) or " ".join(pkg.get("hook") or [])
        its = [self.st["items"].get(i) or {} for i in (s.get("items") or [])][:4]
        # bewusst OHNE Caption: deren Floskeln würden zwei verschiedene Themen ähnlich aussehen lassen
        text = " ".join(f"{it.get('title', '')} {str(it.get('summary', ''))[:300]}" for it in its)
        if not its:
            text = str((q.get("idea") or {}).get("dreh") or "") + " " + str((q.get("idea") or {}).get("aufhaenger") or "")
        return titel, text

    def dublette(self, q, tage=10, nur_hart=False):
        """Hart: dieselbe Sache lief in den letzten Tagen oder liegt fertig bereit. Ohne KI, dann bei seltenem
        gemeinsamem Ankerwort eine einfache KI-Frage: dieselbe Sache – ja/nein."""
        from . import dubletten as D
        kand = self._fp_text(q)
        frueher = [(f"{p.get('day', '')}: {' '.join(p.get('hook') or [])}", p.get("fp_titel") or p.get("thema") or
                    " ".join(p.get("hook") or []), p.get("fp_text", ""))
                   for p in self.st["posted"] if p.get("kind") in ("feed", "reel", "story")
                   and self.ts() - p.get("ts", 0) < tage * 86400 and p.get("qid") != q.get("id")
                   and not (q.get("base") and p.get("qid") == q.get("base"))
                   and (self._q_by_id(p.get("qid")) or {}).get("base") != q.get("id")]
        frueher += [(f"bereit: {' '.join((x.get('pkg') or {}).get('hook') or [])}",) + self._fp_text(x)
                    for x in self.st["queue"] if x is not q and x.get("status") in ("waiting", "ready", "vorrat")
                    and x.get("kind") == q.get("kind") and x.get("pkg")]
        korpus = getattr(self, "_fp_korpus", None)
        if korpus is None:
            korpus = [D.tokens(f"{it.get('title', '')}") for it in list(self.st["items"].values())[-600:]]
            self._fp_korpus = korpus
        hart = D.finde(kand, frueher, korpus)
        if hart or nur_hart:
            return hart
        verd = D.verdacht(kand, frueher, korpus)
        if not verd:
            return None
        try:
            r = self.brain.dieselbe_sache(" — ".join(kand)[:900], [x for x in frueher if x[0] in verd][:6])
        except Exception as e:      # noqa: BLE001
            self.log(f"dubletten-frage: {str(e)[:60]}")
            return None
        if r.get("dieselbe") and not (r.get("wende") and self.drängt(q)):
            return (str(r.get("welche") or verd[0]), 0.0)
        return None

    def _q_by_id(self, qid):
        return next((x for x in self.st["queue"] if x.get("id") == qid), None) if qid else None

    def thema_von(self, q, pkg=None) -> str:
        """Worum geht es wirklich? Hooks allein („kurve wird chor.“) sagen das nicht – Geschichte/Idee + erster Satz."""
        s = (self.st["stories"].get(q.get("story") or "") or {}).get("title") or ""
        idee = q.get("idea") or {}
        t = s or idee.get("thema") or idee.get("titel") or ""
        pkg = pkg or q.get("pkg") or {}
        cap = str(pkg.get("caption") or "").strip().split("\n")[0][:160]
        hook = " ".join(pkg.get("hook") or [])
        return " — ".join(x for x in (hook, t, cap) if x)

    def wiederholt(self, thema, ausser=(), news=False, ergebnis=False):
        """Lief das Motiv/Ereignis schon (auch anders formuliert, aus anderer Quelle) oder hast du es gelöscht?"""
        schon, geloescht = ideenpool.bekannt(self.st)
        schon = [x for x in schon if not any(a and a in x for a in ausser)]
        try:
            r = self.brain.wiederholung(thema, schon[-120:] + [f"GELÖSCHT: {g}" for g in geloescht], news=news)
        except Exception as e:      # noqa: BLE001
            self.log(f"wiederholungs-check: {str(e)[:60]}")
            r = {}
        if r.get("gleich") and not r.get("update"):
            self.log(f"wiederholung: „{thema[:70]}“ ≈ „{str(r.get('wie', ''))[:70]}“ – fällt weg")
        elif r.get("update"):
            self.log(f"folgemeldung: „{thema[:60]}“ zu „{str(r.get('wie', ''))[:60]}“ – neu: {str(r.get('neu', ''))[:60]}")
        if ergebnis:
            return r
        return bool(r.get("gleich")) and not r.get("update")

    def activate(self, q, name):
        """Fertigen Vorrats-Post für einen Sendeplatz (oder „jetzt“) rausholen: Vorschau kommt sofort."""
        hook = " ".join(q["pkg"].get("hook") or [])
        if not q.get("chef") and self.wiederholt(self.thema_von(q), ausser=(hook,)):
            q["status"] = "dropped"       # lag fertig im Vorrat, inzwischen lief dasselbe Motiv
            return False
        q.update(evergreen=True, abgerufen=True, slot=name, sofort=(name == "jetzt"), chef=(name == "jetzt"),
                 due=self.ts(), created=self.ts())
        try:
            imgs = [self.fetch_bytes(u) for u in q.get("media") or []]
        except Exception as e:      # noqa: BLE001 – Bilder weg? dann neu bauen
            self.log(f"vorrat: bilder nicht mehr da ({str(e)[:60]}), baue neu")
            q.update(status="new", keep_pkg=q.get("pkg"))
            return True
        if not imgs:
            q.update(status="new", keep_pkg=q.get("pkg"))
            return True
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = imgs[0]
        self._slides = getattr(self, "_slides", {})
        self._slides[q["id"]] = imgs[1:]
        self.decide(q, q["pkg"], q.get("credit"))
        self.log(f"vorrat: „{' '.join(q['pkg'].get('hook') or [])}“ für {name} genommen")
        return True

    def topic_ok(self, q, mat) -> bool:
        """Schritt 1 für JEDEN Post: Ist das Thema überhaupt einen Post wert? Sonst wird gar nicht erst geschrieben."""
        if q.get("gate_ok") or q.get("base"):
            return True
        story = self.st["stories"].get(q.get("story") or "")
        idea = q.get("idea") or {}
        thr = 4 if q["mode"] == "idee" else 5
        if story and story.get("gate") is not None:
            score, dreh, why = story["gate"], story.get("dreh", ""), ""
        elif idea.get("_gepr"):
            score, dreh, why = 10, idea.get("dreh", ""), ""
        else:
            if story:
                desc = story.get("title", "")
            elif q["mode"] == "frag":
                desc = "Community-Frage, entsteht aus diesen aktuellen Themen: " + "; ".join(idea.get("aktuelle_themen", [])[:8])
            elif q["mode"] == "events":
                desc = "Veranstaltungstipps: " + "; ".join(e.get("title", "") for e in idea.get("events", [])[:10])
            else:
                desc = json.dumps(mat, ensure_ascii=False)[:700]
            try:
                urteile = self.brain.topic_gate([{"id": "q", "titel": desc[:700], "rubrik": q["mode"]}]).get("urteile")
            except Exception as e:      # noqa: BLE001
                self.log(f"themenprüfung: {str(e)[:80]}")
                return False
            if not urteile:
                q["gate_ok"] = True
                return True
            score, dreh, why = int(urteile[0].get("score") or 0), urteile[0].get("dreh", ""), urteile[0].get("warum", "")
            if story is not None:
                story.update(gate=score, dreh=dreh)
        if score < thr:
            q["status"] = "dropped"
            q["qa_note"] = f"Themenprüfung: {score}/10 – {why}"
            self.log(f"themenprüfung: {q['id']} ({q['mode']}) verworfen, {score}/10 {why[:80]}")
            if q["mode"] == "idee" and idea.get("idee_von_jd"):
                self.tg.say(f"Deine Idee „{idea['idee_von_jd'][:80]}“ habe ich mir angeschaut, finde aber keinen Dreh, der "
                            f"trägt ({why[:120]}). Hast du einen Einstieg im Kopf? Dann schick ihn mir.")
            return False
        q["gate_ok"] = True
        if dreh:
            q.setdefault("idea", {})
            if isinstance(q["idea"], dict):
                q["idea"].setdefault("dreh", dreh)
        return True

    def gate_stories(self, cands, minimum=7):
        """Themenprüfung vor dem Schreiben: nur Meldungen mit Urteil ≥ 7 bleiben. Urteil wird je Meldung gemerkt."""
        todo = [k for _, k in cands if "gate" not in self.st["stories"][k]]
        if todo:
            topics = []
            for k in todo:
                s = self.st["stories"][k]
                first = self.st["items"].get((s.get("items") or [None])[0]) or {}
                its = [self.st["items"].get(i) or {} for i in s.get("items") or []]
                topics.append({"id": k, "titel": s.get("title", ""), "worum": (first.get("summary") or "")[:400],
                               "rubrik": s.get("rubric", ""), "zeitkritisch": bool(s.get("zeitkritisch")),
                               "bilder_vorhanden": any(x.get("image") and x.get("image_ok") for x in its)})
            try:
                res = self.brain.topic_gate(topics)
                for v in res.get("urteile") or []:
                    if v.get("id") in self.st["stories"]:
                        self.st["stories"][v["id"]].update(gate=int(v.get("score") or 0), dreh=v.get("dreh", ""))
            except Exception as e:      # noqa: BLE001 – Prüfung nicht möglich: lieber nichts als Langweiliges
                self.log(f"themenprüfung: {str(e)[:80]}")
                return []
        out = [(self.st["stories"][k]["gate"], k) for _, k in cands if self.st["stories"][k].get("gate", 0) >= minimum]
        for _, k in cands:
            g = self.st["stories"][k].get("gate")
            if g is not None and g < minimum and not self.st["stories"][k].get("gate_log"):
                self.st["stories"][k]["gate_log"] = True
                self.log(f"themenprüfung: „{self.st['stories'][k].get('title', '')[:60]}“ zu schwach ({g}/10)")
        return sorted(out, reverse=True)

    def refill_pool(self):
        # Jeden Tag frische Ideen (nicht nur, wenn der Pool leer wird); Ideen, die drei Wochen liegen, fliegen raus
        pool = self.st.setdefault("pool", [])
        pool[:] = [p for p in pool if p.get("rubrik") == "jahrestag" or self.ts() - p.get("ts", self.ts()) < 21 * 86400]
        if not self.st["done"].get("pool_sieb1"):      # einmalig: sofort neu auffüllen und sieben
            self.st["done"]["pool_sieb1"] = self.ts()
            self.st["done"]["pool_try"] = 0
        elif self.ts() - self.st["done"].get("pool_ts", 0) < 86400 and all(p.get("gepr2") for p in pool):
            return
        if self.ts() - self.st["done"].get("pool_try", 0) < 6 * 3600:
            return
        self.st["done"]["pool_try"] = self.ts()
        anderswo = "\n".join(self.st.get("resonanz_top", [])[:12])
        fp = self.root / "data/folgen.txt"
        folgen = " ".join(h for line in fp.read_text(encoding="utf-8").splitlines() if not line.startswith("#")
                          for h in line.split())[:1200] if fp.exists() else ""
        n = ideenpool.refill(self.brain, self.st, self.ts(), self.st.get("vorbild", ""), self.now().strftime("%d.%m.%Y"),
                             anderswo=anderswo, extra={"fundgrube": self.fundgrube(), "folgen": folgen,
                                                       "lernstand": self.lernstand()})
        self.st["done"]["pool_ts"] = self.ts()
        self.log(f"ideenpool: {self.st.get('pool_vorschlaege', '?')} vorgeschlagen, {n} neu aufgenommen, "
                 f"{self.st.pop('pool_sieb', 0)} Wiederholungen aussortiert, {len(self.st.get('pool', []))} im Pool")
        d = self.st.pop("pool_diag", None) or {}
        if d:
            self.log(f"ideenpool aussortiert: {d.get('ohne_quelle')} ohne belegbare Quelle, {d.get('ohne_aufhaenger')} "
                     f"ohne Aufhänger, zu schwach: {'; '.join(d.get('zu_schwach', [])[:8])}")

    def spotlight_pick(self):
        used = set(self.st["used"])
        for h, a in sorted(self.st["entdeckt"].items(), key=lambda x: -x[1].get("followers", 0)):
            if f"spot:{h}" in used or not a.get("posts"):
                continue
            self.st["used"].append(f"spot:{h}")
            return {"account": "@" + h, "name": a.get("name"), "follower": a.get("followers"),
                    "letzte_posts": a.get("posts", [])[:6]}
        return None

    # ── Neue Accounts in der Stadt entdecken ────────────────
    MENTION = re.compile(r"@([A-Za-z0-9._]{3,30})")

    def discover_accounts(self):
        """Alle zwei Tage: Wer wird erwähnt, fotografiert, markiert? Lokale Accounts mit Leben drin kommen
        auf die Beobachtungsliste – so bleibt die Engine nah an dem, was in der Stadt passiert."""
        known = {x.get("handle") for x in self.cfg["sources"] if x.get("handle")} | set(self.cfg.get("radar", []))
        known |= set(self.st["entdeckt"]) | set(self.st["abgelehnt"]) | {self.cfg["account"]["handle"]}
        for it in list(self.st["items"].values())[-300:]:
            for h in self.MENTION.findall((it.get("summary") or "") + " " + (it.get("title") or "")) + list(it.get("credits") or []):
                h = h.strip(".").lower()
                if h and h not in known:
                    self.st["kandidaten"][h] = self.st["kandidaten"].get(h, 0) + 1
        checked = 0
        kw = [k.lower() for k in self.cfg["news"]["relevance_keywords"]]
        for h, _ in sorted(self.st["kandidaten"].items(), key=lambda x: -x[1]):
            if checked >= 12:
                break
            if h in known or self.st["done"].get(f"geprueft:{h}"):
                continue
            checked += 1
            self.st["done"][f"geprueft:{h}"] = True
            try:
                d = self.graph.business_discovery(h, limit=8)
            except Exception:           # privat oder kein Business-Konto: Meta zeigt nichts
                continue
            media = (d.get("media") or {}).get("data", [])
            caps = " ".join((m.get("caption") or "") for m in media).lower()
            fresh = any((m.get("timestamp") or "") >= (self.now() - timedelta(days=21)).strftime("%Y-%m-%d") for m in media)
            local = any(k in caps or k in (d.get("name") or "").lower() for k in kw)
            if (d.get("followers_count") or 0) >= 300 and fresh and local:
                self.st["entdeckt"][h] = {"name": d.get("name"), "followers": d.get("followers_count"), "seit": self.today(),
                                          "posts": [(m.get("caption") or "")[:300] for m in media[:6]]}
                self.tg.say(f"Neuer Wuppertal-Account entdeckt: @{h} ({d.get('followers_count')} Follower). {d.get('name') or ''}\n"
                            f"Ich schaue da ab jetzt nach Themen. Willst du das nicht, schreib: regel: @{h} ignorieren")
        for h in list(self.st["kandidaten"])[:-500]:
            self.st["kandidaten"].pop(h, None)

    def pick_idea(self, prefer="history"):
        """Konserve nur, wenn sie die Themenprüfung besteht (bis zu 3 Kandidaten probieren)."""
        for _ in range(3):
            idea = self._pick_idea(prefer)
            if not idea:
                return None
            title = idea.get("text") or idea.get("title") or idea.get("event") or json.dumps(idea, ensure_ascii=False)[:200]
            try:
                urteile = self.brain.topic_gate([{"id": "x", "titel": str(title)[:300], "rubrik": idea.get("type", "")}]).get("urteile")
            except Exception:      # noqa: BLE001
                return None
            if not urteile:          # Prüfung lieferte nichts (z. B. Testbetrieb) → nicht blockieren
                return idea
            v = urteile[0]
            if (v.get("score") or 0) >= 7:
                idea["dreh"] = v.get("dreh", "")
                idea["_gepr"] = True
                return idea
            self.log(f"themenprüfung: Konserve „{str(title)[:60]}“ zu schwach ({v.get('score')}/10)")
        return None

    def _pick_idea(self, prefer="history"):
        used = set(self.st["used"])
        ideas = yaml.safe_load((self.root / "data/ideas.yaml").read_text(encoding="utf-8")).get("ideas", [])
        hist = yaml.safe_load((self.root / "data/history.yaml").read_text(encoding="utf-8")).get("history", [])
        today = self.now().strftime("%m-%d")
        pool = []
        for h in hist:
            if h.get("status") not in ("geprueft", "tag_pruefen") or f"h:{h['date']}:{h['year']}" in used:
                continue
            exact = h["date"] == today and h["status"] == "geprueft"
            pool.append((3 if exact else (1 if prefer == "history" else 0), {**h, "type": "history",
                                                                              "id": f"h:{h['date']}:{h['year']}",
                                                                              "jahrestag": exact}))
        for i in ideas:
            if i.get("status") != "geprueft" or i["id"] in used:
                continue
            t = i.get("type", "fact")
            pool.append((2 if t == prefer else 0.5, {**i, "type": t}))
        if not pool:
            return None
        top = max(p for p, _ in pool)
        choice = random.choice([x for p, x in pool if p == top])
        self.st["used"].append(choice["id"])
        return choice

    # ── 3. Produzieren ──────────────────────────────────────
    def material(self, q):
        if q["mode"] == "damals":
            if "_damals" not in q:
                hit = commons.historical(set(self.st["used_photos"]), self.http)
                q["_damals"] = hit or {}
            hit = q["_damals"]
            if not hit:
                return {}
            self.st["used_photos"].append(hit["page"])
            return {"historisches_foto": {k: hit[k] for k in ("title", "description", "date", "page")},
                    "_bild": commons.fetch(hit, self.http), "_credit": commons.credit(hit)}
        if q.get("story"):
            s = self.st["stories"][q["story"]]
            its = [self.st["items"][i] for i in s["items"] if i in self.st["items"]]
            for it in its[:3]:              # ganze Meldung holen, nicht nur den Anrisstext aus dem Feed
                if it.get("kind") == "rss" and it.get("link") and "volltext" not in it:
                    sources.fetch_article.last_html = ""
                    it["volltext"] = sources.fetch_article(it["link"], self.http)
                    img, cr = sources.article_photo(getattr(sources.fetch_article, "last_html", "") or "",
                                                    it.get("source", ""))
                    quelle = next((x for x in self.cfg["sources"] + self.cfg.get("event_sources", [])
                                   if x.get("name") == it.get("source")), None)
                    if cr in ("AGENTUR", "SYMBOLBILD"):
                        it["image_ok"] = None    # Agentur- oder Symbolfoto: nicht übernehmen
                    elif cr and not sources.bild_erlaubt(quelle, cr):
                        it["image_ok"] = None    # Zeitungs-/Redaktionsfoto: nie (nur Pressefotos von Institutionen)
                    elif img and not it.get("image"):
                        it["image"], it["image_ok"] = img, cr
                    elif it.get("image") and cr:
                        it["image_ok"] = cr      # Fotograf aus der Bildunterschrift statt nur Medienname
            return {"geschichte": s["title"], "meldungen": its}
        idea = q.get("idea") or {}
        if q["mode"] in ("frag", "rubrik", "idee", "kurios") and idea and not idea.get("werkstatt") \
                and self.k.get("werkstatt", True):
            # Ideen-Werkstatt: erst den stärksten Ansatz finden und recherchieren, dann schreiben
            schon, geloescht = ideenpool.bekannt(self.st)
            try:
                w = self.brain.ideen_werkstatt(idea, {"schon": schon, "geloescht": geloescht,
                                                      "lernstand": self.lernstand()})
            except Exception as e:      # noqa: BLE001
                self.log(f"werkstatt: {str(e)[:80]}")
                w = {}
            if w.get("gewaehlt") and w.get("fakten"):
                idea["werkstatt"] = {k: w.get(k) for k in ("gewaehlt", "hook_idee", "fakten", "bild", "frage")}
                self.log(f"werkstatt: {q['id']} → {str(w['gewaehlt'])[:100]}")
            q["idea"] = idea
        return idea

    def lernstand(self) -> str:
        """Was lief bei uns die letzten 30 Tage gut, was schlecht, was hast du gelöscht – kurz, für Ideen und Werkstatt."""
        ps = [p for p in self.st["posted"] if p.get("kind") in ("feed", "reel") and self.ts() - p["ts"] < 30 * 86400]
        def n(p):
            return (self.st["stats"].get(p.get("ig") or "", {}) or {}).get("total_interactions") or 0
        def h(p):
            return " ".join(p.get("hook") or [])
        ok = [p for p in ps if not p.get("geloescht") and p.get("ig") in self.st["stats"]]
        ok.sort(key=n, reverse=True)
        zeilen = ["gut: " + "; ".join(f"{h(p)} ({n(p)})" for p in ok[:6])]
        if len(ok) > 8:
            zeilen.append("schwach: " + "; ".join(f"{h(p)} ({n(p)})" for p in ok[-5:]))
        weg = [h(p) for p in ps if p.get("geloescht")]
        if weg:
            zeilen.append("vom Chef gelöscht: " + "; ".join(weg[-8:]))
        gel = lernen.lernstand_text(self.st.get("lernbuch") or {}, 6)
        if gel:
            zeilen.append("Muster aus unseren Zahlen:\n" + gel)
        return "\n".join(zeilen)

    def fundgrube(self) -> str:
        """Meldungen der letzten Wochen, die nie ein Post wurden – oft steckt eine zeitlose Geschichte drin."""
        gepostet = {i for q in self.st["queue"] for i in (self.st["stories"].get(q.get("story") or "", {}) or {}).get("items", [])}
        alt = [it for it in self.st["items"].values()
               if it.get("title") and it.get("id") not in gepostet and it.get("kind") not in ("warning", "autobahn")]
        alt = alt[-400:]
        random.Random(self.today()).shuffle(alt)
        return "\n".join(f"- {it.get('source', '')}: {str(it['title'])[:110]}" for it in alt[:40])

    def produce(self):
        """Bauen, bis nichts Neues mehr ansteht. Scheitert ein Sendeplatz-Post, kommt der Ersatz noch im selben Takt."""
        t0 = time.time()
        for _ in range(4):
            todo = [x for x in self.st["queue"] if x["status"] == "new" and x.get("hold_until", 0) <= self.ts()]
            todo.sort(key=lambda x: not x.get("sofort"))
            if not todo or time.time() - t0 > 12 * 60:
                break
            for q in todo[:2]:
                self._redo = False
                self.step(f"produktion {q['id']}", self.produce_one, q)
                if q["status"] == "new" and not self._redo:
                    q["status"] = "dropped"
            self.replace_failed_slots()

    def produce_one(self, q):
        if q["mode"] == "reel" and q.get("base"):
            base = next((x for x in self.st["queue"] if x["id"] == q["base"]), None)
            if not base or not base.get("pkg", {}).get("reel"):
                q["status"] = "dropped"
                return
            q["pkg"], q["caption"] = base["pkg"], base["caption"]
            q["label"] = base.get("label", False)
            return self.render_reel(q)
        if q["mode"] == "foto":
            return self.produce_submission(q)
        if q["mode"] == "fertig":
            return self.produce_ready(q)
        if q.get("story") and not q.get("chef") and self.wetter_doppelt(q["story"], ausser=q["id"]):
            q["status"] = "dropped"
            self.log(f"wetter: {q['id']} entfällt – heute lief schon eine Warnung, die neue ist nicht schärfer")
            return
        # JEDER Post (auch Nachrichten) wird vor dem Bauen gegen alles geprüft, was lief oder bereitliegt. Bisher nur
        # Ideen/Vorrat – deshalb kamen am 15./16.12. Katze Carrie zweimal (Rundschau-Web, dann Rundschau-Instagram),
        # Böllerverbot zweimal (Drohnenshow-Antrag, dann Verbotszonen-Antrag) und das Stadionsingen (10.12./16.12.).
        if not q.get("chef") and not q.get("remake_of") and not q.get("wdh_ok") and not q.get("base"):
            # 1) harte Sperre ohne KI (30.12.: WSW-App 3×, Überfälle 2×, Verletzte Barmen 2× trotz KI-Prüfung)
            treffer = self.dublette(q)
            if treffer:
                q["status"] = "dropped"
                self.log(f"dublette: {q['id']} ≈ „{treffer[0][:70]}“ ({treffer[1]}) – fällt weg")
                return
            urteil = self.wiederholt(self.thema_von(q), news=bool(q.get("story")), ergebnis=True)
            if urteil.get("update") and not self.drängt(q):
                urteil["gleich"], urteil["update"] = True, False     # Folgemeldungen nur noch, wenn es wirklich eilt
            if urteil.get("gleich") and not urteil.get("update"):
                q["status"] = "dropped"
                return
            if urteil.get("update"):
                q["qa_note"] = ((q.get("qa_note") or "") + f"\nFOLGEMELDUNG zu „{urteil.get('wie', '')}“ (lief schon): "
                                f"Sag gleich im Hook und im ersten Satz, was NEU ist ({urteil.get('neu', '')}). "
                                "Nichts wiederholen, was der erste Post schon erzählt hat.").strip()
            q["wdh_ok"] = True
        mat = self.material(q)
        if q["mode"] == "damals" and not mat:
            q["status"] = "dropped"
            return
        # Abstand zu anderen Medien/Accounts: kommt ein Thema NUR von ihnen, hängt die Wartezeit von der Art ab –
        # akute Info sofort, deren eigene Recherche nach 12 h, zeitloser Boulevard nach 36 h. Immer eigene Worte.
        vb_items = []
        if isinstance(mat, dict) and mat.get("meldungen"):
            ms = mat["meldungen"]
            vb_items = [m for m in ms if not self.is_primary(m)]
            if vb_items and len(vb_items) == len(ms) and not q.get("priority"):
                herkunft = (self.st["stories"].get(q.get("story") or "", {}) or {}).get("herkunft") or "redaktionell"
                wait = (self.cfg.get("abstand_stunden") or {}).get(herkunft, 12)
                youngest = min(vorbild.age_hours(m, self.ts()) for m in vb_items)
                if youngest < wait:
                    q["hold_until"] = self.ts() + (wait - youngest) * 3600
                    self._redo = True
                    self.log(f"abstand ({herkunft}): {q['id']} wartet noch {wait - youngest:.0f} h")
                    return
        text_mat = {k: v for k, v in mat.items() if not k.startswith("_")} if isinstance(mat, dict) else mat
        if not self.topic_ok(q, text_mat):
            return
        recent = [" ".join(p.get("hook", [])) for p in self.st["posted"][-15:] if not p.get("geloescht")]
        recent += ["VOM CHEF GELÖSCHT: " + " ".join(p.get("hook", [])) for p in self.st["posted"][-60:] if p.get("geloescht")]
        vb_note = ("EIGENSTÄNDIG: Das Material stammt (teils) von anderen Medien/Accounts. Erzähl es komplett eigenständig – "
                   "anderer Einstieg, anderer Aufbau, eigene Formulierungen, kein Satz darf ähnlich klingen. Bring "
                   "mindestens eine zusätzliche Einordnung oder einen Hintergrund, der sicher stimmt (Ort, Geschichte, "
                   "Zusammenhang, was es für Anwohner heißt) – nichts erfinden. Unsere Haltung darf kantiger sein.") \
            if vb_items else ""
        dreh = (self.st["stories"].get(q.get("story") or "", {}) or {}).get("dreh") or (q.get("idea") or {}).get("dreh")
        dreh_note = f"DREH aus der Themenkonferenz (nutzen!): {dreh}" if dreh else ""
        note = "\n".join(x for x in (self.learned_note(), vb_note, dreh_note, q.get("qa_note")) if x)
        if q.get("keep_pkg"):          # Text war schon geprüft, nur das Layout hatte einen Fehler → nur neu gestalten
            pkg, rev = q.pop("keep_pkg"), {"ok": True, "note": ""}
        else:
            schluesse = [p.get("schluss") for p in self.st["posted"][-8:] if p.get("kind") == "feed" and p.get("schluss")]
            pkg = self.brain.write(q["mode"], text_mat, note=note, recent_hooks=recent, schluesse=schluesse)
            rev = self.brain.review(pkg, text_mat, jetzt=self.now().strftime("%A %d.%m.%Y, %H:%M Uhr"))
            if rev.get("veraltet"):
                q["status"] = "dropped"
                q["qa_note"] = "Nicht mehr aktuell: " + (rev.get("note") or "")
                self.log(f"veraltet: {q['id']} – {rev.get('note', '')[:100]}")
                return
        q["draft"] = {k: pkg.get(k) for k in ("hook", "caption", "slides", "reel")}
        q["draft_note"] = rev.get("note", "")
        pkg.update(rev.get("fixes") or {})
        pkg["risk"] = max(pkg.get("risk", "gruen"), rev.get("risk", "gruen"), key=["gruen", "gelb", "rot"].index)
        pkg["public_interest"] = bool(rev.get("public_interest", pkg.get("public_interest")))
        idee = q.get("idea") or {}
        if rev.get("langweilig") and not q.get("eilig") and idee.get("werkstatt") and not q.get("chef"):
            # Flach trotz Werkstatt: nicht am Text herumpolieren, sondern einen ANDEREN Ansatz suchen (einmal)
            if q.get("ws_try"):
                q["status"] = "dropped"
                self.log(f"endkontrolle: {q['id']} bleibt flach – verworfen")
                return
            q["ws_try"] = 1
            idee.setdefault("verworfene_ansaetze", []).append(idee["werkstatt"].get("gewaehlt"))
            idee.pop("werkstatt", None)
            q.update(status="new", qa_note="Der letzte Ansatz war zu flach: " + (rev.get("warum_langweilig") or
                                                                                rev.get("note", "")))
            self._redo = True
            self.log(f"endkontrolle: {q['id']} zu flach – zurück in die Werkstatt, anderer Ansatz")
            return
        if rev.get("langweilig") and rev.get("ok", True) and not q.get("rv_try") and not q.get("eilig"):
            rev["ok"] = False          # einmal nachschärfen, danach zählt das Urteil nicht mehr als Sperre
            rev["note"] = "Text noch zu flach: " + (rev.get("warum_langweilig") or rev.get("note", ""))
        if not rev.get("ok", True):
            # Nicht wegwerfen: erst reparieren (2 Anläufe), danach dir zeigen statt still verwerfen.
            note = rev.get("note", "")
            legal = rev.get("risk") == "rot"
            q["rv_try"] = q.get("rv_try", 0) + 1
            d = {k: pkg.get(k) for k in ("hook", "caption", "slides", "reel")}
            if self.st.get("verbose"):
                self.tg.say((f"📝 Endkontrolle, Version {q['rv_try']}: zurückgewiesen\nWarum: {note}\n\n"
                             + self.draft_text(d) + "\n\n" +
                             (f"Ich baue jetzt Version {q['rv_try'] + 1}." if not legal and q["rv_try"] <= 2
                              else "Ich zeige dir den Post gleich zur Entscheidung."))[:3900])
            wdh = re.search(r"wiederhol|dieselbe frage|fast dieselbe|fast das gleiche|schon gepostet|hatten wir|"
                            r"ähnlich wie der letzte|abstand halten|zu nah an (dem|unserem) letzten", note, re.I)
            if wdh and not legal and not q.get("chef") and "FOLGEMELDUNG" not in (q.get("qa_note") or ""):
                # Ein Motiv, das schon lief, wird durch Umformulieren nicht neu (13.12.: „zwei tüten. ein berg.“
                # nach „welcher berg ist bei eis tabu?“ – die Endkontrolle sah es, die Engine hat trotzdem repariert)
                q["status"] = "dropped"
                q["qa_note"] = "Wiederholung: " + note
                self.log(f"endkontrolle: {q['id']} ist eine Wiederholung – verworfen statt repariert")
                return
            if not legal and q["rv_try"] <= 1:
                q.update(status="new", qa_note=(
                    f"ENDKONTROLLE hat die letzte Fassung beanstandet: {note} Repariere genau das. Erzähl nur, was das "
                    f"Material sicher hergibt – lieber kleiner und konkret als groß und vage. Was offen ist, weglassen "
                    f"statt erfinden. Das Thema ist gut, mach es postbar."))
                self._redo = True
                self.log(f"endkontrolle: {q['id']} wird einmal nachgeschärft: {note[:120]}")
                return
            pkg["risk"] = "rot"
            pkg["risk_reason"] = ("Rechtlich heikel: " if legal else "Die Endkontrolle ist sich noch "
                                  "unsicher: ") + note
            self.log(f"endkontrolle: {q['id']} geht dir zur Entscheidung")
        if vb_items:
            theirs = [f"{m.get('title', '')} {m.get('summary', '')}" for m in vb_items]
            ov = vorbild.overlap(vorbild.pkg_text(pkg), theirs)
            if ov > 0.25:
                self.log(f"talzeit-abstand: {q['id']} zu nah dran ({ov:.0%})")
                if not q.get("vb_redo"):
                    q.update(vb_redo=True, status="new",
                             qa_note=f"Die letzte Fassung war zu nah an Talzeits Formulierungen ({ov:.0%} gleiche Wortfolgen). "
                                     "Komplett neu und eigenständig formulieren.")
                    self._redo = True
                    return
                pkg["risk"] = "rot"
                pkg["risk_reason"] = f"Die Endkontrolle ist sich noch unsicher: Text ist {ov:.0%} wortgleich mit Talzeit."
        q["pkg"] = pkg
        if q["mode"] == "damals":
            q.pop("_damals", None)
            return self.produce_damals(q, pkg, mat)
        q.pop("_foto_fehlt", None)
        photo, credit = self.pick_photo(q, pkg)
        if photo is None and q.pop("_foto_fehlt", False) and not self.urgent(q) and q.get("foto_runden", 0) < 6:
            # kein passendes Foto: nicht mit Zufallsbild oder ohne Foto raus, sondern später weitersuchen
            q.update(status="new", due=self.ts() + 2 * 3600, foto_runden=q.get("foto_runden", 0) + 1)
            self.log(f"foto-suche {q['id']}: noch nichts Passendes, neue Runde in 2 Std. ({q['foto_runden']}/6)")
            return
        q["credit"] = credit
        seed = q["id"] + "v" * q.get("qa_try", 0)       # neuer Layout-Versuch = andere Anordnung
        wagnis = random.Random(seed).random() < self.cfg.get("wagnis_rate", 0.1)
        self.trim_slides(q, pkg)
        self.fix_rubric(q, pkg)
        if q["kind"] == "reel":
            zuege = [t for t in (pkg.get("reel") or []) if t.get("lines") or t.get("text")]
            try:
                rc = self.brain.reel_check(pkg) if len(zuege) >= 3 else {"score": 0, "fehlt": "zu wenig Inhalt"}
            except Exception as e:      # noqa: BLE001
                rc = {"score": 0, "fehlt": str(e)[:60]}
            if int(rc.get("score") or 0) < 8:
                q["status"] = "dropped"
                self.log(f"kein reel ({q['id']}): {rc.get('fehlt') or 'kein klarer Punkt'}")
                return
            q["caption"] = self.caption(pkg, credit)
            return self.render_reel(q, photo)
        pkg["layout"] = pkg.get("layout") or self.waehle_layout(pkg, photo is not None, seed)
        foto_cover = photo is not None and pkg["layout"] in ("foto", "duoton")   # Band/Fenster: Fläche ist die Farbe
        pkg["farbe"] = pkg.get("farbe") or self.pick_colors(pkg, foto=foto_cover)
        pkg["hauptfarbe"] = render.hauptfarbe(pkg["farbe"], foto_cover)
        imgs = render.carousel(pkg, photo, wagnis=wagnis, seed=seed, credit=credit)
        if not self.qa_gate(q, imgs, pkg):
            return
        q["media"] = [self.store.media(f"{int(self.ts())}-{q['id']}-{n}.jpg", render.jpeg(im)) for n, im in enumerate(imgs)]
        q["cover_jpeg"] = None
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(imgs[0], 85)
        self._slides = getattr(self, "_slides", {})
        self._slides[q["id"]] = [render.jpeg(im, 80) for im in imgs[1:]]
        self.decide(q, pkg, credit)

    def photo_post(self, ev):
        """Du schickst ein Foto mit Text: daraus wird ein Post mit genau diesem Foto. Fotograf als @name im Text
        (oder „eigenes foto“ = ohne Nachweis)."""
        text = ev.get("text") or ""
        h = re.search(r"@([A-Za-z0-9._]{2,30})", text)
        eigen = re.search(r"eigene?s? foto|ohne (credit|nachweis)", text, re.I)
        if not (h or eigen):
            self.tg.say("Foto ist angekommen, aber von wem ist es? Schick es bitte nochmal mit dem @Instagram-Namen des "
                        "Fotografen in der Bildunterschrift (oder „eigenes foto“). Ohne Nachweis poste ich kein fremdes Foto.")
            return
        if len(re.sub(r"@\S+|eigene?s? foto", "", text).strip()) < 15:
            self.tg.say("Schreib mir noch kurz in die Bildunterschrift, worum es geht – daraus mache ich den Post.")
            return
        data = self.tg.download(ev["photo_id"])
        url = self.store.media(f"{int(self.ts())}-fotopost.jpg", data)
        credit = f"foto: @{h.group(1)}" if h else None
        qid = self.enqueue("idee", idea={"idee_von_jd": text, "foto_url": url, "credit": credit,
                                         "tag_user": h.group(1) if h else ""}, priority=True)
        self.st["queue"][-1].update(sofort=True, chef=True, kat="info")
        self.tg.say("Danke! Ich baue daraus einen Post mit deinem Foto und schicke dir gleich die Vorschau.")
        self.log(f"fotopost: {qid}")

    def remake(self, e):
        """Einen schon geposteten Beitrag komplett neu machen (gleiche Meldung, neu geschrieben und gestaltet) –
        mit dem Hinweis der Redaktion. Der alte Post bleibt online, bis du ihn in der App löschst."""
        such = e["remake"].lower()
        orig = next((q for q in reversed(self.st["queue"])
                     if such in " ".join((q.get("pkg") or {}).get("hook") or []).lower()), None)
        if not orig:
            self.log(f"neu machen: „{e['remake']}“ nicht gefunden")
            self.tg.say(f"Den Post „{e['remake']}“ finde ich nicht mehr im Gedächtnis – neu machen geht so nicht.")
            return
        qid = self.enqueue(orig["mode"], kind="feed", story=orig.get("story") if orig.get("story") in self.st["stories"] else None,
                           idea=orig.get("idea"), priority=True)
        nq = self.st["queue"][-1]
        if e.get("foto_datei"):                       # Foto aus dem Repo, mit Nachweis
            nq["idea"] = dict(nq.get("idea") or {}, foto_datei=e["foto_datei"],
                              credit=e.get("foto_credit"), tag_user=e.get("foto_tag", ""))
        nq.update(sofort=True, chef=True, kat=orig.get("kat") or "info", remake_of=orig["id"],
                  qa_note=("NEU MACHEN: Dieser Beitrag ist schon online und wird komplett neu gemacht – frisch geschrieben, "
                           "schöner gestaltet. Hinweis der Redaktion: " + (e.get("hinweis") or "")))
        if not nq.get("story") and orig.get("pkg"):
            pkg = dict(orig["pkg"])
            if e.get("hinweis"):
                try:
                    r = self.brain.edit(pkg, e["hinweis"], {})
                    pkg.update({k: v for k, v in (r.get("aenderungen") or {}).items() if v})
                except Exception as ex:      # noqa: BLE001
                    self.log(f"neu machen: Hinweis nicht eingearbeitet ({str(ex)[:60]})")
            pkg.pop("farbe", None)
            nq.update(mode="fertig", idea=dict(nq.get("idea") or {}, pkg=pkg, foto=True))
        self.log(f"neu machen: {orig['id']} → {qid}")

    def load_sofort(self):
        """Fertige Posts aus data/sofort.yaml (von der Redaktion eingespeist) einmalig einreihen."""
        import yaml
        path = Path(self.cfg["_root"], "data", "sofort.yaml")
        if not path.exists() or not getattr(self.tg, "live", False):
            return
        for e in yaml.safe_load(path.read_text()) or []:
            key = f"sofort:{e.get('id')}"
            if e.get("remake") and not self.st["done"].get(key):
                self.st["done"][key] = 1
                self.remake(e)
                continue
            if not e.get("pkg") or self.st["done"].get(key):
                continue
            if e.get("gueltig_bis") and datetime.fromisoformat(e["gueltig_bis"]).timestamp() < self.ts():
                self.st["done"][key] = "abgelaufen"
                continue
            self.st["done"][key] = 1
            for old in self.st["queue"]:                      # ältere Fassung zurückziehen
                if e.get("ersetzt") and old.get("eingespeist") == e["ersetzt"] and old["status"] in ("new", "waiting", "ready"):
                    old["status"] = "dropped"
                    self.tg.mark(old.get("tg"), "Ersetzt durch neue Fassung ↓")
            self.enqueue("fertig", kind=e.get("kind", "feed"),
                         idea={"pkg": e["pkg"], "foto": e.get("foto", True), "kacheln": e.get("kacheln") or [],
                               "video": e.get("video"), "cover": e.get("cover")})
            self.st["queue"][-1].update(priority=True, sofort=True, kat="info", eingespeist=e["id"])
            self.log(f"eingespeist: {e['id']}")

    def produce_ready(self, q):
        """Fertig geschriebener Post: nicht neu schreiben, nur Foto (falls gewünscht), Layout, Kontrolle, Vorschau."""
        pkg = dict(q["idea"]["pkg"])
        pkg.setdefault("slides", [])
        pkg["sources"] = [x if isinstance(x, dict) else {"name": str(x), "url": ""} for x in pkg.get("sources") or []]
        pkg["hashtags"] = [str(h).lstrip("#") for h in pkg.get("hashtags") or []]
        pkg.setdefault("caption", "")
        pkg.setdefault("reel", [])
        idea = q["idea"]
        if idea.get("video"):                     # fertig gerendertes Reel aus dem Repo (von der Redaktion abgenommen)
            video = (self.root / idea["video"]).read_bytes()
            cover = Image.open(self.root / idea["cover"]).convert("RGB")
            stamp = int(self.ts())
            q["media"] = [self.store.media(f"{stamp}-{q['id']}.mp4", video)]
            q["cover"] = self.store.media(f"{stamp}-{q['id']}-cover.jpg", render.jpeg(cover))
            self._cover = getattr(self, "_cover", {})
            self._cover[q["id"]] = render.jpeg(cover, 85)
            self._video = getattr(self, "_video", {})
            self._video[q["id"]] = video
            self.decide(q, pkg, None)
            return
        photo, credit = (self.pick_photo(q, pkg) if idea.get("foto", True) else (None, None))
        self.fix_rubric(q, pkg)
        pkg["farbe"] = pkg.get("farbe") or self.pick_colors(pkg)
        imgs = render.carousel(pkg, photo, seed=q["id"], credit=credit)
        if idea.get("kacheln"):                   # fertige Fotokacheln ersetzen das gerenderte Cover
            fertig = [Image.open(self.root / k).convert("RGB") for k in idea["kacheln"]]
            imgs = fertig + imgs[1:]
        video = None
        if pkg.get("illustration") == "signal_for_help":
            from .design import illus, reel as reelmod
            _, ink = render.palette(pkg.get("rubric", "news"), False, None, pkg.get("farbe"))
            base = imgs[0]
            imgs[0] = illus.signal_static(base, ink)            # Standbild für Vorschau und Kontrolle
            path = f"/tmp/{q['id']}-cover.mp4"
            illus.write_video(illus.signal_frames(base, ink), path, ffmpeg=reelmod.ffmpeg_exe())
            video = Path(path).read_bytes()
        if not self.qa_gate(q, imgs, pkg):
            return
        q["media"] = [self.store.media(f"{int(self.ts())}-{q['id']}-{n}.jpg", render.jpeg(im)) for n, im in enumerate(imgs)]
        if video:
            q["media"][0] = self.store.media(f"{int(self.ts())}-{q['id']}-0.mp4", video)   # animierte erste Kachel
            self._video = getattr(self, "_video", {})
            self._video[q["id"]] = video
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(imgs[0], 85)
        self._slides = getattr(self, "_slides", {})
        self._slides[q["id"]] = [render.jpeg(im, 80) for im in imgs[1:]]
        self.decide(q, pkg, credit)

    HIST = {"history", "jahrestag", "damals"}

    def trim_slides(self, q, pkg, max_words=35, max_slides=4):
        """Letzte Sicherung gegen Textwände: zu lange Slides einmal gezielt kürzen lassen, sonst hart abschneiden."""
        slides = pkg.get("slides") or []
        lang = [i for i, sl in enumerate(slides) if len(str(sl.get("body", "")).split()) > max_words + 5]
        if lang or len(slides) > max_slides:
            try:
                r = self.brain.edit(pkg, f"Kürze die Slides: höchstens {max_slides} Slides, jede höchstens {max_words} "
                                         "Wörter, ein Gedanke pro Slide. Details in die Caption. Sonst nichts ändern.", {})
                neu = (r.get("aenderungen") or {}).get("slides")
                if neu:
                    pkg["slides"] = neu
                for k in ("caption",):
                    if (r.get("aenderungen") or {}).get(k):
                        pkg[k] = r["aenderungen"][k]
            except Exception as e:      # noqa: BLE001
                self.log(f"kürzen {q['id']}: {str(e)[:60]}")
        out = []
        for sl in (pkg.get("slides") or [])[:max_slides]:
            words = str(sl.get("body", "")).split()
            if len(words) > max_words + 10:          # immer noch zu lang: am letzten Satzende vor der Grenze schneiden
                cut = " ".join(words[:max_words + 10])
                end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
                sl = dict(sl, body=cut[:end + 1] if end > 40 else cut.rstrip(",;:") + " …")
            out.append(sl)
        if out:
            pkg["slides"] = out

    def fix_rubric(self, q, pkg):
        """Rubrik nicht dem Zufall überlassen: Historisches ist immer „was war“, kurios/„wer macht wat“ nur für heute."""
        idea = q.get("idea") or {}
        quelle = idea.get("rubrik") if isinstance(idea, dict) else None
        geprueft = ""
        if q["mode"] != "damals" and quelle not in ("history", "jahrestag") and q["mode"] != "foto":
            try:                                # eigene Prüfung jedes Posts – nicht dem Schreiber überlassen
                r = self.brain.rubrik_check(pkg, self.now().strftime("%d.%m.%Y"))
                geprueft = r.get("rubric") or ""
            except Exception as e:      # noqa: BLE001
                self.log(f"rubrik-prüfung {q.get('id')}: {str(e)[:60]}")
        if q["mode"] == "damals" or quelle in ("history", "jahrestag") or pkg.get("historisch") is True \
                or geprueft == "history":
            if pkg.get("rubric") != "history":
                self.log(f"rubrik korrigiert {q.get('id')}: {pkg.get('rubric')} → history")
            pkg["rubric"] = "history"
        elif geprueft in render.cd.LABELS and geprueft != pkg.get("rubric"):
            self.log(f"rubrik korrigiert {q.get('id')}: {pkg.get('rubric')} → {geprueft}")
            pkg["rubric"] = geprueft
        elif pkg.get("rubric") == "history":
            pkg["rubric"] = "fact"              # „was war“ nur für echte Geschichte
        if pkg.get("rubric") not in render.cd.LABELS:
            pkg["rubric"] = "news"

    def waehle_layout(self, pkg, hat_foto, seed):
        """Cover-Layout passend zum Inhalt, gewichtet nach dem Lernbuch, nie zweimal hintereinander dasselbe
        (außer es passt nur eins). Foto-Cover nur mit einem Foto, das das Thema wirklich zeigt."""
        from .design import layouts as L
        opts = L.passende_cover(pkg, hat_foto)
        letzte = [(p.get("merkmale") or {}).get("layout") for p in self.st["posted"] if p.get("kind") == "feed"][-3:]
        wahl = lernen.waehle(self.st.get("lernbuch") or {}, "layout", opts, random.Random(seed), letzte=letzte)
        self.log(f"layout: {wahl} (passend: {', '.join(opts)})")
        return wahl

    def pick_colors(self, pkg, foto=False):
        """Das Raster soll bunt sein. Gezählt werden BEIDE Farben eines Posts – nicht nur die „Hauptfarbe“: Am 6.12.
        war es zu viel Kirsche, am 12.12. steckte Zitrone in 7 von 11 Posts, weil eingefärbte Fotos nur mit ihrer
        dunklen Farbe zählten und Kirsche/Zitrone nur als Kirsche. Neuere Posts wiegen mehr; Farben der letzten drei
        Posts und genau dieselben Paare werden teuer."""
        def pair(x):
            return tuple(x.get("farbe") or render.PALETTES.get(x.get("rubric") or "news", render.PALETTES["news"]))[:2]

        def haupt(x):
            return x.get("hauptfarbe") or render.hauptfarbe(pair(x), False)
        hist = [p for p in self.st["posted"] if p.get("kind") in ("feed", "reel")][-12:]
        hist += [dict(q["pkg"], kind="feed") for q in self.st["queue"]
                 if q["status"] in ("waiting", "ready") and q.get("pkg") and q["pkg"] is not pkg]
        hist = hist[-12:]
        count = {}
        for i, x in enumerate(hist):
            w = 1.0 + i / max(1, len(hist))            # neuere zählen mehr
            for k, f in zip(pair(x), (1.0, 0.8)):
                count[k] = count.get(k, 0) + w * f
        letzte = [set(pair(x)) for x in hist[-3:]]
        recent_sets = {frozenset(pair(x)) for x in hist[-3:]}
        tabu = {haupt(x) for x in hist[-2:]}
        rnd = random.Random(" ".join(pkg.get("hook") or []))

        def kosten(c):
            k = count.get(c[0], 0) + 0.8 * count.get(c[1], 0)
            k += 2.5 * sum((c[0] in s) + (c[1] in s) for s in letzte)
            if frozenset(c) in recent_sets:
                k += 20
            if render.hauptfarbe(c, foto) in tabu:
                k += 8
            return k + rnd.random() * 1.5             # etwas Zufall, damit es nicht mechanisch rotiert
        return list(min(render.CANDY, key=kosten))

    # ── Qualitätskontrolle ──────────────────────────────────
    @staticmethod
    def contact_sheet(imgs, tile=420, cols=3):
        import io
        imgs = [im.convert("RGB") for im in imgs[:9]]
        th = [int(tile * im.height / im.width) for im in imgs]
        rows = [th[i:i + cols] for i in range(0, len(th), cols)]
        H = sum(max(r) for r in rows) + 12 * (len(rows) + 1)
        sheet = Image.new("RGB", (cols * tile + 12 * (cols + 1), H), (255, 255, 255))
        y = 12
        for ri, r in enumerate(rows):
            for ci in range(len(r)):
                im = imgs[ri * cols + ci].resize((tile, r[ci]), Image.LANCZOS)
                sheet.paste(im, (12 + ci * (tile + 12), y))
            y += max(r) + 12
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=88)
        return buf.getvalue()

    def qa_gate(self, q, imgs, pkg, problems=None, kind=None) -> bool:
        """Schaut sich den fertigen Post an, bevor er rausgeht. Durchgefallen → neu machen (max. 2×), sonst verwerfen.
        Jeder Fehler wird zur Lehre, damit er nicht wieder passiert."""
        kind = kind or q.get("kind", "feed")
        stats = self.st.setdefault("qa", {})
        day = self.today()
        if problems:
            res = {"ok": False, "probleme": problems, "technisch": True,
                   "lehre": "Texte so kurz halten, dass sie in jeden Kasten passen; lieber auf mehrere Bilder verteilen."}
        elif imgs:
            try:
                res = self.brain.visual_check(self.contact_sheet(imgs), pkg, kind)
            except Exception as e:      # noqa: BLE001 – fällt die Kontrolle aus, blockiert sie nicht
                self.log(f"bildkontrolle nicht möglich: {str(e)[:80]}")
                return True
        else:
            return True
        if res.get("ok", True) and not problems:
            stats[f"{day}:ok"] = stats.get(f"{day}:ok", 0) + 1
            return True
        probs = "; ".join(res.get("probleme") or [])[:400]
        self.log(f"bildkontrolle beanstandet {q['id']}: {probs}")
        n = q.get("qa_try", 0) + 1
        if not problems and not res.get("technisch") and n > 2 and not q.get("base"):
            weiter = "Das war der dritte Anlauf – ich zeige dir den Post gleich zur Entscheidung."
        elif n <= 2 and not q.get("base"):
            weiter = f"Ich baue jetzt Version {n + 1} und achte genau auf diese Punkte."
        else:
            weiter = "Das ist nicht lesbar zu reparieren – dieser Post wird verworfen. Mit „verworfen“ siehst du ihn."
        msg = (f"🔍 Bildkontrolle, Version {n}: zurückgewiesen\n\n" +
               "\n".join(f"• {p}" for p in (res.get("probleme") or [])) + f"\n\n{weiter}")
        if self.st.get("verbose"):
            try:
                if imgs:
                    self.tg.photo(self.contact_sheet(imgs), msg)
                else:
                    self.tg.say(msg)
            except Exception:      # noqa: BLE001
                self.tg.say(msg)
        if res.get("lehre"):
            self.learn(res["lehre"])
        if res.get("technisch"):
            self.st.setdefault("technik", []).append({"ts": self.ts(), "kind": kind, "text": probs})
            self.st["technik"] = self.st["technik"][-40:]
        q["qa_try"] = q.get("qa_try", 0) + 1
        if q["qa_try"] <= 2 and not q.get("base"):
            q["status"] = "new"
            if res.get("technisch", True) and pkg:
                q["keep_pkg"] = pkg          # Text behalten, nur neu gestalten
            q["qa_note"] = (f"BILDKONTROLLE hat die letzte Fassung zurückgewiesen: {probs}. Mach es diesmal so, dass "
                            f"das nicht passiert – kürzer, klarer, auf mehr Bilder verteilt, wenn nötig.")
            stats[f"{day}:neu"] = stats.get(f"{day}:neu", 0) + 1
            self._redo = True
        elif not problems and not res.get("technisch") and not q.get("base"):
            # Inhaltlich nach zwei Reparaturen noch nicht überzeugend: dir zeigen statt still verwerfen
            pkg["risk"] = "rot"
            pkg["risk_reason"] = "Die Endkontrolle ist sich nach zwei Reparaturen noch unsicher: " + probs[:300]
            self.log(f"bildkontrolle: {q['id']} geht dir zur Entscheidung")
            return True
        else:
            q["status"] = "dropped"
            stats[f"{day}:weg"] = stats.get(f"{day}:weg", 0) + 1
        return False

    def learn(self, lesson):
        """Neue Lehre sofort ins Regelheft – ab dem nächsten Text gültig."""
        lesson = lesson.strip()
        cur = (self.store.get(LESSONS) or b"").decode("utf-8")
        if not lesson or lesson.lower() in cur.lower():
            return
        self.store.put(LESSONS, (cur + f"- {lesson}\n").encode("utf-8"))
        self.brain.rules += f"\n- {lesson}"
        self.st.setdefault("lehren", []).append(lesson)
        self.st["lehren"] = self.st["lehren"][-80:]
        if cur.count("\n") >= 25:
            self.step("regelheft", self.consolidate)

    def consolidate(self, announce=False):
        """Regelheft aufräumen: Lehren der Bildkontrolle + deine Kritik → max. 15 klare Regeln."""
        cur = (self.store.get(LESSONS) or b"").decode("utf-8")
        lessons, crit = self.st.get("lehren", []), self.st.get("kritik", [])
        if not lessons and not crit:
            return
        res = self.brain.distill(lessons, crit, cur)
        rules = [r.strip() for r in res.get("regeln") or [] if r.strip()][:15]
        if not rules:
            return
        self.store.put(LESSONS, ("\n".join(f"- {r}" for r in rules) + "\n").encode("utf-8"))
        self.st["lehren"], self.st["kritik"] = [], []
        neu = [n for n in res.get("neu") or [] if n][:6]
        if announce and neu:
            self.tg.say("🧠 Dazugelernt:\n" + "\n".join(f"• {n}" for n in neu) +
                        "\n\nGilt ab sofort. Stimmt was nicht, schreib „regel:“ und was stattdessen gelten soll.")

    def pick_photo(self, q, pkg):
        """Reihenfolge: freigegebenes Bild aus der Meldung → freies Foto (Commons) → keins (Typo).
        Hat ein Account ein passendes Bild ohne Freigabe, kommt eine Foto-Anfrage an dich."""
        import io
        idea = q.get("idea") if isinstance(q.get("idea"), dict) else {}
        if idea.get("foto_url") or idea.get("foto_datei"):     # Foto, das du geschickt/vorgegeben hast: genau das
            try:
                raw = (self.root / idea["foto_datei"]).read_bytes() if idea.get("foto_datei") \
                    else self.fetch_bytes(idea["foto_url"])
                photo = Image.open(io.BytesIO(raw)).convert("RGB")
                if idea.get("tag_user"):
                    q["tag_user"] = idea["tag_user"]
                pkg["fotoslide"] = True
                return photo, idea.get("credit")
            except Exception as e:      # noqa: BLE001
                self.log(f"fotopost: Foto nicht lesbar ({str(e)[:60]})")
        items = self.material(q).get("meldungen", []) if q.get("story") else []
        nie = [x.lower() for x in self.cfg.get("keine_fotos", [])]
        artikel = []        # Bilder aus den Meldungen – gehen wie alle anderen durch die Bildredaktion (kein Blindgriff)
        for it in items:
            ok = it.get("image_ok") or (f"bildquelle: @{it['handle']}" if it.get("handle") in self.st["bildfreigaben"] else None)
            wer = f"{it.get('source', '')} {it.get('handle', '')}".lower()
            if any(n in wer for n in nie):
                continue
            if it.get("image") and ok and len(artikel) < 2:
                try:
                    r = self.http.get(it["image"], timeout=60)
                    r.raise_for_status()
                    artikel.append(({"page": it["image"], "credit": ok, "quelle": "artikel",
                                     "tag_user": ok[7:] if ok.startswith("foto: @") else ""},
                                    Image.open(io.BytesIO(r.content)).convert("RGB")))
                except Exception:
                    pass
        story = self.st["stories"].get(q.get("story") or "", {})
        if story.get("score", 0) >= 7:
            asked = False
            for it in items:
                if asked or not it.get("image"):
                    continue
                for h in (it.get("credits") or []) + ([it["handle"]] if it.get("ask_source") else []):
                    r = self.judge(f"news:{it['id']}", it["image"], {"handle": h, "caption": it.get("summary")}, "news")
                    if self.worth_asking(h, r, self.cfg["photos"]["news_min"]):
                        self.ask(h, {"story": q.get("story"), "qid": q["id"], "link": it.get("link"),
                                     "title": story.get("title", ""), "rating": r}, it, story.get("title", ""))
                        asked = True
                        break
        if pkg.get("person") and len(artikel) < 3:
            # Personen-Post: in ALLEN gesammelten Meldungen der letzten Tage nach Fotos dieser Person suchen
            name = pkg["person"].strip()
            nach = name.split()[-1].lower() if name else ""
            for it in sorted(self.st["items"].values(), key=lambda x: x.get("published") or 0, reverse=True):
                if len(artikel) >= 3 or not nach:
                    break
                text = f"{it.get('title', '')} {it.get('summary', '')}".lower()
                wer = f"{it.get('source', '')} {it.get('handle', '')}".lower()
                if nach in text and it.get("image") and it.get("image_ok") and not any(n in wer for n in nie) \
                        and all(it["image"] != h["page"] for h, _ in artikel):
                    try:
                        r = self.http.get(it["image"], timeout=60)
                        r.raise_for_status()
                        ok = it["image_ok"]
                        artikel.append(({"page": it["image"], "credit": ok, "quelle": "artikel",
                                         "tag_user": ok[7:] if ok.startswith("foto: @") else ""},
                                        Image.open(io.BytesIO(r.content)).convert("RGB")))
                    except Exception:
                        pass
        queries = list(pkg.get("photo_queries") or []) + ([pkg["photo_query"]] if pkg.get("photo_query") else [])
        if pkg.get("person") and pkg["person"] not in queries:
            queries = [pkg["person"]] + queries
        tried = []
        # Runde 0 – genaue Motive: das Wikipedia-Bild zur Person, zum Gebäude, zum Ort, zur Sache (30.12.: beim
        # Alligator-Post kam eine leere Station, weil nach „Schwebebahn Werther Brücke“ gesucht wurde)
        motive = [m for m in (pkg.get("bild_motive") or []) if isinstance(m, str)]
        quelle_titel = ((q.get("idea") or {}).get("quelle") or {}) if isinstance((q.get("idea") or {}).get("quelle"), dict) else {}
        motive += [quelle_titel.get("titel")] if quelle_titel.get("titel") else []
        wiki_hits = []
        if motive:
            try:
                wiki_hits = [h for h in commons.wiki_bilder(motive, http=self.http)
                             if h["page"] not in set(self.st["used_photos"])][:3]
            except Exception as e:      # noqa: BLE001
                self.log(f"wikibilder: {str(e)[:60]}")
        if queries or artikel or wiki_hits:
            # Runde 1 – eigene Quellen: Artikelbilder, Wikipedia-Motive, Hashtag-Fotos, Wikimedia/Openverse
            cands = wiki_hits + ((self.tagpool_candidates(queries) +
                                  commons.candidates(queries, set(self.st["used_photos"]), self.http)) if queries else [])
            cands = cands[:max(3, 6 - len(artikel))]
            ims = list(artikel)
            for h in cands:
                try:
                    ims.append((h, commons.fetch(h, self.http)))
                except Exception:      # noqa: BLE001
                    pass
            tried = [h["page"] for h, _ in ims]
            hit = self._bildwahl(q, pkg, ims)
            if hit:
                return hit
            self.log(f"foto: {len(ims)} Kandidaten aus eigenen Quellen, keiner passt ({queries[:2]})")
        if pkg.get("visual") == "foto" or pkg.get("person"):
            # Runde 2 – Bildredakteur mit Internet: sucht gezielt im Netz weiter (Lokalmedien, Vereine, Galerien …)
            hit = self._bildrecherche(q, pkg, tried)
            if hit:
                return hit
            q["_foto_fehlt"] = True
        return None, None

    def wetter_stufe(self, slug):
        """Höchste DWD-Warnstufe in einer Geschichte – None, wenn es keine Wetterwarnung ist."""
        s = self.st["stories"].get(slug or "") or {}
        st = [(self.st["items"].get(i) or {}) for i in s.get("items") or []]
        st = [int(x.get("stufe") or 2) for x in st if x.get("source") == "Deutscher Wetterdienst"]
        return max(st) if st else None

    def wetter_doppelt(self, slug, ausser=None) -> bool:
        """Wetter höchstens einmal am Tag (10./11.12.: Böen und Gewitter hintereinander, fast gleicher Inhalt).
        Ein zweiter Wetterpost nur, wenn die Warnstufe steigt – sonst gehört das in die Story."""
        stufe = self.wetter_stufe(slug)
        if stufe is None:
            return False
        heute = [p.get("wetter") for p in self.st["posted"] if p.get("day") == self.today() and p.get("wetter")]
        heute += [self.wetter_stufe(q.get("story")) for q in self.st["queue"] if q["id"] != ausser and q.get("story")
                  and q["status"] in ("waiting", "ready") and q.get("story") != slug]
        heute = [x for x in heute if x]
        return bool(heute) and stufe <= max(heute)

    def drängt(self, q) -> bool:
        """Darf ein Post Abstand und Tagesgrenze reißen? Nur Eilmeldungen, was der Chef selbst losgeschickt hat,
        und Warnungen/Sperrungen, die JETZT gelten (in den nächsten 6 Stunden enden) – nicht schon jede
        zeitkritische Meldung (Tunnel zu am 30.12. ist kein Grund, 10 Minuten nach dem letzten Post zu senden)."""
        if q.get("priority") or q.get("chef"):
            return True
        s = self.st["stories"].get(q.get("story") or "") or {}
        if s.get("breaking") and s.get("score", 0) >= self.k["breaking_score"]:
            return True
        ends = []
        for i in s.get("items") or []:
            g = (self.st["items"].get(i) or {}).get("gilt_bis")
            if g:
                try:
                    ends.append(datetime.fromisoformat(g).timestamp())
                except ValueError:
                    pass
        return bool(ends) and min(ends) < self.ts() + 6 * 3600

    def urgent(self, q):
        """Eilt der Post (Sperrung, Warnung, Sofort-Meldung)? Dann nicht auf ein Foto warten."""
        st = self.st["stories"].get(q.get("story") or "", {})
        return bool(q.get("priority") or q.get("sofort") or st.get("zeitkritisch") or st.get("breaking"))

    def _bildwahl(self, q, pkg, ims):
        """Claude wählt aus den Kandidaten das passende Foto (oder keins)."""
        if not ims:
            return None
        try:
            sheet = self.contact_sheet([im for _, im in ims], tile=500, cols=len(ims))
            wahl = self.brain.choose_photo(sheet, pkg, len(ims), [h.get("quelle") or "frei" for h, _ in ims]) or {}
            pick = int(wahl.get("nr") or 0)
        except Exception as e:      # noqa: BLE001
            self.log(f"bildwahl: {str(e)[:80]}")
            return None
        if not 1 <= pick <= len(ims):
            return None
        treffer = int(wahl.get("treffer") or 0)
        if treffer and treffer < 7:
            # Foto zeigt nicht das Thema selbst, nur „irgendwas in der Nähe“ – dann lieber ein starkes Typo-Layout
            self.log(f"bildwahl: bestes Foto zeigt das Thema nur {treffer}/10 – kein Foto")
            return None
        h, im = ims[pick - 1]
        pkg["foto_text"] = (wahl.get("bildtext") or "").strip()
        # Die große Fotokachel nur, wenn das Bild wirklich trägt (sonst war sie nur ein Zierspruch)
        pkg["fotoslide"] = bool(wahl.get("zeigen", True)) and (not treffer or treffer >= 8) and bool(pkg["foto_text"])
        pkg["bildart"] = "archiv" if h.get("quelle") == "wikipedia" else ("artikel" if h.get("quelle") == "artikel" else "foto")
        pkg["bild_treffer"] = treffer
        self.st["used_photos"].append(h["page"])
        if h.get("tag_user"):
            q["tag_user"] = h["tag_user"]
        return im, h["credit"]

    def _bildrecherche(self, q, pkg, tried):
        """Im Netz nach echten Fotos suchen, Agenturen/Funke/Symbolbilder raus, dann wie gewohnt auswählen."""
        import io
        tried = tried + list(q.get("foto_versucht") or [])
        try:
            res = self.brain.bild_recherche(pkg, tried) or {}
        except Exception as e:      # noqa: BLE001
            self.log(f"bildrecherche: {str(e)[:80]}")
            return None
        nie = [x.lower() for x in self.cfg.get("keine_fotos", [])] + ["waz", "westfalenpost", "funke"]
        ims = []
        for f in (res.get("fotos") or [])[:6]:
            url, cred = f.get("bild") or "", (f.get("nachweis") or "").strip()
            hint = f"{cred} {f.get('seite', '')}".lower()
            if not url or not cred or url in tried or sources.AGENTUR.search(cred) or any(n in hint for n in nie) \
                    or re.search(r"symbol(bild|foto)|pixabay|unsplash|pexels|shutterstock", hint):
                continue
            try:
                r = self.http.get(url, timeout=60, headers=sources.UA_BROWSER)
                r.raise_for_status()
                im = Image.open(io.BytesIO(r.content)).convert("RGB")
                if min(im.size) < 400:
                    continue
                credit = cred if cred.lower().startswith("foto") else f"foto: {cred}"
                ims.append(({"page": url, "credit": credit, "quelle": "artikel"}, im))
            except Exception:      # noqa: BLE001
                continue
        q["foto_versucht"] = (list(q.get("foto_versucht") or []) + [h["page"] for h, _ in ims])[-30:]
        hit = self._bildwahl(q, pkg, ims)
        self.log(f"bildrecherche: {len(ims)} Fotos im Netz gefunden, " + ("eins passt" if hit else "keins passt"))
        return hit

    # ── Hashtag-Wache ───────────────────────────────────────
    # Private Beobachtung von Hashtags und Profilen, unabhängig vom Posten. Liste in config.yaml (wache:),
    # Funde verschlüsselt in den Branch `wache`. Meta erlaubt pro Konto 30 verschiedene Hashtags in 7 Tagen:
    # die Wache zählt jede Abfrage mit und fragt nie mehr ab, als frei ist.
    WACHE_MAX_ACCOUNTS = 15
    WOCHE = 7 * 86400

    def _wache_budget(self):
        p = self.cfg.get("photos", {})
        eigene = {t.lower() for t in list(p.get("hashtags", []))[:6] + list(self.cfg.get("foto_hashtags", ["wuppertal"]))}
        return max(0, 30 - len(eigene) - 2)

    @staticmethod
    def _wache_tags(liste):
        """[(tag, breit, eigene_filterwörter)] aus Einträgen wie "lyps", "~graffitiwuppertal", "~muse:graffiti|lyps"."""
        out, gesehen = [], set()
        for x in liste or []:
            x = str(x).strip()
            breit = x.startswith("~")
            x = x.lstrip("~").lstrip("#")
            tag, _, fw = x.partition(":")
            tag = tag.strip().lower()
            if tag and tag not in gesehen:
                gesehen.add(tag)
                out.append((tag, breit, [f.strip().lower() for f in fw.split("|") if f.strip()]))
        return out

    def _wache(self):
        w = self.st.setdefault("wache", {})
        for k, v in (("seen", []), ("funde", []), ("ts", 0), ("abfragen", {}), ("rot_aktiv", {}), ("rot_pos", 0),
                     ("letzte", {})):
            w.setdefault(k, v)
        if w.get("tags") and w.get("ts") and not w["abfragen"]:
            for t in w["tags"]:             # aus der ersten Version: zählen bei Meta noch 7 Tage
                w["abfragen"][t] = w["ts"]
        for k in ("tags", "gefiltert", "eigen", "filter", "accounts", "hinweis"):
            w.pop(k, None)
        return w

    def _wache_plan(self, w):
        c = self.cfg.get("wache") or {}
        now, budget = self.ts(), self._wache_budget()
        kern = self._wache_tags(c.get("kern"))
        pool = self._wache_tags(c.get("rotation"))
        kset = {t for t, _, _ in kern}
        pset = {t for t, _, _ in pool}
        dauer = float(c.get("rotation_tage", 1)) * 86400
        w["rot_aktiv"] = {t: s for t, s in w["rot_aktiv"].items() if now - s < dauer and t in pset and t not in kset}
        lebend = {t for t, ts in w["abfragen"].items() if now - ts < self.WOCHE}
        belegt = lebend | kset | set(w["rot_aktiv"])
        frei = budget - len(belegt)
        for _ in range(len(pool)):
            if frei <= 0:
                break
            t = pool[w["rot_pos"] % len(pool)][0]
            w["rot_pos"] = (w["rot_pos"] + 1) % len(pool)
            if t not in belegt:
                w["rot_aktiv"][t] = now
                belegt.add(t)
                frei -= 1
        wunsch = [x for x in kern] + [x for x in pool if x[0] in w["rot_aktiv"]]
        plan, n = [], len(lebend)
        for x in wunsch:                    # harte Grenze: neue Hashtags nur, solange Platz ist
            if x[0] in lebend:
                plan.append(x)
            elif n < budget:
                plan.append(x)
                n += 1
        drin = {x[0] for x in plan}
        w["rot_aktiv"] = {t: s for t, s in w["rot_aktiv"].items() if t in drin}
        filt = [str(f).lower() for f in c.get("filter", [])]
        profile = [str(x).lower().lstrip("@") for x in c.get("profile", [])][:self.WACHE_MAX_ACCOUNTS]
        return plan, filt, profile, int(c.get("breit_seiten", 3))

    @staticmethod
    def _wache_passt(tag, caption, filt, eigene):
        """Kombi-Suche: ein breiter Hashtag zählt nur zusammen mit einem Filterwort im Text oder in den übrigen
        Hashtags. Wörter, die im Hashtag selbst stecken, zählen nicht (sonst ginge bei #muse alles durch)."""
        cap = (caption or "").lower()
        worte = [f for f in (eigene or filt) if f and f not in tag]
        return any(f in cap for f in worte)

    def wache_config(self, text: str):
        w = self._wache()
        if (text or "").strip().lower() in ("jetzt", "los"):
            w["ts"] = 0
            self.tg.say("Die Wache sieht beim nächsten Takt nach.")
            return
        l = w.get("letzte") or {}
        weg = "geht" if self.graph is not None and not getattr(self.graph, "ig_login", False) else "geht gerade NICHT"
        zeit = datetime.fromtimestamp(l["ts"], self.tz).strftime("%d.%m. %H:%M") if l.get("ts") else "noch nie"
        self.tg.say(f"Wache · zuletzt {zeit} · {l.get('neu', 0)} neue Beiträge · Instagram-Abfrage {weg}\n"
                    f"Abgefragt ({len(l.get('tags', []))}/{self._wache_budget()}): " + " ".join("#" + t for t in l.get("tags", [])) + "\n"
                    + ("Fehler: " + "; ".join(l["fehler"])[:500] if l.get("fehler") else "Keine Fehler."))

    @staticmethod
    def _wache_line(x):
        cap = re.sub(r"\s+", " ", x.get("caption") or "").strip()
        return f"{x.get('quelle', '')} · {(x.get('zeit') or '')[:10]}\n{x.get('link', '')}" + (f"\n{cap[:280]}" if cap else "")

    def run_wache(self):
        w = self._wache()
        if self.graph is None or not self.cfg.get("wache"):
            return
        if self.ts() - w["ts"] < 6 * 3600 or self.st["done"].get("ig_limit_until", 0) > self.ts():
            return
        w["ts"] = self.ts()
        if getattr(self.graph, "ig_login", False):
            w["letzte"] = {"ts": self.ts(), "tags": [], "fehler": ["Instagram-Login-Weg: keine Hashtag-Suche"], "neu": 0}
            self.step("wache-export", self._wache_export, w, "ig_login")
            return
        plan, filt, profile, seiten = self._wache_plan(w)
        seen, neu, fehler, abgefragt = set(w["seen"]), [], [], []
        medien: dict = {}
        nach: dict = {}
        bild_ids = set(w.setdefault("bild_ids", []))
        stopp = False
        for tag, breit, eigene in plan:
            if stopp:
                break
            w["abfragen"][tag] = self.ts()         # zählt bei Meta schon mit der Suche nach der Hashtag-ID
            abgefragt.append(tag)
            for edge, pages in (("recent_media", seiten if breit else 1), ("top_media", 1)):
                try:
                    media = self.graph.hashtag_media_pages(tag, edge, pages)
                except Exception as e:      # noqa: BLE001
                    msg = str(e)
                    fehler.append(f"#{tag}: {msg[:120]}")
                    if any(k in msg for k in ("(#4)", "(#17)", "(#32)", "(#613)")) or "limit" in msg.lower():
                        self.st["done"]["ig_limit_until"] = self.ts() + 3600
                        w["ts"] = self.ts() - 5 * 3600     # in einer Stunde erneut
                        stopp = True
                    break
                for m in media:
                    mid = m.get("id")
                    if mid and mid in seen and mid not in bild_ids:
                        nach.setdefault(mid, m)          # schon gefunden, aber noch ohne Bild: Bild nachholen
                    if not mid or mid in seen:
                        continue
                    if breit and not self._wache_passt(tag, m.get("caption"), filt, eigene):
                        continue
                    seen.add(mid)
                    medien[mid] = m
                    neu.append({"id": mid, "quelle": f"#{tag}", "link": m.get("permalink", ""),
                                "caption": (m.get("caption") or "")[:600], "zeit": m.get("timestamp", ""), "ts": self.ts()})
        for acc in ([] if stopp else profile):
            try:
                bd = self.graph.business_discovery(acc, 25)
            except Exception as e:      # noqa: BLE001
                fehler.append(f"@{acc}: {str(e)[:120]}")
                continue
            for m in (bd.get("media") or {}).get("data", []):
                if m.get("id") and m["id"] in seen and m["id"] not in bild_ids:
                    nach.setdefault(m["id"], m)
                if m.get("id") and m["id"] not in seen:
                    seen.add(m["id"])
                    medien[m["id"]] = m
                    neu.append({"id": m["id"], "quelle": f"@{acc}", "link": m.get("permalink", ""),
                                "caption": (m.get("caption") or "")[:600], "zeit": m.get("timestamp", ""), "ts": self.ts()})
        # Bildlinks laufen bei Meta ab: jetzt holen, solange sie gelten. Zuerst Posts, die ihn beim Namen nennen,
        # dann solche mit Graffiti-Bezug; fremde Posts (Musik, Mode …) bekommen kein Bild.
        w["funde"] = (w["funde"] + neu)[-1500:]
        nach_id = {f["id"]: f for f in w["funde"]}
        kand = [(self._wache_wert(m.get("caption")), m.get("timestamp", ""), mid, m)
                for mid, m in list(medien.items()) + [(i, m) for i, m in nach.items() if i in nach_id]]
        kand = sorted((k for k in kand if k[0] > 0), key=lambda k: (k[0], k[1]), reverse=True)
        bilder = {}
        for _, _, mid, m in kand[:self.WACHE_MAX_BILDER]:
            b = self._wache_bild(m)
            if b and mid in nach_id:
                bilder[mid] = b
                nach_id[mid]["bild"] = 1
                bild_ids.add(mid)
        w["bild_ids"] = list(bild_ids)[-3000:]
        w["seen"] = list(seen)[-8000:]
        w["abfragen"] = {t: ts for t, ts in w["abfragen"].items() if self.ts() - ts < 30 * 86400}
        w["letzte"] = {"ts": self.ts(), "tags": abgefragt, "fehler": fehler[:15], "neu": len(neu)}
        if fehler:
            self.log("wache: " + " | ".join(fehler)[:300])
        modus = "ok" if (neu or not fehler or len(fehler) < len(abgefragt) + len(profile)) else "fehler"
        self.step("wache-export", self._wache_export, w, modus, fehler, bilder)

    WACHE_MAX_BILDER = 120

    @staticmethod
    def _wache_wert(caption) -> int:
        """2 = nennt ihn (Zappel, Raphael/Raffi/Raphi Mohr, Muse/Zippo mit LYPS/LYPZ); 1 = Graffiti-Bezug; 0 = sonst."""
        t = (caption or "").lower()
        if re.search(r"zappel|raphael mohr|raffi mohr|raphi mohr", t) or (
                re.search(r"\b(muse|zippo|raffi|raphi)\b", t) and re.search(r"\blyp[sz]?\b", t)):
            return 2
        if re.search(r"graff|writer|writing|piece|spray|streetart|street art|mural|wandbild|train|bombing|hall of fame|\bwand\b|\bwall\b", t):
            return 1
        return 0
    WACHE_BILD_TAGE = 21

    def _wache_bild(self, m: dict) -> bytes | None:
        """Vorschaubild eines Posts als kleines JPEG (max. 720 px). Video: ein Standbild per ffmpeg.
        Karussell: das erste Element. Fehlt etwas oder klappt es nicht: None, der Fund bleibt trotzdem."""
        import io
        typ, url = m.get("media_type"), m.get("media_url")
        if typ == "CAROUSEL_ALBUM" or not url:
            kids = (m.get("children") or {}).get("data") or []
            k = next((c for c in kids if c.get("media_url")), None)
            if not k:
                return None
            typ, url = k.get("media_type"), k.get("media_url")
        if not str(url).startswith("https://"):
            return None
        try:
            if typ == "VIDEO":
                import subprocess
                import imageio_ffmpeg
                r = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-ss", "0.5", "-i", url,
                                    "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                                   capture_output=True, timeout=60)
                raw = r.stdout
            else:
                resp = self.http.get(url, timeout=30)
                if resp.status_code != 200 or len(resp.content) > 25_000_000:
                    return None
                raw = resp.content
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            im.thumbnail((720, 720))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=80, optimize=True, progressive=True)
            return out.getvalue()
        except Exception as e:      # noqa: BLE001
            self.log(f"wache-bild {m.get('id')}: {str(e)[:100]}")
            return None

    def _wache_enc(self, raw: bytes) -> bytes:
        """Hybrid verschlüsseln: zufälliger Fernet-Schlüssel, der mit dem öffentlichen RSA-Schlüssel eingepackt wird."""
        import base64
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        pub = Path(__file__).resolve().parent.parent / "data" / "wache_pub.pem"
        key = Fernet.generate_key()
        pk = serialization.load_pem_public_key(pub.read_bytes())
        ek = pk.encrypt(key, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        return json.dumps({"v": 1, "key": base64.b64encode(ek).decode(), "data": Fernet(key).encrypt(raw).decode()}).encode()

    def _wache_export(self, w, modus, fehler=(), bilder=None):
        """Funde verschlüsselt (öffentlicher Schlüssel im Repo) in den Branch `wache` legen. Nur wer den
        privaten Schlüssel hat, kann sie lesen; dort holt die Recherche sie automatisch ab."""
        if not hasattr(self.store, "_push_orphan"):
            return
        pub = Path(__file__).resolve().parent.parent / "data" / "wache_pub.pem"
        if not pub.exists():
            return
        body = json.dumps({"stand": self.now().isoformat(timespec="minutes"), "modus": modus, "fehler": list(fehler)[:20],
                           "abgefragt": (w.get("letzte") or {}).get("tags", []), "funde": w.get("funde", [])[-1500:]},
                          ensure_ascii=False).encode("utf-8")
        files = {"funde.enc": self._wache_enc(body)}
        # Bilder der letzten Wochen mitnehmen (der Branch wird jedes Mal neu geschrieben); ältere sind längst abgeholt
        frisch = {f["id"] for f in w.get("funde", []) if f.get("bild") and self.ts() - f.get("ts", 0) < self.WACHE_BILD_TAGE * 86400}
        alt = self.store._clone("wache") if hasattr(self.store, "_clone") else None
        if alt:
            try:
                for p in (alt / "bilder").glob("*.enc"):
                    if p.stem in frisch:
                        files[f"bilder/{p.stem}.enc"] = p.read_bytes()
            finally:
                import shutil
                shutil.rmtree(alt, ignore_errors=True)
        for mid, raw in (bilder or {}).items():
            if re.fullmatch(r"[0-9A-Za-z_]+", str(mid)):
                files[f"bilder/{mid}.enc"] = self._wache_enc(raw)
        self.store._push_orphan("wache", files, "wache")

    def refresh_tagpool(self):
        """Alle 6 Stunden: öffentliche Fotos unter #wuppertal/#meinwuppertal merken – Fundus für Wuppertal-Motive."""
        tp = self.st.setdefault("tagpool", {"ts": 0, "items": []})
        if self.graph is None or self.ts() - tp["ts"] < 6 * 3600:
            return
        tp["ts"] = self.ts()
        seen = {x["id"] for x in tp["items"]}
        for tag in self.cfg.get("foto_hashtags", ["wuppertal"]):
            try:
                for m in self.graph.hashtag_media(tag, "top_media", 50):
                    if m.get("media_type") in ("IMAGE", "CAROUSEL_ALBUM") and m.get("media_url") and m["id"] not in seen:
                        seen.add(m["id"])
                        tp["items"].append({"id": m["id"], "url": m["media_url"], "caption": (m.get("caption") or "")[:400],
                                            "permalink": m.get("permalink", ""), "likes": m.get("like_count") or 0,
                                            "ts": self.ts()})
            except Exception as e:      # noqa: BLE001
                self.log(f"fotopool #{tag}: {str(e)[:80]}")
        tp["items"] = [x for x in tp["items"] if self.ts() - x["ts"] < 6 * 86400][-300:]

    def tagpool_candidates(self, queries, n=2):
        """Passende Fotos aus dem Hashtag-Fundus (Motiv-Wort in der Caption), nur mit ermittelbarem Fotografen und nicht
        schon bei @wuppertal gelaufen."""
        if self.graph is None:
            return []
        words = set()
        for qy in queries:
            words |= {w.lower()[:6] for w in re.findall(r"[A-Za-zÄÖÜäöüß]{4,}", commons.ORTE.sub(" ", qy))}
        if not words:
            return []
        used = set(self.st["used_photos"])
        pool = [x for x in self.st.get("tagpool", {}).get("items", []) if x["permalink"] not in used]
        scored = sorted(((sum(w in x["caption"].lower() for w in words), x["likes"], x) for x in pool),
                        key=lambda t: (-t[0], -t[1]))
        out, wm = [], self.marketing_hashes()
        for hits, _, x in scored:
            if hits == 0 or len(out) >= n:
                break
            h = sources.username_from_permalink(x["permalink"], self.http) or self.graph.oembed_author(x["permalink"])
            if not h:
                continue
            try:
                if any(bin(dhash(self.fetch_bytes(x["url"])) ^ y).count("1") <= 10 for y in wm):
                    continue
            except Exception:      # noqa: BLE001
                continue
            out.append({"url": x["url"], "page": x["permalink"], "credit": f"foto: @{h}", "tag_user": h,
                        "title": x["caption"][:80]})
        return out

    # ── Bildredaktion & Anfragen ────────────────────────────
    def fetch_bytes(self, url):
        r = self.http.get(url, timeout=60)
        r.raise_for_status()
        return r.content

    def judge(self, key, url, meta, purpose):
        """Claude schaut sich das Foto an. Ergebnis wird gemerkt, jedes Bild nur einmal bewertet."""
        if key in self.st["ratings"]:
            return self.st["ratings"][key]
        try:
            raw = self.fetch_bytes(url)
            r = self.brain.rate_photo(raw, meta, purpose)
        except Exception as e:      # noqa: BLE001
            self.log(f"bildbewertung {key}: {str(e)[:80]}")
            r = {"score": 0, "ask": False, "why": "nicht bewertbar"}
        r["purpose"] = purpose
        self.st["ratings"][key] = r
        return r

    def worth_asking(self, handle, r, minimum):
        """Lohnt die Anfrage? Starkes Bild, passender Account, keine Werbung, nicht zu oft fragen."""
        p = self.cfg["photos"]
        today = int(self.st["done"].get(f"{self.today()}:anfragen", 0))
        return (handle and r.get("ask") and r.get("score", 0) >= minimum and not r.get("ad") and not r.get("watermark")
                and r.get("account_type") in ("person", "fotograf", "verein", "initiative")
                and handle not in self.st["bildfreigaben"] and handle not in self.st["abgelehnt"]
                and self.ts() - self.st["angefragt"].get(handle, 0) > p["ask_again_days"] * 86400
                and today < p["max_requests_per_day"])

    def ask(self, handle, req, item, title):
        """Abgeschaltet: Foto-Anfragen zum Abtippen sind dir zu umständlich. Wird nur noch gemerkt, nicht verschickt."""
        self.st["angefragt"][handle] = self.ts()
        return
        self.st["anfragen"][handle] = {**req, "ts": self.ts()}
        k = f"{self.today()}:anfragen"
        self.st["done"][k] = int(self.st["done"].get(k, 0)) + 1
        self.photo_request(handle, item, title)

    def scout_tags(self):
        """Wer @stadtwuppertal markiert: bewerten. Nur Top-Fotos → Anfrage; mit Freigabe → Vorschau an dich."""
        if self.graph is None:
            return
        p = self.cfg["photos"]
        try:
            tagged = self.graph.tagged_media(limit=10)
        except Exception:      # noqa: BLE001 – beim Instagram-Login-Weg gibt es diese Liste ggf. nicht
            return
        for t in tagged:
            key, h = f"tag:{t['id']}", (t.get("username") or "")
            if key in self.st["seen"] or not h or t.get("media_type") not in ("IMAGE", "CAROUSEL_ALBUM") \
                    or not t.get("media_url") or AD.search(t.get("caption") or ""):
                self.st["seen"].setdefault(key, self.ts())
                continue
            self.st["seen"][key] = self.ts()
            r = self.judge(key, t["media_url"], {"handle": h, "caption": t.get("caption")}, "community")
            if h in self.st["bildfreigaben"] and r.get("score", 0) >= p["community_min"] and not r.get("people"):
                self.enqueue("foto", idea={"tag": {"user": h, "image": t["media_url"], "text": (t.get("caption") or "")[:300],
                                                   "rating": r}})
            elif self.worth_asking(h, r, p["community_min"]):
                self.ask(h, {"tag": True, "image": t["media_url"], "text": (t.get("caption") or "")[:300],
                             "link": t.get("permalink"), "rating": r}, t, "dein Foto, auf dem du uns markiert hast")

    def scout_hashtags(self):
        """#meinwuppertal & Co.: die stärksten Fotos finden, bewerten, Fotograf ermitteln, Anfrage vorbereiten.
        Braucht Metas Freigabe „Public Content Access“ – bis dahin schläft dieser Teil still."""
        if self.graph is None or self.st["done"].get("hashtag_off_until", 0) > self.ts():
            return
        last = self.st["done"].get("hashtag_ts", 0)
        if self.ts() - last < self.cfg["photos"]["hashtag_every_min"] * 60:
            return
        self.st["done"]["hashtag_ts"] = self.ts()
        p = self.cfg["photos"]
        cands = []
        for tag in p["hashtags"][:6]:
            try:
                media = self.graph.hashtag_media(tag, "top_media") + self.graph.hashtag_media(tag, "recent_media")
            except Exception as e:      # noqa: BLE001
                if "permission" in str(e).lower() or "(#10)" in str(e) or "(#200)" in str(e):
                    self.st["done"]["hashtag_off_until"] = self.ts() + 86400
                    self.log("hashtag-scout: noch keine Meta-Freigabe (Public Content Access)")
                    return
                raise
            for m in media:
                m["_tag"] = tag.lower()
                key = f"ht:{m['id']}"
                if key in self.st["seen"] or m.get("media_type") not in ("IMAGE", "CAROUSEL_ALBUM") or not m.get("media_url"):
                    continue
                self.st["seen"][key] = self.ts()
                if AD.search(m.get("caption") or ""):
                    continue
                cands.append((m.get("like_count") or 0, key, m))
        wm = self.marketing_hashes()
        for _, key, m in sorted(cands, key=lambda x: -x[0])[:p["rate_per_run"]]:
            h = sources.username_from_permalink(m.get("permalink", ""), self.http) or \
                self.graph.oembed_author(m.get("permalink", ""))
            if not h:
                self.log(f"hashtag-scout: Fotograf zu {m.get('permalink', '')} nicht ermittelbar – ohne Credit kein Post")
                continue
            try:
                hx = dhash(self.fetch_bytes(m["media_url"]))
                if any(bin(hx ^ x).count("1") <= 10 for x in wm):
                    self.log(f"hashtag-scout: Foto von @{h} hatte @wuppertal schon – übersprungen")
                    continue
            except Exception:      # noqa: BLE001
                pass
            self.st["kandidaten"][h] = self.st["kandidaten"].get(h, 0) + 2
            r = self.judge(key, m["media_url"], {"handle": h, "caption": m.get("caption")}, "community")
            if r.get("score", 0) < p["community_min"] or r.get("people"):
                continue
            direkt = m.get("_tag") == "meinwuppertal"     # Regel: #meinwuppertal-Fotos werden übernommen, mit Credit
            if (h and h in self.st["bildfreigaben"]) or direkt:
                self.enqueue("foto", idea={"tag": {"user": h or "", "via": "#meinwuppertal" if not h else "",
                                                   "direkt": direkt and not (h and h in self.st["bildfreigaben"]),
                                                   "image": m["media_url"], "text": (m.get("caption") or "")[:300],
                                                   "rating": r}})
            elif self.worth_asking(h or f"post:{m['id']}", r, p["community_min"]):
                self.ask(h or f"post:{m['id']}", {"tag": True, "image": m["media_url"], "text": (m.get("caption") or "")[:300],
                                                  "link": m.get("permalink"), "rating": r},
                         m, "dein Foto unter #" + m["_tag"])

    def marketing_hashes(self):
        """Fingerabdrücke der Bilder, die @wuppertal (Wuppertal Marketing) zuletzt gepostet hat – die nehmen wir nicht."""
        c = self.st.setdefault("wm_cache", {"ts": 0, "hashes": []})
        if self.ts() - c["ts"] < 6 * 3600 or self.graph is None:
            return c["hashes"]
        c["ts"] = self.ts()
        try:
            media = (self.graph.business_discovery("wuppertal", limit=50).get("media") or {}).get("data", [])
            hs = []
            for m in media:
                if m.get("media_url") and m.get("media_type") in ("IMAGE", "CAROUSEL_ALBUM"):
                    try:
                        hs.append(dhash(self.fetch_bytes(m["media_url"])))
                    except Exception:      # noqa: BLE001
                        pass
            c["hashes"] = (hs + c["hashes"])[:150]
        except Exception as e:      # noqa: BLE001
            self.log(f"wuppertal-abgleich: {str(e)[:80]}")
        return c["hashes"]

    def photo_request(self, handle, item, title=""):
        """Meta lässt die erste DM nur von Menschen zu: Die Engine macht alles fertig, du schickst die Nachricht ab.
        Antwort, Dank, Bild abholen und einbauen erledigt sie danach selbst."""
        about = title[:60] or "dein Foto"
        about = about[0].upper() + about[1:]
        dm = (f"Hey! Wir sind @stadtwuppertal. {about} ist richtig stark. "
              f"Dürfen wir es mit Namensnennung bei uns zeigen? Danke dir!")
        r = (self.st["anfragen"].get(handle) or {}).get("rating") or {}
        link = item.get("permalink") or item.get("link", "")
        why = f"Bewertung: {r.get('score')}/10. {r.get('why', '')}\n\n" if r else ""
        if handle.startswith("post:"):
            who = "Von wem es ist, verrät Instagram mir nicht. Du siehst es, wenn du den Post öffnest."
            steps = (f"1. Post öffnen: {link}\n2. Oben auf den Namen tippen, dann auf „Nachricht“.\n"
                     f"3. Diesen Text einfügen (antippen kopiert ihn):")
        else:
            who = f"Es ist von @{handle}."
            steps = (f"1. Chat öffnen: https://ig.me/m/{handle}\n2. Diesen Text einfügen (antippen kopiert ihn):")
        html = (f"📸 <b>Kannst du kurz eine Nachricht für mich abschicken?</b>\n\n"
                f"Ich habe ein starkes Foto gefunden und würde es gern posten. {who}\n{why}"
                f"Instagram erlaubt Programmen nicht, fremde Leute zuerst anzuschreiben. Deshalb brauche ich dich "
                f"einmal:\n\n{steps}\n<code>{dm}</code>\n\n"
                f"Den Rest mache ich: Ich lese die Antwort, bedanke mich und baue das Foto ein.")
        if self.tg.live and self.tg.chat:
            self.tg._call("sendMessage", chat_id=self.tg.chat, text=html, parse_mode="HTML",
                          disable_web_page_preview="true")
        else:
            self.tg.outbox.append(("foto-anfrage", handle))

    YES = re.compile(r"\b(ja|jo|jap|klar|gern|gerne|okay|ok|sicher|logo|natürlich|na klar|darfst|dürft|mach|passt)\b|👍|✅|🙏|❤", re.I)
    NO = re.compile(r"\b(nein|nö|lieber nicht|nicht|kein)\b", re.I)

    def check_dms(self):
        """Liest Antworten auf Bild-Anfragen: ja → Freigabe merken, danken, Bild holen und nachschieben."""
        if self.graph is None:
            return
        if self.st["done"].get("dm_off_until", 0) > self.ts():
            return
        try:
            convs = self.graph.conversations()
        except Exception as e:      # noqa: BLE001
            if "2534041" in str(e) or "access to Instagram direct messages" in str(e):
                self.st["done"]["dm_off_until"] = self.ts() + 86400
                if not self.st["done"].get("dm_hint"):
                    self.st["done"]["dm_hint"] = self.today()
                    self.tg.say("Ich kann eure Instagram-Nachrichten nicht lesen, weil das in der Instagram-App noch "
                                "gesperrt ist. Brauche ich nur, um Antworten auf Foto-Anfragen mitzubekommen.\n\n"
                                "So schaltest du es frei (einmalig, 20 Sekunden):\nInstagram-App → Profil @stadtwuppertal → "
                                "☰ Menü → Einstellungen → Nachrichten und Antworten auf Stories → Nachrichtensteuerung "
                                "→ Verbundene Tools → „Zugriff auf Nachrichten erlauben“ einschalten.\n\n"
                                "Alles andere läuft auch ohne.")
                return
            raise
        self.st["done"].pop("dm_hint", None)
        for conv in convs:
            msgs = (conv.get("messages") or {}).get("data", [])
            for m in reversed(msgs):                      # älteste zuerst
                frm = m.get("from") or {}
                handle = (frm.get("username") or "").lower()
                if frm.get("id") == self.st.get("ig_user_id") or m["id"] in self.st["dm_seen"]:
                    continue
                self.st["dm_seen"][m["id"]] = self.ts()
                text = m.get("message") or ""
                imgs = [a.get("image_data", {}).get("url") or a.get("file_url")
                        for a in (m.get("attachments") or {}).get("data", [])]
                imgs = [u for u in imgs if u]
                rep = self.st.get("reposts", {}).get(handle)
                if rep and self.RAUS.search(text):
                    self.take_down(frm, handle, rep)
                    continue
                req = next((v | {"h": k} for k, v in self.st["anfragen"].items() if k.lower() == handle), None)
                if not req:
                    open_posts = [k for k in self.st["anfragen"] if k.startswith("post:")]
                    if len(open_posts) == 1 and handle:
                        self.st["anfragen"][handle] = self.st["anfragen"].pop(open_posts[0])
                        req = self.st["anfragen"][handle] | {"h": handle}
                    elif imgs and handle:
                        self.dm_submission(frm, handle, imgs[0], text)
                        continue
                    else:
                        if text.strip() and handle:
                            self.dm_chat(frm, handle, text)
                        continue
                h = req["h"]
                if imgs or (self.YES.search(text) and not self.NO.search(text)):
                    h = handle if h.startswith("post:") else h
                    first = h not in self.st["bildfreigaben"]
                    self.st["bildfreigaben"][h] = self.today()
                    if first:
                        self.graph.reply(frm["id"], "Mega, danke dir! Wir nennen dich als @" + h +
                                         ". Wenn du magst, schick uns das Foto hier gern in voller Größe.")
                        self.tg.say(f"@{h} hat zugesagt. Das Foto kommt mit Namensnennung in den Plan.")
                    if req.get("tag"):
                        self.enqueue("foto", idea={"tag": {"user": h, "image": (imgs or [req.get("image")])[0],
                                                           "text": req.get("text", "")}})
                        self.st["anfragen"].pop(h, None)
                    elif imgs:
                        self.push_update(h, req, imgs[0])
                elif self.NO.search(text):
                    self.st["anfragen"].pop(h, None)
                    self.st["abgelehnt"][h] = self.today()
                    self.tg.say(f"@{h} möchte nicht, dass wir das Foto nutzen. Ist vermerkt, ich frage nicht nochmal.")
                else:
                    import json as _j
                    kb = {"inline_keyboard": [[{"text": "als freigabe werten", "callback_data": f"fa:{h}"},
                                               {"text": "nein", "callback_data": f"fn:{h}"}]]}
                    if self.tg.live and self.tg.chat:
                        self.tg._call("sendMessage", chat_id=self.tg.chat, reply_markup=_j.dumps(kb),
                                      text=f"@{h} hat geantwortet: „{text[:300]}“")

    def dm_chat(self, frm, handle, text):
        """Fremde Nachrichten: Die KI darf nur einordnen und Text vorschlagen. Was passiert, entscheidet dieser Code –
        niemand kann per DM etwas an der Engine ändern."""
        day = self.today()
        cnt = self.st.setdefault("dm_auto", {})
        if handle in self.st["abgelehnt"] and handle not in self.st.get("reposts", {}):
            return
        try:
            r = self.brain.dm_reply(handle, text)
        except Exception as e:      # noqa: BLE001
            self.log(f"dm-antwort {handle}: {str(e)[:80]}")
            return
        art = r.get("art", "tief")
        if art == "foto_raus" and handle in self.st.get("reposts", {}):
            return self.take_down(frm, handle, self.st["reposts"][handle])
        if art in ("spam", "beleidigung"):
            return
        answer = self.URL.sub("", r.get("antwort") or "").strip()
        if self.ICH.search(answer):
            self.log(f"dm-antwort verworfen (Ich-Form): {answer[:60]}")
            answer = ""
        own = cnt.get(handle) == day
        total = sum(1 for d in cnt.values() if d == day)
        if art in ("smalltalk", "tipp") and answer and not own and total < 25:
            self.graph.reply(frm["id"], answer[:600])
            cnt[handle] = day
        if art == "tipp":       # nur sammeln – Tipps haben keinen Einfluss auf die Themen
            self.st.setdefault("tipps", []).append({"von": handle, "text": text[:400], "tag": day})
            self.st["tipps"] = self.st["tipps"][-50:]
        if art in ("tief", "foto_raus") or (art in ("smalltalk", "tipp") and not answer):
            self.tg.say(f"✉️ Nachricht an @stadtwuppertal von @{handle}:\n„{text[:600]}“\n\n"
                        f"Worum es geht: {r.get('kurz', '')}\nDas beantwortest besser du: https://www.instagram.com/direct/inbox/")

    def check_comments(self):
        """Antwortet unter unseren Posts – nur auf gute, witzige, kluge Kommentare. Höchstens 3 pro Post, 12 am Tag."""
        if self.graph is None or getattr(self.graph, "ig_login", False):
            return
        if self.ts() - self.st["done"].get("komm_ts", 0) < 30 * 60:
            return
        self.st["done"]["komm_ts"] = self.ts()
        seen = self.st.setdefault("c_seen", {})
        day = self.today()
        done_today = int(self.st["done"].get(f"{day}:komm", 0))
        me = (self.st.get("ig_name") or "stadtwuppertal").lower()
        for p in [x for x in self.st["posted"] if x.get("ig") and x["ts"] > self.ts() - 3 * 86400][-8:]:
            if done_today >= 12:
                break
            if p.get("weg"):
                continue
            try:
                got = self.graph.comments(p["ig"])
            except Exception:      # noqa: BLE001 – Post gelöscht oder nicht erreichbar: künftig auslassen
                p["weg"] = True
                continue
            new = [c for c in got
                   if c.get("id") not in seen and (c.get("username") or "").lower() != me and not c.get("hidden")]
            for c in new:
                seen[c["id"]] = self.ts()
            if not new:
                continue
            post = " ".join(p.get("hook", [])) + " · " + (p.get("rubric") or p.get("mode") or "")
            try:
                picks = self.brain.pick_comments(post, [{"id": c["id"], "von": c.get("username"), "text": c.get("text")}
                                                        for c in new[:30]], max_n=min(3, 12 - done_today))
            except Exception as e:      # noqa: BLE001
                self.log(f"kommentare: {str(e)[:80]}")
                continue
            ids = {c["id"] for c in new}
            for a in (picks.get("antworten") or [])[:3]:
                txt = self.URL.sub("", a.get("text") or "").strip()
                if self.ICH.search(txt):
                    self.log(f"kommentar-antwort verworfen (Ich-Form): {txt[:60]}")
                    continue
                if a.get("id") in ids and txt and done_today < 12:
                    self.graph.reply_comment(a["id"], txt)
                    done_today += 1
        self.st["done"][f"{day}:komm"] = done_today
        self.st["c_seen"] = {k: v for k, v in seen.items() if v > self.ts() - 14 * 86400}

    # Der Account spricht als Entität („wir“), nie als einzelne Person (30.12.: „das finde ich auch“ unter einem Post)
    ICH = re.compile(r"(?<![\wäöüß])(ich|mich|mir|mein|meine|meinen|meinem|meiner|meines|hab'?\s?ich|isch)(?![\wäöüß])", re.I)

    RAUS = re.compile(r"\b(raus|rausnehmen|lösch\w*|entfern\w*|nicht einverstanden|möchte (ich )?nicht|will (ich )?nicht|"
                      r"bitte nicht|nein|nicht ok|nicht okay|ohne (meine )?erlaubnis)\b", re.I)

    def resonanz_scan(self):
        """Alle 6 Stunden: Was kommt in Wuppertal gerade gut an? Posts, die deutlich über dem Üblichen des jeweiligen
        Accounts laufen, werden Themen-Kandidaten (die Themenprüfung entscheidet danach wie bei allem anderen)."""
        if self.graph is None or getattr(self.graph, "ig_login", False):
            return
        if self.ts() - self.st["done"].get("resonanz_ts", 0) < 6 * 3600:
            return
        self.st["done"]["resonanz_ts"] = self.ts()
        bad = self.st.setdefault("handle_bad", {})
        me = (self.st.get("ig_name") or "stadtwuppertal").lower()
        folgen = []
        fp = self.root / "data/folgen.txt"
        if fp.exists():
            folgen = [h.lower() for line in fp.read_text(encoding="utf-8").splitlines()
                      if not line.startswith("#") for h in line.split()]
        known = {h.lower() for h in self.cfg.get("resonanz", []) + self.cfg.get("vorbilder", [])} | \
                {s["handle"].lower() for s in self.cfg.get("sources", []) if s.get("type") == "instagram"}
        handles = list(dict.fromkeys(
            [h.lower() for h in self.cfg.get("resonanz", [])] + [h.lower() for h in self.cfg.get("vorbilder", [])] + folgen
            + [s["handle"].lower() for s in self.cfg.get("sources", []) if s.get("type") == "instagram"]
            + list(self.st.get("entdeckt", {}).keys())))
        handles = [h for h in handles if h not in bad and h != me and h not in self.st["abgelehnt"]]
        start = int(self.st["done"].get("resonanz_pos", 0)) % max(1, len(handles))
        batch = (handles[start:] + handles[:start])[:40]
        self.st["done"]["resonanz_pos"] = start + len(batch)
        found = []
        for h in batch:
            try:
                d = self.graph.business_discovery(h, limit=15)
            except Exception:      # noqa: BLE001 – Account gibt es nicht oder ist privat
                bad[h] = self.today()
                continue
            if h not in known and h not in self.st.get("entdeckt", {}) and (d.get("followers_count") or 0) < 1500:
                bad[h] = "klein"        # wahrscheinlich Privatperson – nicht auswerten
                continue
            media = [m for m in (d.get("media") or {}).get("data", []) if m.get("caption")]
            if len(media) < 5:
                continue
            scores = sorted(vorbild.score(m) for m in media)
            median = max(scores[len(scores) // 2], 1)
            for m in media:
                age = vorbild.age_hours({"published": (m.get("timestamp") or "").replace("+0000", "+00:00")}, self.ts())
                sc = vorbild.score(m)
                if age <= 96 and sc >= 2 * median and sc >= 40:
                    found.append((sc / median, h, m))
        found.sort(key=lambda x: x[0], reverse=True)
        top = []
        for ratio, h, m in found[:8]:
            iid = f"res:{m['id']}"
            if iid in self.st["items"]:
                continue
            cap = m["caption"].strip()
            if h.lower() in {x.lower() for x in self.cfg.get("sprachvorbilder", [])}:
                continue
            if not (WTAL.search(cap) or WTAL.search(h)):
                continue
            img = m.get("media_url") if m.get("media_type") in ("IMAGE", "CAROUSEL_ALBUM") else None
            self.st["items"][iid] = {"id": iid, "source": f"@{h}", "handle": h, "kind": "resonanz",
                                     "image": img, "image_ok": sources.photo_credit(h) if img else None,
                                     "link": m.get("permalink", ""),
                                     "title": cap.split(chr(10))[0][:140], "summary": cap[:1200],
                                     "published": (m.get("timestamp") or "").replace("+0000", "+00:00"),
                                     "resonanz": round(ratio, 1)}
            self.st["seen"][iid] = self.ts()
            self.st["stories"][f"res-{m['id']}"] = {"title": cap.split(chr(10))[0][:140],
                                                    "score": 7, "items": [iid], "first": self.ts(), "last": self.ts(),
                                                    "breaking": False, "rubric": "resonanz"}
            top.append(f"@{h} ({ratio:.1f}×): {cap.split(chr(10))[0][:90]}")
        if top:
            self.st["resonanz_top"] = (top + self.st.get("resonanz_top", []))[:15]
            self.log(f"resonanz: {len(top)} Themen, die in Wuppertal gerade gut ankommen")

    def snapshot_models(self):
        """Alle 6 Stunden: Likes/Kommentare der frischen Vorbild-Posts mitschreiben – daraus wird die Dynamik."""
        if self.graph is None or getattr(self.graph, "ig_login", False):
            return
        if self.ts() - self.st["done"].get("vb_snap_ts", 0) < 6 * 3600:
            return
        self.st["done"]["vb_snap_ts"] = self.ts()
        hist = self.st.setdefault("vb_hist", {})
        for h in self.cfg.get("vorbilder", []):
            d = self.graph.business_discovery(h, limit=12)
            for m in (d.get("media") or {}).get("data", []):
                hist.setdefault(m["id"], []).append([int(self.ts()), vorbild.score(m)])
        cut = self.ts() - 5 * 86400
        self.st["vb_hist"] = {k: v[-20:] for k, v in hist.items() if v[0][0] > cut or len(v) > 1 and v[-1][0] > cut}

    def study_models(self, force=False):
        """Alle 3 Tage: Vorbild-Accounts gründlich studieren – alle erreichbaren Posts, Zahlen, Themen, Captions, Timing."""
        if self.graph is None or getattr(self.graph, "ig_login", False):
            return
        if not force and self.st.get("vorbild_v") == 2 and self.ts() - self.st["done"].get("vorbild_ts", 0) < 3 * 86400:
            return
        self.st["done"]["vorbild_ts"] = self.ts()
        notes, fazit = [], []
        for h in self.cfg.get("vorbilder", []):
            if hasattr(self.graph, "_req"):
                info, media = vorbild.fetch_all(self.graph, h, 150)
            else:
                d = self.graph.business_discovery(h, limit=40)
                media = (d.get("media") or {}).get("data", [])
            media = [m for m in media if m.get("caption")]
            if len(media) < 6:
                continue
            st = vorbild.stats(media, self.tz, self.st.get("vb_hist"))
            r = self.brain.study(h, st, vorbild.table(media, self.tz))
            parts = [f"@{h} ({len(media)} Posts ausgewertet):"]
            for k, label in (("themen", "Themen nach Erfolg"), ("namen", "NAMEN (so sagt man hier)"),
                             ("zielgruppe", "Zielgruppe & Interessen"), ("captions", "Captions"), ("formate_timing", "Formate & Timing"),
                             ("fragen", "Fragen"), ("luecken", "Freie Themen für uns"), ("fuer_uns", "Übernehmen als Muster"),
                             ("nicht_nachmachen", "Nicht nachmachen")):
                if r.get(k):
                    parts.append(f"- {label}: " + "; ".join(str(x) for x in r[k][:7]))
            notes.append("\n".join(parts))
            if r.get("kurzfazit"):
                fazit.append(f"@{h} ({len(media)} Posts): {r['kurzfazit']}")
        if notes:
            first = self.st.get("vorbild_v") != 2
            if self.st.get("resonanz_top"):
                notes.append("Was in Wuppertal gerade bei anderen Accounts auffällig gut ankommt:\n- " +
                             "\n- ".join(self.st["resonanz_top"][:10]))
            self.st["vorbild"] = "\n\n".join(notes)[:5000]
            self.st["vorbild_fazit"] = "\n\n".join(fazit)
            self.st["vorbild_v"] = 2
            self.brain.rules += "\n\nVORBILD-STUDIE\n" + self.st["vorbild"]
            if first or force:
                self.tg.say("👀 Vorbild-Analyse fertig.\n\n" + self.st["vorbild_fazit"][:1500] +
                            "\n\nDie Details stecken jetzt im Regelheft. Alle 3 Tage neu, „vorbild“ zeigt dir den Stand.")

    def check_repost_comments(self):
        """Schreibt die Person unter unseren Post „bitte raus“, kommt er raus – auch ohne DM-Zugriff."""
        if self.graph is None:
            return
        for h, rep in list(self.st.get("reposts", {}).items()):
            if self.ts() - rep["ts"] > 30 * 86400:
                self.st["reposts"].pop(h, None)
                continue
            try:
                got = self.graph.comments(rep["ig"])
            except Exception:      # noqa: BLE001 – Post schon gelöscht
                self.st["reposts"].pop(h, None)
                continue
            for c in got:
                if (c.get("username") or "").lower() == h and self.RAUS.search(c.get("text") or ""):
                    self.take_down(None, h, rep)
                    break

    def take_down(self, frm, handle, rep):
        """Jemand will sein #meinwuppertal-Foto nicht bei uns: sofort raus, freundlich antworten, merken."""
        link = ""
        try:
            link = self.graph.permalink(rep["ig"])
        except Exception:      # noqa: BLE001
            pass
        try:
            self.graph.delete_media(rep["ig"])
            done = True
        except Exception:      # noqa: BLE001 – falls Instagram das Löschen per Schnittstelle nicht erlaubt
            done = False
        self.st["reposts"].pop(handle, None)
        self.st["abgelehnt"][handle] = self.today()
        if frm:
            try:
                self.graph.reply(frm["id"], "Alles klar, sorry! Wir nehmen dein Foto raus und nutzen es nicht mehr.")
            except Exception:      # noqa: BLE001
                pass
        if done:
            self.tg.say(f"@{handle} wollte sein Foto nicht bei uns. Ich habe den Post gelöscht.")
        else:
            self.tg.say(f"@{handle} möchte sein Foto nicht bei uns. Ich darf den Post nicht selbst löschen, "
                        f"bitte nimm ihn raus (Post öffnen → ··· → Löschen):\n{link}")

    def dm_submission(self, frm, handle, url, text):
        """Jemand schickt uns ein Foto per DM: bewerten, bei starkem Bild nach dem Okay fragen
        (die Person hat zuerst geschrieben, also dürfen wir antworten)."""
        r = self.judge(f"dm:{handle}:{url[-40:]}", url, {"handle": handle, "caption": text}, "community")
        p = self.cfg["photos"]
        if r.get("score", 0) >= p["community_min"] - 0.5 and not r.get("ad") and not r.get("people"):
            self.st["anfragen"][handle] = {"tag": True, "image": url, "text": text[:300], "ts": self.ts(), "rating": r}
            self.graph.reply(frm["id"], f"Danke dir, richtig schönes Foto! Dürfen wir es mit Nennung (@{handle}) "
                                        "bei uns zeigen? Antworte einfach mit „ja“.")
        else:
            self.graph.reply(frm["id"], "Danke dir fürs Schicken! Wir schauen es uns an.")

    def push_update(self, handle, req, url):
        """Bild ist da: als Story-Update zur Geschichte posten (mit sichtbarem Credit). Läuft die Meldung noch nicht,
        wird das Bild direkt eingebaut."""
        import io
        r = self.http.get(url, timeout=60)
        r.raise_for_status()
        photo = Image.open(io.BytesIO(r.content)).convert("RGB")
        q = next((x for x in self.st["queue"] if x["id"] == req.get("qid")), None)
        pkg = (q or {}).get("pkg") or {"rubric": "news", "hook": ["update."], "schild": ""}
        credit = f"bildquelle: @{handle}"
        upd = {**pkg, "schild": credit[:22]}
        img = render.story(upd, photo, seed=handle)
        url_st = self.store.media(f"{int(self.ts())}-upd-{handle}.jpg", render.jpeg(img))
        self.st["queue"].append({"id": f"upd-{handle}-{int(self.ts())}", "mode": "update", "kind": "story",
                                 "status": "ready", "due": self.ts(), "media": [url_st], "priority": True,
                                 "created": self.ts(), "pkg": upd, "caption": ""})
        self.st["anfragen"].pop(handle, None)

    def produce_damals(self, q, pkg, mat):
        """damals/heute: historisches Foto (Public Domain) oben, derselbe Ort heute unten."""
        old_img, old_credit = mat.get("_bild"), mat.get("_credit")
        if old_img is None:
            q["status"] = "dropped"
            return
        new_img, new_credit, page = commons.find_photo(pkg.get("heute_query") or "", set(self.st["used_photos"]), self.http)
        if page:
            self.st["used_photos"].append(page)
        imgs = render.damals(pkg, old_img, new_img)
        imgs += [render.follow(pkg, s, more=i < len(pkg.get("slides", [])) - 1)
                 for i, s in enumerate(pkg.get("slides", [])[:4])]
        if not self.qa_gate(q, imgs, pkg):
            return
        q["media"] = [self.store.media(f"{int(self.ts())}-{q['id']}-{n}.jpg", render.jpeg(im)) for n, im in enumerate(imgs)]
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(imgs[0], 85)
        credit = " · ".join(c for c in (old_credit, new_credit) if c)
        q["caption"] = self.caption(pkg, credit)
        # Bildauswahl braucht ein Auge: Vorschau, ohne Antwort geht es nach 2 Stunden raus
        q.update(status="waiting", on_timeout="post", timeout=self.ts() + 2 * 3600)
        if getattr(self, "_video", {}).get(q["id"]):
            self.tg.video(self._video[q["id"]], "Reel" if q.get("kind") == "reel" else "Erste Kachel als Animation")
        q["tg"] = self.tg.preview(self._cover[q["id"]], "damals/heute – passen die bilder zusammen?\n\n"
                                  + q["caption"][:700], q["id"])

    def render_reel(self, q, photo=None):
        from .design.reel import render_reel
        photos = [photo] if photo else []
        if not photos and (q.get("pkg", {}).get("photo_queries") or q.get("pkg", {}).get("photo_query")):
            p, _, page = commons.find_photo(q["pkg"].get("photo_queries") or q["pkg"]["photo_query"], set(), self.http)
            photos = [p] if p else []
        pkg = dict(q["pkg"])
        trains, credits = [], []
        for tr in pkg.get("reel") or []:
            tr = dict(tr)
            if tr.get("bild"):
                img, cred, page = commons.find_photo(tr["bild"], set(self.st["used_photos"]), self.http)
                if img is not None:
                    tr["_img"], tr["_credit"] = img, cred
                    self.st["used_photos"].append(page)
                    credits.append(cred)
            trains.append(tr)
        pkg["reel"] = trains
        music = None
        mdir = self.root / "assets" / "music"
        if mdir.exists():
            tracks = sorted(x for x in mdir.iterdir() if x.suffix.lower() in (".mp3", ".m4a", ".wav", ".ogg", ".aac"))
            if tracks:
                music = str(random.Random(q["id"]).choice(tracks))
        qa = {}
        path, cover_img, dur = render_reel(pkg, photos, music=music, qa=qa)
        if not self.qa_gate(q, qa.get("frames") or [], pkg, problems=qa.get("problems"), kind="reel"):
            if path:
                Path(path).unlink(missing_ok=True)
            return
        if credits:
            extra = "\n".join(dict.fromkeys(c for c in credits if c and c not in (q.get("caption") or "")))
            if extra:
                q["caption"] = (q.get("caption") or "").rstrip() + "\n\n" + extra
        stamp = int(self.ts())
        q["media"] = [self.store.media(f"{stamp}-{q['id']}.mp4", Path(path).read_bytes())]
        q["cover"] = self.store.media(f"{stamp}-{q['id']}-cover.jpg", render.jpeg(cover_img))
        Path(path).unlink(missing_ok=True)
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(cover_img, 85)
        if q.get("base"):
            q["status"] = "ready"
        else:
            self.decide(q, q["pkg"], q.get("credit"))

    def produce_submission(self, q):
        import io
        if "tag" in q["idea"]:
            t = q["idea"]["tag"]
            r = self.http.get(t["image"], timeout=60)
            r.raise_for_status()
            meta, raw = {"insta": t["user"], "text": t.get("text"), "consent": True,
                         "name": ("@" + t["user"]) if t.get("user") else (t.get("via") or "")}, r.content
        else:
            meta = self.store.read_json(f"einreichen/fotos/{q['idea']['submission']}", {})
            raw = self.store.get(f"einreichen/fotos/{meta.get('file', '')}")
        if not raw or not meta.get("consent"):
            q["status"] = "dropped"
            return
        if "tag" not in q["idea"]:
            r = self.brain.rate_photo(raw, {"handle": meta.get("insta"), "caption": meta.get("text")}, "community")
            if r.get("score", 0) < self.cfg["photos"]["community_min"] - 1.5 or r.get("ad") or r.get("people"):
                q["status"] = "dropped"
                self.log(f"einreichung verworfen ({r.get('score')}/10): {r.get('why', '')}")
                return
            q["idea"]["tag"] = {"rating": r, "user": meta.get("insta"), "image": None}
        handle = (meta.get("insta") or "").lstrip("@")
        if not handle:
            q["status"] = "dropped"           # ohne Fotografen kein fremdes Foto
            self.log(f"foto {q['id']}: Fotograf unbekannt – nicht gepostet")
            return
        img = render.community(Image.open(io.BytesIO(raw)), meta.get("name", ""))
        q["photo_url"] = self.store.media(f"{int(self.ts())}-{q['id']}-foto.jpg", raw)
        pkg = self.brain.write("rubrik", {"typ": "community-foto", "ort": meta.get("ort"), "text": meta.get("text"),
                                          "hinweis": "Nur Caption schreiben: 2–3 Zeilen über Ort/Stimmung, nichts über "
                                                     "Personen behaupten. Frage nur, wenn sie sich anbietet. Den "
                                                     "Bildnachweis und Quellen setzt die Engine selbst – schreib "
                                                     "nichts dazu in die Caption."})
        credit = f"foto: @{handle}"
        pkg.update(rubric="photo", hook=[], slides=[], reel=[], sources=[])
        q["pkg"] = pkg
        q["media"] = [self.store.media(f"{int(self.ts())}-{q['id']}.jpg", render.jpeg(img))]
        self._cover = getattr(self, "_cover", {})
        self._cover[q["id"]] = render.jpeg(img, 85)
        tag = q["idea"].get("tag") or {}
        if handle:
            q["tag_user"] = handle          # @-Nennung in der Caption + Markierung im Bild → Instagram benachrichtigt
        q["caption"] = self.caption(pkg, credit)
        rating = (q["idea"].get("tag") or {}).get("rating") or {}
        auto = self.cfg["photos"].get("autopost_min")
        strong = bool(auto) and rating.get("score", 0) >= auto
        q.update(status="waiting", timeout=self.ts() + 3 * 3600, on_timeout="post" if strong else "drop")
        note = (f"bildredaktion: {rating.get('score')}/10 – {rating.get('why', '')}\n" if rating else "")
        if getattr(self, "_video", {}).get(q["id"]):
            self.tg.video(self._video[q["id"]], "Reel" if q.get("kind") == "reel" else "Erste Kachel als Animation")
        q["tg"] = self.tg.preview(self._cover[q["id"]], f"community-foto – posten?\n{note}"
                                  f"{'ohne antwort geht es in 3 h raus.' if strong else 'ohne antwort wird es nicht gepostet.'}"
                                  f"\n\n{q['caption'][:600]}", q["id"])

    def decide(self, q, pkg, credit):
        """Freigabe-Logik: rot → nur mit deinem Tipp. Nachrichten → Vorschau, nach Ablauf automatisch.
        Alles andere → läuft allein."""
        q["caption"] = self.caption(pkg, credit)
        if q.get("vorrat") and not q.get("abgerufen"):
            q["status"] = "vorrat"          # liegt fertig auf Halde, Vorschau erst wenn er dran ist
            return
        news_like = pkg.get("public_interest") and q["kind"] in ("feed", "reel") and self.graph is not None
        tage = self.k.get("freigabe_tage", 4)
        review_until = self.st.setdefault("freigabe_bis", self.ts() + tage * 86400) if tage else 0
        probe = q["kind"] in ("feed", "reel") and self.graph is not None and self.ts() < review_until
        if pkg.get("risk") == "rot":
            q.update(status="waiting", on_timeout="drop", timeout=self.ts() + 3 * 3600)
            why = pkg.get("risk_reason") or ""
            head = ("🤔 Hier bin ich mir unsicher. „Passt“ = geht raus, „Weg damit“ = verworfen. Oder antworte mit "
                    "Kritik, dann mache ich ihn neu.\nWarum: " + why) if why.startswith("Die Endkontrolle") else \
                "⚠️ Heikles Thema. Geht nur raus, wenn du „passt“ drückst.\nWarum heikel: " + why
        elif probe:
            # Probephase: Jeder Post braucht dein OK (ohne Antwort wird nichts gepostet)
            q.update(status="waiting", on_timeout="drop", timeout=self.ts() + 8 * 3600)
            head = "Neuer Post. „Passt“ = geht raus, „Weg damit“ = verworfen, oder antworte mit Änderungen."
        elif news_like:
            q.update(status="waiting", on_timeout="post", timeout=self.ts() + self.k["approval_timeout_min"] * 60)
            head = (f"Neue Meldung. Ohne Antwort geht sie in {self.k['approval_timeout_min']} Minuten raus. "
                    f"„Weg damit“ stoppt sie, eine Antwort mit Änderungen baut sie neu.")
        else:
            q["status"] = "ready"
            return
        src = "\n".join(f"· {x.get('name')}: {x.get('url', '')}" if isinstance(x, dict) else f"· {x}"
                        for x in pkg.get("sources", [])[:4])
        if getattr(self, "_video", {}).get(q["id"]):
            self.tg.video(self._video[q["id"]], "Reel" if q.get("kind") == "reel" else "Erste Kachel als Animation")
        q["tg"] = self.tg.preview(self._cover[q["id"]], f"{head}\n\n{q['caption'][:600]}\n\nQuellen:\n{src}\n\n"
                                  f"Was ändern? Antworte einfach auf diese Nachricht.", q["id"])
        rest = getattr(self, "_slides", {}).get(q["id"])
        if rest and self.tg.live and self.tg.chat:
            try:
                q["tg_extra"] = self.tg.album(rest, "Die weiteren Slides") or []
            except Exception:
                pass

    URL = re.compile(r"(https?://\S+|www\.\S+|\b[\w-]+\.(?:de|com|net|org)/\S*)", re.I)

    def caption(self, pkg, credit, label=False):
        body = re.sub(r"[ \t]+\n", "\n", self.URL.sub("", pkg.get("caption", ""))).strip()
        body = "\n".join(l for l in body.split("\n")
                         if not re.search(r"EINTRAGEN|PLATZHALTER|\bTODO\b|^\s*(bild)?quelle:|^\s*foto:", l, re.I))
        parts = [body.strip()]
        via = [re.sub(r"\s*\((web|rss|instagram|presse|website)\)", "", s["name"] if isinstance(s, dict) else str(s),
                      flags=re.I).strip() for s in pkg.get("sources", [])
               if (s.get("name") if isinstance(s, dict) else s)]
        if via:
            parts.append("quelle: " + ", ".join(dict.fromkeys(via)))
        if credit:
            parts.append(credit)
        tags = list(dict.fromkeys(self.cfg["voice"]["always_hashtags"] + pkg.get("hashtags", [])))[:5]
        parts.append(" ".join("#" + t.lstrip("#").replace(" ", "") for t in tags))
        return "\n\n".join(p for p in parts if p)

    def evaluate(self):
        """Alle paar Tage: Was lief, was nicht – nach Format und Uhrzeit. Das Ergebnis steuert die nächsten Texte."""
        window = self.ts() - 2 * self.k["learn_after_days"] * 86400
        by, hours = {}, {}
        for p in self.st["posted"]:
            s = self.st["stats"].get(p.get("ig") or "", {})
            if p["ts"] < window or not s:
                continue
            v = s.get("total_interactions") or 0
            by.setdefault(p.get("mode") or "?", []).append(v)
            hours.setdefault(datetime.fromtimestamp(p["ts"], self.tz).hour, []).append(v)
        if not by:
            return
        avg = lambda d: sorted(((sum(v) / len(v), k) for k, v in d.items()), reverse=True)   # noqa: E731
        fm, hr = avg(by), avg(hours)
        self.st["kurs"] = ("Aktueller Kurs (Auswertung der letzten Tage, Interaktionen im Schnitt): stark: " +
                           ", ".join(f"{k} {int(a)}" for a, k in fm[:3]) + "; schwach: " +
                           ", ".join(f"{k} {int(a)}" for a, k in fm[-2:]) +
                           ". Mehr von dem, was stark läuft – aber das Programm bleibt gemischt wie ein gutes Radio.")
        self.tg.say("📊 Auswertung der letzten Tage\nLief gut: " + ", ".join(f"{k} ({int(a)})" for a, k in fm[:3]) +
                    "\nLief schwächer: " + ", ".join(f"{k} ({int(a)})" for a, k in fm[-2:]) +
                    "\nBeste Uhrzeit: " + ", ".join(f"{h} Uhr ({int(a)})" for a, h in hr[:2]) +
                    "\n(Zahl in Klammern = Interaktionen im Schnitt.) Danach richte ich die nächsten Tage aus.")

    def learned_note(self):
        gelernt = lernen.lernstand_text(self.st.get("lernbuch") or {})
        if gelernt:
            gelernt = "GELERNT AUS UNSEREN ZAHLEN (danach richten, aber weiter Neues ausprobieren):\n" + gelernt
        if self.st.get("kurs"):
            return "\n".join(x for x in (self.st["kurs"], gelernt) if x)
        if gelernt:
            return gelernt
        by = {}
        for p in self.st["posted"][-120:]:
            s = self.st["stats"].get(p.get("ig", ""), {})
            if s:
                by.setdefault(p.get("rubric", "?"), []).append(s.get("total_interactions") or 0)
        ranked = sorted(((sum(v) / len(v), k) for k, v in by.items() if len(v) >= 3), reverse=True)
        return ("Was bei uns zuletzt am besten lief (Interaktionen im Schnitt): " +
                ", ".join(f"{k} {int(a)}" for a, k in ranked[:5])) if ranked else ""

    # ── 4. Posten ───────────────────────────────────────────
    def publish_due(self):
        now = self.ts()
        for q in [x for x in self.st["queue"] if x["status"] in ("waiting", "ready", "new") and x.get("story")]:
            if not self.gilt_noch(q["story"], puffer_min=20):
                q["status"] = "dropped"
                self.tg.mark(q.get("tg"), "Nicht mehr aktuell, nicht gepostet")
                self.log(f"abgelaufen: {q['id']} gilt nicht mehr")
        for q in [x for x in self.st["queue"] if x["status"] == "waiting"]:
            if now >= q.get("timeout", now + 1):
                if q.get("on_timeout") == "post":
                    q.update(status="ready", label=True)
                    self.tg.mark(q.get("tg"), "Ohne Antwort von dir gepostet")
                else:
                    q["status"] = "dropped"
                    self.tg.mark(q.get("tg"), "Abgelaufen, nicht gepostet")
        for _ in range(2):            # zweiter Durchgang: Stories, die beim Posten gerade entstanden sind
            self._publish_pass(now)

    def _publish_pass(self, now):
        ready = sorted([x for x in self.st["queue"] if x["status"] == "ready" and x["due"] <= now],
                       key=lambda x: (not x.get("priority"), x["due"]))
        slots = sorted(self.k["slots"])
        for q in ready:
            if q["kind"] in ("feed", "reel") and not q.get("priority") and not q.get("sofort") \
                    and self.now() < self.at(slots[0]) and len(slots) > 1:
                # über Nacht Liegengebliebenes nicht um 6 Uhr raushauen – der Morgen gehört dem schönen Einstieg
                q["due"] = self.at(slots[1]).timestamp()
                continue
            if q["kind"] in ("feed", "reel") and not q.get("priority"):
                today = self.feed_today()
                # Obergrenze zählt nur Feed-Posts (das Reel des Tages hat seinen eigenen Platz)
                if q["kind"] == "feed" and sum(p["kind"] == "feed" for p in today) >= self.k["max_feed_per_day"] \
                        and not self.drängt(q):
                    if q.get("story") and not q.get("evergreen") and now - q.get("created", now) > 14 * 3600:
                        q["status"] = "dropped"       # Nachricht von gestern nicht als neu nachschieben
                        self.tg.mark(q.get("tg"), "Tagesgrenze erreicht, inzwischen zu alt – nicht gepostet")
                        self.log(f"tagesgrenze: {q['id']} zu alt geworden, entfällt")
                    continue
                # Abstand gilt auch für „sofort“ – außer es drängt wirklich (11.12.: zwei Posts 10 Min auseinander,
                # Reichweite 26 und 16 statt 100–150)
                if today and now - today[-1]["ts"] < self.k["min_gap_min"] * 60 and not self.drängt(q):
                    continue
            self.step(f"veröffentlichen {q['id']}", self.publish_one, q)

    @staticmethod
    def _cap_key(text):
        return re.sub(r"\W+", "", (text or "").lower())[:120]

    def already_online(self, q):
        """Steht dieser Post schon im Profil? Prüft das eigene Gedächtnis UND die letzten Posts auf Instagram."""
        if any(p.get("qid") == q["id"] for p in self.st.get("posted", [])):
            return "laut Gedächtnis schon gepostet"
        if self.graph is None or q["kind"] == "story":
            return None
        key = self._cap_key(q.get("caption"))
        if len(key) < 20:
            return None
        if getattr(self, "_own_caps", None) is None:
            try:
                self._own_caps = [(("reel" if m.get("media_product_type") == "REELS" else "feed"),
                                   self._cap_key(m.get("caption"))) for m in self.graph.own_media(limit=25)]
            except Exception as e:      # noqa: BLE001
                self.log(f"doppelpost-prüfung: eigene Posts nicht lesbar ({str(e)[:60]}) – sicherheitshalber nicht posten")
                return "Abgleich mit Instagram nicht möglich"
        art = "reel" if q["kind"] == "reel" else "feed"     # Reel-Fassung eines Karussells darf dieselbe Caption haben
        if any(k == art and c and c[:80] == key[:80] for k, c in self._own_caps):
            return "gleiche Caption ist schon online"
        return None

    def publish_one(self, q):
        if q["kind"] == "reel" and not self.cfg.get("reels_aktiv", False) and not q.get("chef"):
            q["status"] = "dropped"          # Reels sind aus (30.12.) – auch nichts, was noch in der Schlange lag
            self.log(f"reel {q['id']} nicht gepostet: Reels sind ausgeschaltet")
            return
        if not q.get("chef") and not q.get("remake_of") and not q.get("base") and q["kind"] in ("feed", "reel"):
            hart = self.dublette(q, tage=4, nur_hart=True)
            if hart:
                q["status"] = "dropped"
                self.tg.mark(q.get("tg"), f"Nicht gepostet: lief schon als „{hart[0][:60]}“")
                self.log(f"dublette vor dem Posten: {q['id']} ≈ „{hart[0][:70]}“ – fällt weg")
                return
        dup = self.already_online(q)
        if dup:
            if dup == "Abgleich mit Instagram nicht möglich":
                return                      # nächster Takt versucht es wieder
            q["status"] = "published"
            self.log(f"nicht doppelt gepostet ({dup}): {q['id']}")
            return
        caption = q["caption"]          # nie einen „mit KI erstellt“-Zusatz anhängen
        if hasattr(self.store, "flush_media"):
            self.store.flush_media()          # Dateien müssen öffentlich sein, bevor Instagram/Telegram sie abholt
        if self.graph is None:                # Übergabe-Modus: du postest selbst
            self.tg.handover(q["media"], q["kind"], q["caption"])
            ig = None
        elif q["kind"] == "story":
            ig = self.graph.story(image_url=q["media"][0])
        elif q["kind"] == "reel":
            ig = self.graph.reel(q["media"][0], caption, q.get("cover"))
        elif len(q["media"]) > 1:
            ig = self.graph.carousel(q["media"], caption)
        else:
            ig = self.graph.image(q["media"][0], caption, tag_user=q.get("tag_user", "")) if q.get("tag_user") \
                else self.graph.image(q["media"][0], caption)
        q.update(status="published", ig=ig)
        if getattr(self, "_own_caps", None) is not None:
            self._own_caps.append(("reel" if q["kind"] == "reel" else "feed", self._cap_key(caption)))
        if q.get("tag_user") and ig:
            self.st.setdefault("reposts", {})[q["tag_user"].lower()] = {"ig": ig, "ts": self.ts()}
        pkg = q.get("pkg", {})
        self.st["posted"].append({"qid": q["id"], "ig": ig, "ts": self.ts(), "day": self.today(), "kind": q["kind"],
                                  "mode": q["mode"], "rubric": pkg.get("rubric"), "hook": pkg.get("hook", []),
                                  "reel_ok": bool(pkg.get("reel")), "label": bool(q.get("label")),
                                  "reel_bilder": sum(1 for t in (pkg.get("reel") or []) if t.get("bild")) >= 2,
                                  "farbe": pkg.get("farbe"), "hauptfarbe": pkg.get("hauptfarbe"), "kat": q.get("kat"),
                                  "evergreen": bool(q.get("evergreen")), "thema": self.thema_von(q, pkg)[:300],
                                  "fp_titel": self._fp_text(q, pkg)[0][:300], "fp_text": self._fp_text(q, pkg)[1][:900],
                                  "merkmale": lernen.merkmale({"kat": q.get("kat"), "hook": pkg.get("hook")}, pkg,
                                                              self.now().hour),
                                  "wetter": self.wetter_stufe(q.get("story")) if q.get("story") else None,
                                  "schluss": ([z for z in str(pkg.get("caption") or "").strip().splitlines() if z.strip()]
                                              or [""])[-1][-140:]})
        if q.get("story"):
            self.st["stories"][q["story"]]["posted"] = True
        self.log(f"gepostet {q['kind']} {q['mode']}: {' '.join(pkg.get('hook', []))}")
        self.save_state(push=True)          # sofort sichern: ein Absturz danach darf nie zu einem zweiten Post führen
        if ig is None:
            return self._story_after(q, pkg)
        link = ""
        try:
            link = self.graph.permalink(ig)
        except Exception:
            pass
        self.tg.say((f"Ist online: {' '.join(pkg.get('hook', [])) or q['mode']}\n{link}\n\n"
                     f"Für die Story: Post öffnen → Papierflieger ✈️ → „Zu deiner Story hinzufügen“.").strip())
        self._story_after(q, pkg)

    def _story_after(self, q, pkg):
        # Automatische Story-Bilder sind abgeschaltet: Instagram erlaubt Programmen nicht, einen Feed-Post (antippbar)
        # in die Story zu teilen – ein loses Kachelbild in der Story bringt nichts.
        if not self.cfg.get("auto_story", False):
            return
        if q["kind"] == "feed" and q["mode"] in ("meldung", "nachdreh", "warum") and pkg.get("hook"):
            st_img = render.story(pkg, None, seed=q["id"])
            url = self.store.media(f"{int(self.ts())}-{q['id']}-story.jpg", render.jpeg(st_img))
            self.st["queue"].append({"id": q["id"] + "-s", "mode": "story", "kind": "story", "status": "ready",
                                     "due": self.ts(), "media": [url], "priority": True, "created": self.ts(),
                                     "pkg": pkg, "caption": ""})

    # ── 5. Tagesaufgaben ────────────────────────────────────
    def daily(self):
        now = self.now()
        if self.graph is not None and getattr(self.graph, "ig_login", False) and \
                self.ts() - self.st["done"].get("token_refreshed", 0) > 7 * 86400:
            got = self.graph.refresh_token()
            if got:
                self.st["ig_token"], self.st["ig_token_from"] = got[0], _fp(self.s.IG_TOKEN)
                self.st["done"]["token_refreshed"] = self.ts()
        if self.graph is not None and not getattr(self.graph, "ig_login", False) and now.hour >= 7 and \
                self.ts() - self.st["done"].get("entdeckt_ts", 0) > 2 * 86400:
            self.st["done"]["entdeckt_ts"] = self.ts()
            self.step("entdecken", self.discover_accounts)
        if self.k["learn_after_days"] and self.st["posted"] and \
                self.ts() - self.st["done"].get("kurs_ts", self.st["posted"][0]["ts"]) > self.k["learn_after_days"] * 86400:
            self.st["done"]["kurs_ts"] = self.ts()
            self.step("auswertung", self.evaluate)
            self.step("regelheft", self.consolidate, True)
        if self.graph is not None and not getattr(self.graph, "ig_login", False) and now.hour >= 6 and self.once("radar"):
            extra = [h for h, _ in sorted(self.st["entdeckt"].items(), key=lambda x: -x[1].get("followers", 0))[:15]]
            nie = {h.lower() for h in self.cfg.get("sprachvorbilder", [])}
            handles = [h for h in list(self.cfg["radar"]) + extra if h.lower() not in nie]
            hits, accounts, errs = radar.scan(self.graph, handles)
            self.st["radar"], self.st["accounts"] = hits, accounts
        if self.graph is not None and now.hour >= 22 and self.once("insights"):
            self.insights()
        if now >= self.at(self.k["report_at"]) and self.once("bericht"):
            self.tg.say(self.report())
            self.st["followers"][self.today()] = self.st.get("_followers_now")
        if now.weekday() == 6 and now >= self.at(self.k["report_at"]) and self.once("woche"):
            self.weekly()
            self.step("lernrunde", self.lernrunde)

    def insights(self):
        cutoff = self.ts() - 14 * 86400
        for p in [p for p in self.st["posted"] if p["ts"] >= cutoff and p["kind"] != "story" and p.get("ig")
                  and not p.get("geloescht")]:
            try:
                self.st["stats"][p["ig"]] = self.graph.insights(p["ig"], "REELS" if p["kind"] == "reel" else "FEED")
            except Exception as e:      # noqa: BLE001
                self.log(f"insights {p['ig']}: {str(e)[:80]}")
        self.step("lernen", self.lernen)

    def lernen(self):
        """Lernbuch neu rechnen: welche Merkmale liegen über/unter unserem Schnitt?"""
        for p in self.st["posted"]:
            if not p.get("merkmale") and p.get("kind") in ("feed", "reel"):
                stunde = datetime.fromtimestamp(p.get("ts", 0), self.tz).hour if p.get("ts") else 12
                p["merkmale"] = lernen.merkmale(p, {"hook": p.get("hook"), "rubric": p.get("rubric"),
                                                    "hauptfarbe": p.get("hauptfarbe")}, stunde)
        buch = lernen.auswerten(self.st["posted"][-300:], self.st["stats"])
        self.st["lernbuch"] = buch
        txt = lernen.lernstand_text(buch, 4)
        self.log(f"lernen: {buch.get('n')} Posts ausgewertet" + (f" – {txt.replace(chr(10), '; ')}" if txt else ""))

    def gelernt_bonus(self, kat=None, art=None) -> float:
        buch = self.st.get("lernbuch") or {}
        return lernen.bonus(buch, "kat", kat or "") if kat else 0.0

    def report(self):
        try:
            acc = self.graph.account_stats() if self.graph else {}
        except Exception:
            acc = {}
        f_now = acc.get("followers_count")
        self.st["_followers_now"] = f_now
        prev = self.st["followers"].get((self.now() - timedelta(days=1)).date().isoformat())
        delta = f" ({f_now - prev:+d})" if (f_now and prev) else ""
        posts = [p for p in self.st["posted"] if p["day"] == self.today()]
        lines = [f"Tagesbericht. Follower: {f_now or '?'}{delta}", ""]
        for p in posts:
            s = self.st["stats"].get(p["ig"], {})
            lines.append(f"• {p.get('rubric') or p['mode']} ({p['kind']}): {' '.join(p['hook'])[:40]}"
                         + (f" – {s.get('total_interactions')} Interaktionen" if s else ""))
        nie = {x.lower() for x in self.cfg.get("sprachvorbilder", [])}
        heiss = [h for h in self.st["radar"] if h["handle"].lower() not in nie][:4]
        if heiss:
            def kurz(t, n=110):
                t = " ".join(t.split())
                return t if len(t) <= n else t[:n].rsplit(" ", 1)[0] + " …"
            lines += ["", "Läuft gerade gut bei anderen Wuppertal-Accounts:"]
            lines += [f"· @{h['handle']} ({h['x']}× so gut wie sonst): {kurz(h['text'])}" for h in heiss]
        qa = self.st.get("qa", {})
        ok, neu, weg = (qa.get(f"{self.today()}:{k}", 0) for k in ("ok", "neu", "weg"))
        if ok or neu or weg:
            lines += ["", f"Bildkontrolle: {ok} direkt gut, {neu}× neu gemacht, {weg} verworfen."]
        down = self.st["done"].get(f"{self.today()}:quellfehler") or []
        now_down = {e.split(":")[0].strip() for e in (self.st["done"].get("source_errors") or [])}
        if now_down:
            lines += ["", "Gerade nicht erreichbar: " + ", ".join(sorted(now_down)) + "."]
        elif down:
            lines += ["", "Zeitweise nicht erreichbar, inzwischen wieder da: " + ", ".join(down) + "."]
        return "\n".join(lines)

    def weekly(self):
        week = self.now().strftime("%G-W%V")
        posts = [p for p in self.st["posted"] if self.ts() - p["ts"] < 7 * 86400 and p["kind"] != "story"]
        rows = []
        for p in posts:
            s = self.st["stats"].get(p["ig"], {})
            rows.append(f"| {p['day']} | {p['kind']} | {p.get('rubric') or p['mode']} | {' '.join(p['hook'])[:40]} | "
                        f"{s.get('reach', '')} | {s.get('total_interactions', '')} |")
        md = (f"# Woche {week}\n\nFollower: {self.st.get('_followers_now')}\n\n| Tag | Format | Rubrik | Hook | "
              f"Reichweite | Interaktionen |\n|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n")
        out = self.root / "reports" / f"{week}.md"
        out.parent.mkdir(exist_ok=True)
        out.write_text(md, encoding="utf-8")

    def geloeschte_posts(self):
        """Welche unserer Posts der letzten 14 Tage sind nicht mehr im Profil? Die hast du gelöscht – starkes Signal."""
        if self.graph is None:
            return []
        try:
            media = self.graph.own_media(limit=80)
        except Exception as e:      # noqa: BLE001
            self.log(f"gelöscht-check: eigene Posts nicht lesbar ({str(e)[:60]})")
            return []
        online = {m["id"] for m in media}
        ab = self.ts() - 14 * 86400
        if len(media) >= 80:       # Liste abgeschnitten: nur bis zum ältesten gelieferten Post urteilen
            try:
                ab = max(ab, min(datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp() for m in media))
            except (KeyError, ValueError):
                return []
        return [p for p in self.st["posted"] if p.get("ig") and p["ts"] > ab
                and p.get("kind") in ("feed", "reel") and p["ig"] not in online]

    def gelöscht_merken(self):
        """Alle 3 Stunden: Was hast du gelöscht? Das merkt sich die Engine sofort (nicht erst in der Wochenrunde) –
        das Motiv ist dann für Ideenpool, Vorrat und Texter gesperrt. Am 9.12. gelöscht („welcher berg ist bei eis
        tabu?“), am 13.12. kam dasselbe Motiv als „zwei tüten. ein berg.“ wieder, weil die Engine es nie erfahren hat."""
        if self.ts() - self.st.get("geloescht_check", 0) < 3 * 3600:
            return
        self.st["geloescht_check"] = self.ts()
        for p in self.geloeschte_posts():
            if not p.get("geloescht"):
                p["geloescht"] = True
                self.log(f"gelöscht bemerkt: „{' '.join(p.get('hook') or [])}“ – Motiv gesperrt")

    def lernrunde(self):
        """Einmal pro Woche: Die Engine wertet selbst aus, was du gelöscht oder verworfen hast und was gut lief, und
        schlägt dir daraus höchstens drei Regeln vor – annehmen per Knopf, ohne Tippen."""
        weg = self.geloeschte_posts()
        verworfen = [a for a in self.st.get("verworfen", []) if self.ts() - a["ts"] < 7 * 86400]
        woche = [p for p in self.st["posted"] if self.ts() - p["ts"] < 7 * 86400 and p.get("kind") != "story"]
        bewertet = sorted(((self.st["stats"].get(p.get("ig", ""), {}).get("total_interactions") or 0, p) for p in woche),
                          key=lambda x: x[0], reverse=True)
        data = {
            "von_dir_geloescht": [{"hook": " ".join(p.get("hook") or []), "rubrik": p.get("rubric")} for p in weg],
            "von_dir_verworfen": [{"hook": " ".join(a["draft"].get("hook") or []), "grund": a.get("grund", "")[:200]}
                                  for a in verworfen],
            "am_besten": [{"hook": " ".join(p.get("hook") or []), "rubrik": p.get("rubric"), "interaktionen": n}
                          for n, p in bewertet[:3]],
            "am_schwaechsten": [{"hook": " ".join(p.get("hook") or []), "rubrik": p.get("rubric"), "interaktionen": n}
                                for n, p in bewertet[-3:]] if len(bewertet) > 3 else [],
        }
        if not any(data.values()):
            return
        r = self.brain.lernrunde(data) or {}
        bericht, regeln = (r.get("bericht") or "").strip(), [x for x in (r.get("regeln") or []) if x][:3]
        if bericht:
            self.tg.say("📒 Wochenrückblick der Engine\n\n" + bericht[:1500])
        for regel in regeln:
            rid = f"w{int(self.ts())}{random.randint(10, 99)}"
            self.st.setdefault("regelvorschlaege", {})[rid] = regel
            self.tg.ask(f"Regelvorschlag: {regel}", [("✓ übernehmen", "wj"), ("✗ nein", "wn")], rid)

    # ── Aufräumen & Alarm ───────────────────────────────────
    def werkstatt_wache(self):
        """48 Stunden nach einer Werkstatt-Reparatur: Häufen sich Fehler beim Produzieren oder Posten,
        geht es automatisch zurück auf den alten Stand."""
        from .werkstatt import WERKSTATT
        w = self.store.read_json(WERKSTATT, {})
        sha = w.get("sha")
        if not sha or self.ts() - w.get("ts", 0) > 48 * 3600 or self.st["done"].get("rolled") == sha:
            return
        bad = [e for e in self.errors if e.startswith(("produktion", "posten", "veröffentlichen"))]
        key = f"wk_err:{sha}"
        self.st["done"][key] = int(self.st["done"].get(key, 0)) + len(bad)
        if self.st["done"][key] >= 3:
            (self.root / ".rollback").write_text(sha)
            self.st["done"]["rolled"] = sha
            self.tg.say("↩️ Die letzte Werkstatt-Reparatur hat Fehler gemacht. Ich springe auf den alten Stand zurück.")

    TRANSIENT = re.compile(r"request limit|rate limit|timed? ?out|timeout|429|50[0234]|temporar|connection|"
                           r"Max retries|reduce the amount of data", re.I)

    def alarm(self):
        """Der Bot bleibt still: Nur wenn etwas über eine Stunde lang immer wieder scheitert (und nicht bloß ein
        vorübergehendes Limit/Netzproblem ist), bekommst du eine Nachricht. Alles andere steht im Protokoll."""
        streak = self.st.setdefault("fehler_serie", {})
        now_names = set()
        for e in self.errors:
            name = re.sub(r"\s\d{6,}.*$", "", e.split(":", 1)[0]).strip()   # „produktion 1795…“ → „produktion“
            now_names.add(name)
            if self.TRANSIENT.search(e):
                continue
            streak[name] = streak.get(name, 0) + 1
            if streak[name] == 6 and not self.st["done"].get(f"alarm:{self.today()}:{name}"):
                self.st["done"][f"alarm:{self.today()}:{name}"] = 1
                self.tg.say(f"⚠️ „{name}“ klappt seit über einer Stunde nicht. Der Rest läuft normal, ich bin dran.\n"
                            f"(technisch: {e.split(':', 1)[-1].strip()[:120]})")
        for n in list(streak):
            if n not in now_names:
                streak.pop(n)

    def fix_mistaken_ideas(self):
        if not self.st["done"].get("regate_news_2"):
            self.st["done"]["regate_news_2"] = 1        # neue Themenprüfung: abgelehnte Meldungen nochmal ansehen
            for st_ in self.st["stories"].values():
                if (st_.get("gate") or 0) < 7 and not st_.get("queued"):
                    st_.pop("gate", None)
                    st_.pop("gate_log", None)
        if not self.st["done"].get("fix_ideen_2"):
            self.st["done"]["fix_ideen_2"] = 1
            pend = self.pending_post()
            for i in self.st["ideen"]:
                if i["status"] == "offen" and i["text"].lower().startswith(("folgende änderung", "änderung:")):
                    i["status"] = "erledigt"
                    if pend:
                        self.step("überarbeiten", self.revise, {"text": i["text"], "msg": str(pend["tg"])})
        if self.st["done"].get("fix_ideen_1"):
            return
        self.st["done"]["fix_ideen_1"] = 1
        self.st["ideen"] = [i for i in self.st["ideen"] if not i["text"].lower().startswith(("zeige mir den post", "zeig mir den post"))
                            and "Kritik: " != i["text"][-8:]]

    def archive_dropped(self):
        arch = self.st.setdefault("verworfen", [])
        for q in self.st["queue"]:
            if q["status"] == "dropped" and q.get("draft") and not q.get("archiviert"):
                q["archiviert"] = True
                arch.append({"ts": self.ts(), "id": q["id"], "mode": q["mode"], "draft": q["draft"],
                             "grund": q.get("qa_note") or q.get("draft_note") or ""})
        self.st["verworfen"] = arch[-10:]

    def scrap_and_new(self, why=""):
        """Du findest das laufende Thema schlecht: weg damit, als Lehre merken, sofort ein neues Thema."""
        weg = []
        for q in self.st["queue"]:
            if q["status"] in ("new", "waiting", "ready") and not q.get("priority"):
                q["status"] = "dropped"
                q["ersetzt"] = True          # kein automatischer Ersatz mit ähnlichem Thema
                hook = " ".join((q.get("draft") or {}).get("hook") or []) or q.get("mode", "")
                weg.append(hook)
        for h in weg:
            if h:
                self.learn(f"Themen wie „{h[:60]}“ findet der Chef langweilig – solche Themen nicht mehr machen.")
        self.tg.say("Weg damit. Ich nehme ein anderes Thema." if weg else "Ich nehme ein neues Thema.")
        self.post_now(quiet=True)

    def post_now(self, quiet=False):
        """„Jetzt“: bestes fertig geprüftes Thema nehmen (keine Rubrik-Rotation) und noch im selben Takt bauen."""
        n = len(self.st["queue"])
        ok = self.plan_best("jetzt")
        new = self.st["queue"][n:]
        for q in new:
            q.update(slot="jetzt", ersatz=0, sofort=True, chef=True)
        if ok and not new:
            return                      # kam aus dem Vorrat, Vorschau ist schon unterwegs
        if new:
            if not quiet:
                self.tg.say("Mach ich. Die Vorschau kommt in wenigen Minuten.")
        else:
            self.tg.say("Gerade habe ich kein Thema, das gut genug ist. Schick mir eine Idee, dann baue ich daraus sofort einen.")

    def enqueue_pool(self, p):
        if p["rubrik"] in ("kreativ", "debatte"):
            return self.enqueue("frag", idea={"_gepr": True, "thema": p["titel"], "dreh": p["dreh"], "rubrik": "kreativ",
                                              "aufhaenger": p.get("aufhaenger", ""), "bild": p.get("bild", ""),
                                              "fakten": (p.get("quelle") or {}).get("text", "")[:5000],
                                              "letzte_fragen": [" ".join(x.get("hook", [])) for x in self.st["posted"][-30:]
                                                                if x.get("mode") == "frag"]})
        return self.enqueue("rubrik", idea={"_gepr": True, "thema": p["titel"], "dreh": p["dreh"], "rubrik": p["rubrik"],
                                            "fakten": p["quelle"]["text"], "quelle": "Wikipedia",
                                            "hinweis": "Nur Fakten aus 'fakten' verwenden."})

    @staticmethod
    def draft_text(d):
        parts = ["Kachel: " + " ".join(d.get("hook") or [])]
        for i, sl in enumerate(d.get("slides") or [], 2):
            parts.append(f"Slide {i}: {sl.get('head', '')} – {sl.get('body', '')}".strip(" –"))
        for i, tr in enumerate(d.get("reel") or [], 1):
            parts.append(f"Reel {i}: " + (tr.get("head") or "") + " " + " ".join(tr.get("lines") or []) + (tr.get("text") or ""))
        if d.get("caption"):
            parts.append("Caption: " + d["caption"][:700])
        return "\n".join(parts)

    def show_dropped(self, n=1):
        arch = self.st.get("verworfen", [])
        if not arch:
            return self.tg.say("Gerade gibt es keine verworfenen Entwürfe.")
        for a in arch[-n:][::-1]:
            d = a["draft"]
            parts = [f"🗑️ Verworfener Entwurf ({a['mode']}, {datetime.fromtimestamp(a['ts'], self.tz):%d.%m. %H:%M})"]
            if a.get("grund"):
                parts.append(f"Warum: {a['grund'][:400]}")
            parts.append("Kachel: " + " ".join(d.get("hook") or []))
            for i, sl in enumerate(d.get("slides") or [], 2):
                parts.append(f"Slide {i}: {sl.get('head', '')} – {sl.get('body', '')}".strip(" –"))
            for i, tr in enumerate(d.get("reel") or [], 1):
                parts.append(f"Reel {i}: " + (tr.get("head") or "") + " " + " ".join(tr.get("lines") or []) + (tr.get("text") or ""))
            if d.get("caption"):
                parts.append("Caption: " + d["caption"][:800])
            parts.append("\nSoll er doch raus? Antworte auf diese Nachricht mit deiner Kritik, dann baue ich ihn neu.")
            res = self.tg.say("\n\n".join(parts)[:3900])
            if isinstance(res, dict) and res.get("message_id"):
                self.st.setdefault("verworfen_msg", {})[str(res["message_id"])] = a["id"]

    def cleanup(self):
        self.replace_failed_slots()
        self.archive_dropped()
        self.fix_mistaken_ideas()
        cut = self.ts() - 4 * 86400
        self.st["seen"] = {k: v for k, v in self.st["seen"].items() if v > self.ts() - 14 * 86400}
        self.st["items"] = {k: v for k, v in self.st["items"].items() if self.st["seen"].get(k, 0) > cut}
        self.st["stories"] = {k: v for k, v in self.st["stories"].items() if v.get("last", v["first"]) > cut}
        self.st["queue"] = [q for q in self.st["queue"] if q["status"] in ("new", "ready", "waiting", "vorrat")
                            or q.get("created", 0) > cut][-80:]
        for q in self.st["queue"]:
            q.pop("cover_jpeg", None)
        self.st["posted"] = self.st["posted"][-500:]
        self.st["rueckfragen"] = {k: v for k, v in self.st.get("rueckfragen", {}).items() if v["ts"] > self.ts() - 3 * 86400}
        self.st["done"] = {k: v for k, v in self.st["done"].items()
                           if not re.match(r"\d{4}-\d{2}-\d{2}", k) or k[:10] >= (self.now() - timedelta(days=3)).date().isoformat()}
        self.st["used_photos"] = self.st["used_photos"][-300:]
        self.st["anfragen"] = {k: v for k, v in self.st["anfragen"].items() if v["ts"] > self.ts() - 3 * 86400}
        self.st["dm_seen"] = {k: v for k, v in self.st["dm_seen"].items() if v > self.ts() - 7 * 86400}
        self.st["ratings"] = dict(list(self.st["ratings"].items())[-400:])
        self.st["used"] = self.st["used"][-600:]
        if self.once("prune"):
            self.store.prune_media(10)
