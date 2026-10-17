# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Adaptateur console ↔ surface — la LOGIQUE, sans entrée/sortie.

Entrées : le document de la console (/doc?live=1), la vue faders (/doc?faders=1), les événements
décodés de la surface (mcu.decode), les mesures. Sorties : des ÉCRITURES pour la console
(`("set", chemin, valeur)` / `("mute", id, on)`), des COMMANDES de groupe (pages, mode d'encodeur,
partagés par les surfaces d'un même opérateur) et des messages MIDI pour la surface. Le fil de la
session (__init__.py) fait les entrées/sorties ; tout ce qui se décide se décide ici, et se teste
hors ligne (tests/verif_control_surface.py).

Règles reprises de l'interface de la console (plugins/audio_console/control.js), pas réinventées :
  - DROITS (`canOperate`) : un opérateur restreint n'opère que les tranches d'une zone qui lui est
    attribuée, plus celles qui ne sont dans aucune zone. Ici, la PAGINATION ne parcourt que ces
    tranches-là, dans l'ordre de la console : une surface ne montre jamais ce qu'elle ne peut pas
    toucher. Le proxy de l'orchestrateur reste juge (le client de console refiltre chaque écriture).
  - PFL UN PAR UN (`soloApply`) : allumer le PFL d'une tranche dans un monitoring éteint les autres
    PFL DE CE MONITORING (et de lui seul) ; l'éteindre n'éteint qu'elle.
  - Loi de fader : fader_law (copie de DB_KNOTS / SP_FADER).

Retour moteur : tant qu'un fader est TOUCHÉ, on ne lui renvoie AUCUNE position (la main et le moteur
se battraient) ; au relâcher, on renvoie la valeur de la console, même inchangée. Un mouvement reçu
sans toucher (certaines surfaces n'envoient pas le toucher dans tous les modes) vaut toucher pendant
IMPLICIT_TOUCH_S.
"""
import time

from . import fader_law as fl
from . import mcu

MODES = ("pan", "trim", "send")
PAN_STEP = 0.02                 # par cran d'encodeur : -1..1 en 100 crans
TRIM_STEP_DB = 0.25
TRIM_MIN_DB, TRIM_MAX_DB = -24.0, 24.0      # SP_TRIM de l'interface
SEND_STEP = 0.01                # fraction de course de la loi de fader, par cran
SEND_MAX_DB = 10.0              # SP_SEND
IMPLICIT_TOUCH_S = 0.5
NEG_INF = float("-inf")


def operable_ids(doc, granted_zones, restricted):
    """Ids de tranches/bus qu'un opérateur peut opérer — règle de `canOperate` (control.js) et de
    app/plugin_zones.filter_request : non restreint → tout ; sinon zones attribuées + hors zone.
    Un élément appartient aussi aux zones qui listent un de ses ANCÊTRES (plugin_zones.element_zones)."""
    from app import plugin_zones
    ids = [o.get("id") for o in (doc.get("strips") or []) + (doc.get("buses") or [])
           if isinstance(o, dict) and o.get("id")]
    if not restricted:
        return set(ids)
    mine = set(granted_zones or ())
    out = set()
    for i in ids:
        zs = plugin_zones.element_zones(doc, i)
        if not zs or zs & mine:
            out.add(i)
    return out


def _elem(o, kind):
    for e in o.get("chain") or []:
        if isinstance(e, dict) and e.get("kind") == kind:
            return e
    return None


def fmt_db(db, plus=True):
    if db == NEG_INF:
        return "-inf"
    s = "%.1f" % db
    return ("+" + s) if plus and db > 0 else s


def fmt_pan(pos):
    p = int(round(abs(pos) * 100))
    if p == 0:
        return "<C>"
    return ("L%d" if pos < 0 else "R%d") % p


class Adapter:
    """Une surface (8 tranches, master optionnel) face à une console."""

    def __init__(self, profile, now=time.monotonic, log=None):
        self.profile = profile
        self.n = int(profile.get("strips", 8))
        self.has_master = bool(profile.get("master"))
        self.has_globals = bool(profile.get("globals"))
        self.device = int(profile.get("device", mcu.DEVICE_MAIN))
        self.mode_buttons = dict(profile.get("mode_buttons") or {})
        self.now = now
        self.log = log
        self.doc = {}
        self.strips = {}            # id → {label, fader, pan, trim, mute, sends{bus: send}}
        self.order = []             # ids opérables, ordre de la console (base de la pagination)
        self.operable = set()
        self.listen = None          # id du bus d'écoute (monitoring) de l'opérateur
        self.listen_pref = ""       # réglage de la surface ; "" = le premier (défaut de l'interface)
        self.aux = []               # ids des bus aux, ordre de la console
        self.master = None          # {id, fader eid}
        self.gain, self.muted = {}, {}
        self.offset = 0             # index (dans self.order) de la tranche de la voie 0
        self.mode, self.aux_bus = "pan", None
        self.writable = True
        self.touched = set()
        self.implicit = {}          # voie → échéance du toucher implicite
        self.sent = {}              # clé → derniers octets envoyés (on n'envoie que ce qui change)
        self.connected_text = ""    # message plein écran (console hors ligne…), "" = normal
        self.version = None

    # ── entrées : console ─────────────────────────────────────────────────────────────────────
    def load_doc(self, doc, operable=None):
        """Document vivant (/doc?live=1). `operable` = ids opérables (operable_ids), None = tout."""
        self.doc = doc if isinstance(doc, dict) else {}
        self.version = self.doc.get("version")
        strips = {}
        for o in self.doc.get("strips") or []:
            if not isinstance(o, dict) or not o.get("id"):
                continue
            fad, pan, trim, mute = (_elem(o, k) for k in ("fader", "pan", "trim", "mute"))
            strips[o["id"]] = {
                "label": o.get("short") or o.get("label") or o["id"],
                "fader": fad, "pan": pan, "trim": trim, "mute": mute,
                "sends": {s.get("bus"): s for s in o.get("sends") or [] if isinstance(s, dict) and s.get("id")},
            }
            if fad is not None:
                self.gain[o["id"]] = fl.from_wire((fad.get("params") or {}).get("gain_db", 0.0))
            if mute is not None:
                self.muted[o["id"]] = bool((mute.get("params") or {}).get("on"))
        self.strips = strips
        buses = [b for b in self.doc.get("buses") or [] if isinstance(b, dict) and b.get("id")]
        self.aux = [b["id"] for b in buses if b.get("kind") == "aux"]
        listens = [b["id"] for b in buses if b.get("kind") == "listen"]
        self.listen = self.listen_pref if self.listen_pref in listens else (listens[0] if listens else None)
        self.master = None
        for b in buses:
            if b.get("kind") == "master" and _elem(b, "fader") is not None:
                f = _elem(b, "fader")
                self.master = {"id": b["id"], "fader": f["id"]}
                self.gain[b["id"]] = fl.from_wire((f.get("params") or {}).get("gain_db", 0.0))
                break
        if self.aux_bus not in self.aux:
            self.aux_bus = self.aux[0] if self.aux else None
        self.set_operable(operable)

    def set_operable(self, operable):
        all_ids = set(self.strips) | {b.get("id") for b in self.doc.get("buses") or [] if isinstance(b, dict)}
        self.operable = set(all_ids) if operable is None else set(operable) & all_ids
        self.order = [o["id"] for o in self.doc.get("strips") or []
                      if isinstance(o, dict) and o.get("id") in self.operable]

    def update_faders(self, view):
        """Vue faders (/doc?faders=1) : niveaux et mutes. Rend True si le document a changé de
        version (à relire)."""
        if not isinstance(view, dict):
            return False
        for fid, f in (view.get("faders") or {}).items():
            if not isinstance(f, dict):
                continue
            self.gain[fid] = fl.from_wire(f.get("gain_db"))
            self.muted[fid] = bool(f.get("mute"))
        return view.get("version") is not None and view.get("version") != self.version

    # ── pagination ────────────────────────────────────────────────────────────────────────────
    def set_offset(self, offset):
        self.offset = max(0, int(offset))
        self.touched.clear()
        self.implicit.clear()

    def strip_at(self, ch):
        i = self.offset + ch
        return self.order[i] if 0 <= i < len(self.order) else None

    def page_ids(self):
        return [x for x in (self.strip_at(c) for c in range(self.n)) if x]

    # ── écritures ─────────────────────────────────────────────────────────────────────────────
    def _can(self, sid):
        return self.writable and sid in self.operable

    def _fader_path(self, sid):
        if self.master and sid == self.master["id"]:
            return "buses.%s.chain.%s.params.gain_db" % (sid, self.master["fader"])
        st = self.strips.get(sid)
        if not st or st["fader"] is None:
            return None
        return "strips.%s.chain.%s.params.gain_db" % (sid, st["fader"]["id"])

    def solo_path(self, sid):
        return "buses.%s.solo.%s" % (self.listen, sid)

    def _solo_dict(self):
        for b in self.doc.get("buses") or []:
            if isinstance(b, dict) and b.get("id") == self.listen:
                if not isinstance(b.get("solo"), dict):
                    b["solo"] = {}
                return b["solo"]
        return {}

    def solo_apply(self, sid, on):
        """PFL de `sid` dans le monitoring de l'opérateur — règle de `soloApply` (control.js) : en
        allumer un éteint les autres DU MÊME monitoring ; l'éteindre n'éteint que lui."""
        if self.listen is None:
            return []
        so = self._solo_dict()
        writes = []
        if on:
            for k in sorted(so):
                if so[k] and k != sid:
                    so[k] = False
                    writes.append(("set", self.solo_path(k), False))
        so[sid] = bool(on)
        writes.append(("set", self.solo_path(sid), bool(on)))
        return writes

    def is_pfl(self, sid):
        return bool(self._solo_dict().get(sid)) if self.listen else False

    # ── entrées : surface ─────────────────────────────────────────────────────────────────────
    def handle(self, ev):
        """Événement décodé → (écritures console, commandes de groupe)."""
        writes, cmds = [], []
        if not isinstance(ev, dict):
            return writes, cmds
        t, ch = ev.get("type"), ev.get("channel")
        if t == "touch":
            if ev.get("on"):
                self.touched.add(ch)
            else:
                self.touched.discard(ch)
                self.implicit.pop(ch, None)
                self.sent.pop(("fader", ch), None)     # relâcher : on renvoie la console, même inchangée
            return writes, cmds
        if t == "fader":
            if ch not in self.touched:
                self.implicit[ch] = self.now() + IMPLICIT_TOUCH_S
            self.sent.pop(("fader", ch), None)         # la position physique a bougé : à resynchroniser
            sid = self.master["id"] if (ch == mcu.MASTER_CHANNEL and self.master and self.has_master) \
                else (self.strip_at(ch) if ch is not None and ch < self.n else None)
            path = self._fader_path(sid) if sid else None
            if path and self._can(sid):
                db = fl.from_14(ev.get("value", 0))
                self.gain[sid] = db
                writes.append(("set", path, fl.to_wire(db)))
            return writes, cmds
        if t == "encoder":
            sid = self.strip_at(ch) if ch is not None else None
            if sid and self._can(sid):
                writes += self._encoder(sid, int(ev.get("delta") or 0))
            return writes, cmds
        if t == "button":
            if not ev.get("pressed"):
                return writes, cmds
            name = ev.get("name")
            if ch is not None:
                sid = self.strip_at(ch)
                if not sid or not self._can(sid):
                    return writes, cmds
                if name == "solo":
                    # Droit jugé sur la TRANCHE, pas sur le bus d'écoute : c'est la règle du
                    # manifeste de la console (`owner` saute « buses.<écoute>.solo. »).
                    if self.listen is not None:
                        writes += self.solo_apply(sid, not self.is_pfl(sid))
                elif name == "mute":
                    if self.strips.get(sid, {}).get("mute") is not None:
                        on = not self.muted.get(sid, False)
                        self.muted[sid] = on
                        writes.append(("mute", sid, on))
                elif name == "vpot_push":
                    writes += self._encoder_push(sid)
                return writes, cmds
            if not self.has_globals:
                return writes, cmds
            if name in self.mode_buttons:
                mode = self.mode_buttons[name]
                if mode == "send" and self.mode == "send" and self.aux:
                    i = self.aux.index(self.aux_bus) if self.aux_bus in self.aux else -1
                    cmds.append(("mode", "send", self.aux[(i + 1) % len(self.aux)]))
                else:
                    cmds.append(("mode", mode, self.aux_bus))
            elif name == "bank_left":
                cmds.append(("shift", -self.n))
            elif name == "bank_right":
                cmds.append(("shift", self.n))
            elif name == "channel_left":
                cmds.append(("shift", -1))
            elif name == "channel_right":
                cmds.append(("shift", 1))
        return writes, cmds

    def set_mode(self, mode, aux_bus=None):
        if mode not in MODES:
            raise ValueError("unknown encoder mode: %r" % (mode,))
        self.mode = mode
        if aux_bus in self.aux:
            self.aux_bus = aux_bus
        elif self.aux_bus not in self.aux:
            self.aux_bus = self.aux[0] if self.aux else None

    def _encoder(self, sid, delta):
        st = self.strips.get(sid) or {}
        if self.mode == "pan" and st.get("pan") is not None:
            p = st["pan"].setdefault("params", {})
            v = round(max(-1.0, min(1.0, float(p.get("pos", 0.0)) + delta * PAN_STEP)), 2)
            p["pos"] = v
            return [("set", "strips.%s.chain.%s.params.pos" % (sid, st["pan"]["id"]), v)]
        if self.mode == "trim" and st.get("trim") is not None:
            p = st["trim"].setdefault("params", {})
            v = round(max(TRIM_MIN_DB, min(TRIM_MAX_DB, float(p.get("gain_db", 0.0)) + delta * TRIM_STEP_DB)), 2)
            p["gain_db"] = v
            return [("set", "strips.%s.chain.%s.params.gain_db" % (sid, st["trim"]["id"]), v)]
        if self.mode == "send":
            s = (st.get("sends") or {}).get(self.aux_bus)
            if s is None:
                return []
            q = fl.db_to_position(fl.from_wire(s.get("level_db", NEG_INF)), SEND_MAX_DB) + delta * SEND_STEP
            db = fl.position_to_db(q, SEND_MAX_DB)
            s["level_db"] = fl.to_wire(db)
            return [("set", "strips.%s.sends.%s.level_db" % (sid, s["id"]), fl.to_wire(db))]
        return []

    def _encoder_push(self, sid):
        st = self.strips.get(sid) or {}
        if self.mode == "pan" and st.get("pan") is not None:
            st["pan"].setdefault("params", {})["pos"] = 0.0
            return [("set", "strips.%s.chain.%s.params.pos" % (sid, st["pan"]["id"]), 0.0)]
        if self.mode == "trim" and st.get("trim") is not None:
            st["trim"].setdefault("params", {})["gain_db"] = 0.0
            return [("set", "strips.%s.chain.%s.params.gain_db" % (sid, st["trim"]["id"]), 0.0)]
        if self.mode == "send":
            s = (st.get("sends") or {}).get(self.aux_bus)
            if s is not None:
                s["on"] = not (s.get("on") is not False)
                return [("set", "strips.%s.sends.%s.on" % (sid, s["id"]), s["on"])]
        return []

    # ── sorties : surface ─────────────────────────────────────────────────────────────────────
    def _put(self, out, key, msg):
        if self.sent.get(key) != msg:
            self.sent[key] = msg
            out.append(msg)

    def motor_suppressed(self, ch):
        if ch in self.touched:
            return True
        until = self.implicit.get(ch)
        if until is not None:
            if self.now() < until:
                return True
            del self.implicit[ch]
        return False

    def _value_text(self, sid):
        st = self.strips.get(sid) or {}
        if self.mode == "pan":
            return fmt_pan(float((st.get("pan") or {}).get("params", {}).get("pos", 0.0))) if st.get("pan") else ""
        if self.mode == "trim":
            return fmt_db(float((st.get("trim") or {}).get("params", {}).get("gain_db", 0.0))) if st.get("trim") else ""
        s = (st.get("sends") or {}).get(self.aux_bus)
        if s is None:
            return ""
        if s.get("on") is False:
            return "off"
        return fmt_db(fl.from_wire(s.get("level_db", NEG_INF)), plus=True)

    def _ring(self, ch, sid):
        st = self.strips.get(sid) or {} if sid else {}
        if not sid:
            return mcu.encode_ring(ch, 0)
        if self.mode == "pan" and st.get("pan") is not None:
            pos = float(st["pan"].get("params", {}).get("pos", 0.0))
            return mcu.encode_ring(ch, mcu.ring_position((pos + 1) / 2), mcu.RING_DOT, center=abs(pos) < 0.005)
        if self.mode == "trim" and st.get("trim") is not None:
            g = float(st["trim"].get("params", {}).get("gain_db", 0.0))
            return mcu.encode_ring(ch, mcu.ring_position((g - TRIM_MIN_DB) / (TRIM_MAX_DB - TRIM_MIN_DB)),
                                   mcu.RING_BOOST_CUT, center=abs(g) < 0.05)
        if self.mode == "send":
            s = (st.get("sends") or {}).get(self.aux_bus)
            if s is not None and s.get("on") is not False:
                db = fl.from_wire(s.get("level_db", NEG_INF))
                if db != NEG_INF:
                    return mcu.encode_ring(ch, mcu.ring_position(fl.db_to_position(db, SEND_MAX_DB)), mcu.RING_WRAP)
        return mcu.encode_ring(ch, 0)

    def render(self):
        """Messages MIDI à envoyer pour que la surface reflète l'état (seulement ce qui a changé)."""
        out = []
        if self.connected_text:
            text = mcu.lcd_text(self.connected_text)[:mcu.LCD_COLS].ljust(mcu.LCD_COLS)
            self._put(out, ("lcd", "banner"), mcu.encode_lcd(text + " " * mcu.LCD_COLS, 0, self.device))
            for ch in range(self.n):
                self.sent.pop(("lcd", 0, ch), None)
                self.sent.pop(("lcd", 1, ch), None)
            return out
        self.sent.pop(("lcd", "banner"), None)
        for ch in range(self.n):
            sid = self.strip_at(ch)
            st = self.strips.get(sid) or {}
            if not self.motor_suppressed(ch):
                v = fl.db_to_14(self.gain.get(sid, NEG_INF)) if sid and st.get("fader") is not None else 0
                self._put(out, ("fader", ch), mcu.encode_fader(ch, v))
            self._put(out, ("lcd", 0, ch), mcu.encode_lcd_strip(ch, 0, st.get("label", "") if sid else "", self.device))
            self._put(out, ("lcd", 1, ch), mcu.encode_lcd_strip(ch, 1, self._value_text(sid) if sid else "", self.device))
            self._put(out, ("ring", ch), self._ring(ch, sid))
            self._put(out, ("led", "solo", ch), mcu.encode_led(mcu.strip_note("solo", ch), bool(sid) and self.is_pfl(sid)))
            self._put(out, ("led", "mute", ch), mcu.encode_led(mcu.strip_note("mute", ch), bool(sid) and self.muted.get(sid, False)))
        if self.has_master and not self.motor_suppressed(mcu.MASTER_CHANNEL):
            v = fl.db_to_14(self.gain.get(self.master["id"], NEG_INF)) if self.master else 0
            self._put(out, ("fader", mcu.MASTER_CHANNEL), mcu.encode_fader(mcu.MASTER_CHANNEL, v))
        if self.has_globals:
            for btn, mode in self.mode_buttons.items():
                self._put(out, ("led", btn), mcu.encode_led(mcu.GLOBAL_NOTES[btn], self.mode == mode))
        return out

    def meter_messages(self, peaks):
        """`peaks` = {id: crête dBFS (max des canaux)} → messages vu-mètres des voies de la page."""
        out = []
        for ch in range(self.n):
            sid = self.strip_at(ch)
            out += mcu.meter_messages(ch, peaks.get(sid, mcu.METER_FLOOR_DB) if sid else mcu.METER_FLOOR_DB)
        return out

    def invalidate(self):
        """Tout renvoyer au prochain rendu (reconnexion de la surface)."""
        self.sent.clear()
