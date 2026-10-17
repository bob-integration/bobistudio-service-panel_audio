# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Session d'UNE surface : un fil, une boucle, un état publié.

La boucle est découpée en `step()` (une passe) pour être conduite à la main par les tests, avec un
« monde » factice (console, opérateur, transport, mesures, horloge) : tests/verif_control_surface.py.

Une passe :
  1. transport : le créer / l'ouvrir s'il ne l'est pas (sinon : état explicite, nouvel essai plus tard) ;
  2. console : la résoudre par sa RÉFÉRENCE (emplacement ou instance, jamais le vmid), lire son
     document (/doc?live=1) et les droits de l'opérateur ;
  3. recevoir ce que la surface a envoyé → adaptateur → écritures (un lot) + commandes de groupe ;
  4. vue faders (/doc?faders=1, ~10 Hz) ; document (/doc?live=1) relu quand `rev` change — `rev`
     change à CHAQUE écriture acceptée, nos propres gestes compris : la relecture est donc
     regroupée (DOC_RELOAD_MIN_S), sinon un fader qu'on tient relirait 21 Ko dix fois par seconde
     (mesuré coûteux sur la console mono-cœur, 2026-10-16) ;
  5. mesures (/meters, page affichée seulement), envoyées quand `seq` change ;
  6. rendu : ce qui a changé part vers la surface.
"""
import logging
import threading
import time

from . import adapter as ad
from . import hui, mcu
from . import profiles as pf
from .transport import TransportError

log = logging.getLogger(__name__)

FADERS_POLL_S = 0.1
METERS_POLL_S = 0.1
RIGHTS_REFRESH_S = 5.0
RETRY_S = 5.0
UNAVAILABLE_RETRY_S = 15.0
RECEIVE_S = 0.02
DOC_RELOAD_MIN_S = 1.0

# États publiés (codes stables : l'interface les traduit, cf. i18n `state.<code>`)
ST_STOPPED = "stopped"
ST_NO_TRANSPORT = "transport_unavailable"
ST_NO_PROTOCOL = "protocol_not_implemented"
ST_UNREACHABLE = "unreachable"
ST_NO_CONSOLE = "console_offline"
ST_NO_OPERATOR = "no_operator"
ST_CONNECTED = "connected"


class Groups:
    """État PARTAGÉ des surfaces d'un même opérateur sur une même console : couche affichée (tranches
    ou bus), décalage PAR COUCHE, mode d'encodeur, bus aux. Deux surfaces côte à côte forment une
    surface élargie : la surface d'indice k montre les voies [décalage + 8k, décalage + 8k + 8) de la
    couche affichée."""

    def __init__(self):
        self.lock = threading.Lock()
        self.g = {}

    @staticmethod
    def _new(start_offset=0):
        return {"layer": "strips", "offsets": {"strips": max(0, int(start_offset)), "buses": 0},
                "mode": "pan", "aux": None, "rev": 0}

    @staticmethod
    def _view(st):
        out = dict(st, offsets=dict(st["offsets"]))
        out["offset"] = st["offsets"].get(st["layer"], 0)
        return out

    def get(self, key, start_offset=0):
        with self.lock:
            st = self.g.get(key)
            if st is None:
                st = self.g[key] = self._new(start_offset)
            return self._view(st)

    def update(self, key, offset=None, **kw):
        with self.lock:
            st = self.g.setdefault(key, self._new())
            if kw.get("layer") not in (None,) + ad.LAYERS:
                kw.pop("layer")
            st.update({k: v for k, v in kw.items() if k in ("layer", "mode", "aux")})
            if offset is not None:
                st["offsets"][st["layer"]] = max(0, int(offset))
            st["rev"] += 1
            return self._view(st)

    def shift(self, key, delta, limit):
        with self.lock:
            st = self.g.setdefault(key, self._new())
            cur = st["offsets"].get(st["layer"], 0)
            st["offsets"][st["layer"]] = max(0, min(max(0, int(limit) - 1), cur + int(delta)))
            st["rev"] += 1
            return self._view(st)

    def reset(self):
        with self.lock:
            self.g.clear()


class Session:
    def __init__(self, cfg, world, groups, index=0):
        self.cfg = dict(cfg)
        self.world = world
        self.groups = groups
        self.index = int(index)                 # rang parmi les surfaces de l'opérateur sur cette console
        self.profile = pf.get(cfg.get("profile"))
        self.adapter = ad.Adapter(self.profile, now=world.now)
        self.adapter.listen_override = str(cfg.get("listen_bus") or "")
        self.layout_id = str(cfg.get("layout") or "")
        self.group_key = (cfg.get("operator_id"), cfg.get("console"))
        n = self.adapter.n
        start = max(1, int(cfg.get("start_page") or 1))
        self.groups.get(self.group_key, start_offset=(start - 1) * n)
        self.group_rev = None
        self.transport = None
        self.client = None
        self.meters = None
        self.user = None
        self.console = None
        self.state, self.error = ST_STOPPED, ""
        self.since = world.now()
        self.next_try = 0.0
        self.next_faders = self.next_meters = self.next_rights = 0.0
        self.meter_seq = None
        self.doc_dirty = False
        self.last_doc_load = None
        self.doc_loads = 0
        self.rx, self.tx, self.writes = 0, 0, 0
        self.stop_evt = threading.Event()
        self.thread = None

    # ── état ──
    def _set_state(self, st, err=""):
        if st != self.state or err != self.error:
            if st == ST_CONNECTED:
                log.info("ControlSurface[%s]: connected", self.cfg.get("id"))
            elif err:
                log.warning("ControlSurface[%s]: %s (%s)", self.cfg.get("id"), st, err)
            self.since = self.world.now()
        self.state, self.error = st, err

    def page(self):
        g = self.groups.get(self.group_key)
        return g["offset"] // self.adapter.n + self.index + 1

    def status(self):
        g = self.groups.get(self.group_key)
        return {"id": self.cfg.get("id"), "state": self.state, "error": self.error,
                "connected": self.state == ST_CONNECTED, "page": self.page(),
                "mode": g["mode"], "aux": g["aux"], "layer": g["layer"], "strips": self.adapter.page_ids(),
                "layout": self.layout_id, "layout_found": self.adapter.disposition is not None,
                "read_only": not self.adapter.writable, "console_vmid": (self.console or {}).get("vmid"),
                "listen_bus": self.adapter.listen, "rx": self.rx, "tx": self.tx, "writes": self.writes,
                "since_s": round(self.world.now() - self.since, 1)}

    # ── une passe ──
    def step(self, receive_s=RECEIVE_S):
        now = self.world.now()
        proto = self.profile.get("protocol")
        if proto != "mcu" and not (proto == "hui" and hui.IMPLEMENTED):
            self._set_state(ST_NO_PROTOCOL, proto)
            return
        if not self._ensure_transport(now):
            return
        self._ensure_console(now)
        try:
            msgs = self.transport.receive(receive_s)
        except TransportError as e:
            return self._drop_transport(str(e))
        writes = []
        for m in msgs:
            self.rx += 1
            ev = mcu.decode(m)
            if ev is None:
                continue
            w, cmds = self.adapter.handle(ev)
            writes += w
            for c in cmds:
                self._command(c)
        if writes and self.client is not None:
            try:
                self.writes += self.client.write(writes)
            except Exception as e:
                log.warning("ControlSurface[%s]: write failed: %s", self.cfg.get("id"), e)
                self._lose_console(str(e))
        self._sync_group()
        out = []
        if self.client is not None:
            now = self.world.now()
            if now >= self.next_faders:
                self.next_faders = now + FADERS_POLL_S
                try:
                    if self.adapter.update_faders(self.client.get_faders()):
                        self.doc_dirty = True
                    if self.doc_dirty and (self.last_doc_load is None
                                           or now - self.last_doc_load >= DOC_RELOAD_MIN_S):
                        self._load_doc(with_rev=False)
                except Exception as e:
                    self._lose_console(str(e))
            if self.client is not None and self.meters is not None and now >= self.next_meters:
                self.next_meters = now + METERS_POLL_S
                try:
                    seq, peaks = self.meters.read(self.adapter.page_ids())
                    if seq is not None and seq != self.meter_seq:
                        self.meter_seq = seq
                        out += self.adapter.meter_messages(peaks)
                except Exception as e:
                    log.debug("ControlSurface[%s]: meters: %s", self.cfg.get("id"), e)
        out = self.adapter.render() + out
        if out:
            try:
                self.transport.send(out)
                self.tx += len(out)
            except TransportError as e:
                return self._drop_transport(str(e))

    def _ensure_transport(self, now):
        if self.transport is not None and self.transport.is_open():
            return True
        if now < self.next_try:
            return False
        if self.transport is None:
            self.transport = self.world.transport(self.cfg, self.profile)
            if self.transport is None:
                self._set_state(ST_NO_TRANSPORT, self.profile.get("transport") or "")
                self.next_try = now + UNAVAILABLE_RETRY_S
                return False
        try:
            self.transport.open()
        except TransportError as e:
            self._set_state(ST_UNREACHABLE, str(e))
            self.next_try = now + RETRY_S
            return False
        self.adapter.invalidate()
        self.meter_seq = None
        if self.client is not None:
            self._set_state(ST_CONNECTED)
        return True

    def _drop_transport(self, err):
        try:
            self.transport.close()
        except Exception:
            pass
        self._set_state(ST_UNREACHABLE, err)
        self.next_try = self.world.now() + RETRY_S

    def _ensure_console(self, now):
        if self.client is not None:
            if now >= self.next_rights:
                self._refresh_rights()
            return
        if now < self.next_rights:
            return
        self.next_rights = now + RETRY_S
        self.user = self.world.user(self.cfg.get("operator_id"))
        if not self.user:
            self.adapter.connected_text = "NO OPERATOR"
            self._set_state(ST_NO_OPERATOR, str(self.cfg.get("operator_id") or ""))
            return
        c = self.world.resolve(self.cfg.get("console"))
        if not c:
            self.adapter.connected_text = "CONSOLE OFFLINE"
            self._set_state(ST_NO_CONSOLE, str(self.cfg.get("console") or ""))
            return
        self.console = c
        self.client = self.world.client(c, self.user)
        self.meters = self.world.meters(self.client)
        try:
            self._load_doc()
        except Exception as e:
            self._lose_console(str(e))
            return
        self.adapter.connected_text = ""
        self._set_state(ST_CONNECTED)

    def _refresh_rights(self):
        """Droits, monitoring de l'opérateur et disposition : tout ce qui peut changer côté serveur
        sans que le document change. Relu à chaque document et toutes les RIGHTS_REFRESH_S."""
        self.next_rights = self.world.now() + RIGHTS_REFRESH_S
        perms, mine, restricted = self.world.rights(self.user, self.console["vmid"])
        self.client.perms = perms
        self.adapter.writable = "plugins.operate" in perms
        self.adapter.set_operable(ad.operable_ids(self.adapter.doc, mine, restricted))
        try:
            self.adapter.set_operator_listen(self.world.monitors().listen_for(self.console, self.user, self.adapter.doc))
        except Exception as e:
            log.debug("ControlSurface[%s]: operator monitoring: %s", self.cfg.get("id"), e)
        disp = None
        if self.layout_id:
            try:
                disp = self.world.layouts().get(self.console, self.user, self.layout_id, self.adapter.doc)
            except Exception as e:
                log.debug("ControlSurface[%s]: layout: %s", self.cfg.get("id"), e)
        if (disp or None) != self.adapter.disposition:
            if self.layout_id and disp is None:
                log.info("ControlSurface[%s]: layout %r unknown — following the general layout",
                         self.cfg.get("id"), self.layout_id)
            self.adapter.set_disposition(disp)

    def _load_doc(self, with_rev=True):
        # `rev` lu AVANT le document : une écriture qui tombe entre les deux changera `rev` à la passe
        # suivante, au lieu d'être manquée.
        if with_rev:
            self.adapter.update_faders(self.client.get_faders())
        doc = self.client.get_doc()
        if not isinstance(doc, dict):
            raise RuntimeError("unreadable /doc")
        self.doc_dirty = False
        self.last_doc_load = self.world.now()
        self.doc_loads += 1
        self.adapter.load_doc(doc, None)
        self._refresh_rights()
        g = self.groups.get(self.group_key)
        self.adapter.set_mode(g["mode"], g["aux"])

    def _lose_console(self, err):
        self.client = None
        self.meters = None
        self.console = None
        self.adapter.connected_text = "CONSOLE OFFLINE"
        self.next_rights = self.world.now() + RETRY_S
        self._set_state(ST_NO_CONSOLE, err)

    def _command(self, c):
        if c[0] == "shift":
            self.groups.shift(self.group_key, c[1], self.adapter.slot_count())
        elif c[0] == "mode":
            self.groups.update(self.group_key, mode=c[1], aux=c[2])
        elif c[0] == "layer":
            self.groups.update(self.group_key, layer=c[1])

    def _sync_group(self):
        g = self.groups.get(self.group_key)
        if g["rev"] == self.group_rev:
            return
        self.group_rev = g["rev"]
        off = g["offset"] + self.index * self.adapter.n
        if (g["layer"], off) != (self.adapter.layer, self.adapter.offset):
            self.adapter.set_view(g["layer"], off)
            self.meter_seq = None
        if g["mode"] != self.adapter.mode or g["aux"] != self.adapter.aux_bus:
            try:
                self.adapter.set_mode(g["mode"], g["aux"])
            except ValueError:
                pass

    # ── fil ──
    def run(self):
        log.info("ControlSurface[%s]: session started (profile %s)", self.cfg.get("id"), self.cfg.get("profile"))
        while not self.stop_evt.is_set():
            try:
                self.step()
            except Exception as e:
                log.exception("ControlSurface[%s]: pass failed", self.cfg.get("id"))
                self._set_state(self.state, "%s: %s" % (type(e).__name__, e))
                self.stop_evt.wait(1.0)
            if self.state != ST_CONNECTED and (self.transport is None or not self.transport.is_open()):
                self.stop_evt.wait(1.0)
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
        self._set_state(ST_STOPPED)

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True,
                                       name="control-surface-%s" % self.cfg.get("id"))
        self.thread.start()

    def stop(self, join_s=3.0):
        self.stop_evt.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=join_s)


class RealWorld:
    """Accès au monde réel (base, réseau). Remplacé dans les tests."""

    def now(self):
        return time.monotonic()

    def transport(self, cfg, profile):
        from . import transport
        return transport.make(profile.get("transport"), cfg.get("host"), cfg.get("port"))

    def user(self, uid):
        from app.database import db_get_user_by_id
        try:
            return db_get_user_by_id(int(uid)) if uid not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def resolve(self, ref):
        from .console_client import resolve_console
        return resolve_console(ref)

    def client(self, container, user):
        from .console_client import ConsoleClient
        return ConsoleClient(container, user)

    def meters(self, client):
        from .meters import ConsoleMetersSource
        return ConsoleMetersSource(client)

    def rights(self, user, vmid):
        from .console_client import operator_rights
        return operator_rights(user, vmid)

    def monitors(self):
        from .sources import NullMonitorSource      # À FAIRE : contrat de la session Audio
        return NullMonitorSource()

    def layouts(self):
        from .sources import NullDispositionSource  # À FAIRE : contrat de la session Audio
        return NullDispositionSource()
