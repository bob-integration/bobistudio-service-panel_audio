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
import json
import logging
import os
import threading
import time

from . import adapter as ad
from . import hui, mcu
from . import profiles as pf
from .sources import pick_arrangement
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
ST_NO_CONSOLE_SET = "console_not_set"
ST_NO_OPERATOR = "no_operator"
ST_CONNECTED = "connected"


class Groups:
    """État PARTAGÉ d'un groupe de surfaces LIÉES (bancs consécutifs) : décalage, mode d'encodeur, bus
    aux. La surface d'indice k du groupe montre les voies [décalage + 8k, décalage + 8k + 8). Une surface
    INDÉPENDANTE forme un groupe à elle seule (cf. __init__.group_of)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.g = {}

    @staticmethod
    def _new(start_offset=0):
        return {"offset": max(0, int(start_offset)), "mode": "pan", "aux": None, "sub": 0, "rev": 0}

    def get(self, key, start_offset=0):
        with self.lock:
            st = self.g.get(key)
            if st is None:
                st = self.g[key] = self._new(start_offset)
            return dict(st)

    def update(self, key, offset=None, **kw):
        with self.lock:
            st = self.g.setdefault(key, self._new())
            st.update({k: v for k, v in kw.items() if k in ("mode", "aux", "sub")})
            if offset is not None:
                st["offset"] = max(0, int(offset))
            st["rev"] += 1
            return dict(st)

    def shift(self, key, delta, limit):
        with self.lock:
            st = self.g.setdefault(key, self._new())
            st["offset"] = max(0, min(max(0, int(limit) - 1), st["offset"] + int(delta)))
            st["rev"] += 1
            return dict(st)

    def reset(self):
        with self.lock:
            self.g.clear()


def _service_version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "manifest.json")) as f:
            return str(json.load(f).get("version") or "")
    except (OSError, ValueError):
        return ""


SERVICE_VERSION = _service_version()

# Écran d'attente : ligne 2 selon l'état (clés i18n `service.control_surface.lcd.<code>`).
WAIT_MESSAGES = {ST_NO_OPERATOR: "no_operator", ST_NO_CONSOLE_SET: "console_not_set", ST_NO_CONSOLE: "console_offline"}
DATE_FORMATS = {"fr": "%d/%m/%Y", "en": "%Y-%m-%d"}


class Session:
    def __init__(self, cfg, world, groups, index=0):
        self.cfg = dict(cfg)
        self.world = world
        self.groups = groups
        self.index = int(index)                 # rang parmi les surfaces de l'opérateur sur cette console
        self.profile = pf.get(cfg.get("profile"))
        self.adapter = ad.Adapter(self.profile, now=world.now)
        self.adapter.listen_override = str(cfg.get("listen_bus") or "")
        self.adapter.set_fixed_fader(cfg.get("fixed_fader"))   # absent (surface d'avant le réglage) = PGM
        self.adapter.set_fkeys(cfg.get("fkeys"))
        self.adapter.set_motor_follows(cfg.get("motor_follows"))   # absent (surface d'avant le réglage) = AFV
        self.unknown_notes = set()              # notes de bouton sans nom, journalisées une fois (capture)
        # Répartition suivie : celle du PREMIER du groupe pour des surfaces liées (une surface élargie
        # n'a qu'une répartition), la sienne pour une surface indépendante — calculée par __init__.
        self.layout_id = str(cfg.get("_layout", cfg.get("layout")) or "")
        self.group_key = tuple(cfg.get("_group") or (cfg.get("operator_id"), cfg.get("console")))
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
        self.sel_seq = None
        self.doc_dirty = False
        self.layout_found = not self.layout_id
        self.layout_warned = False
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
                "mode": g["mode"], "aux": g["aux"], "sub": g.get("sub", 0), "strips": self.adapter.page_ids(),
                "layout": self.layout_id, "layout_found": self.layout_found,
                "read_only": not self.adapter.writable, "console_vmid": (self.console or {}).get("vmid"),
                "listen_bus": self.adapter.listen,
                "fixed_fader": (self.adapter.master or {}).get("id"), "fixed_missing": self.adapter.fixed_missing,
                "rx": self.rx, "tx": self.tx, "writes": self.writes,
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
            if ev.get("type") == "button" and ev.get("name") is None and ev.get("note") not in self.unknown_notes:
                self.unknown_notes.add(ev.get("note"))
                log.info("ControlSurface[%s]: unmapped button note 0x%02x", self.cfg.get("id"), int(ev.get("note") or 0))
            w, cmds = self.adapter.handle(ev)
            writes += w
            for c in cmds:
                self._command(c)
        writes += self.adapter.tick()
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
                self._read_selection()
                self._read_macros()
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
        self._update_waiting()
        out = self.adapter.render() + out
        if out:
            try:
                self.transport.send(out)
                self.tx += len(out)
            except TransportError as e:
                return self._drop_transport(str(e))

    def _read_selection(self):
        """La sélection de l'opérateur (clic dans un navigateur, Select d'une autre surface) : en mémoire,
        relue au rythme des faders."""
        try:
            st = self.world.operator().selection(self.console, self.user) or {}
        except Exception as e:
            log.debug("ControlSurface[%s]: selection: %s", self.cfg.get("id"), e)
            return
        if st.get("seq") != self.sel_seq:
            self.sel_seq = st.get("seq")
            self.adapter.selected = st.get("id")

    def _update_waiting(self):
        """Écran d'attente tant qu'aucune console n'est en service ; None dès qu'elle l'est. En service,
        l'afficheur de temps garde l'heure locale HH:MM:SS (demande de l'exploitant, 2026-10-20)."""
        if self.client is not None:
            self.adapter.waiting = None
            hms = time.strftime("%H%M%S", time.localtime(self.world.wallclock()))
            self.adapter.clock = " " + hms
            return
        code = WAIT_MESSAGES.get(self.state, "waiting")      # transport rouvert, console pas encore revue
        lang = self.world.lang(self.user)
        t = time.localtime(self.world.wallclock())
        date = time.strftime(DATE_FORMATS.get(lang, DATE_FORMATS["en"]), t)
        hms = time.strftime("%H:%M:%S", t)
        top = "Bobi.Studio  -  %s %s  -  %s  %s" % (
            self.world.text("lcd.product", lang), SERVICE_VERSION, date, hms)
        self.adapter.waiting = {"top": top, "bottom": self.world.text("lcd." + code, lang),
                                "clock": " %s%s%s" % (hms[0:2], hms[3:5], hms[6:8])}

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
            self._set_state(ST_NO_OPERATOR, str(self.cfg.get("operator_id") or ""))
            return
        if not self.cfg.get("console"):
            self._set_state(ST_NO_CONSOLE_SET)
            return
        c = self.world.resolve(self.cfg.get("console"))
        if not c:
            self._set_state(ST_NO_CONSOLE, str(self.cfg.get("console") or ""))
            return
        self.console = c
        self.client = self.world.client(c, self.user)
        self.meters = self.world.meters(self.client)
        self.adapter.set_catalog(self.world.catalog())
        lang = self.world.lang(self.user)
        self.adapter.param_hints = {k: self.world.text("lcd." + k, lang)
                                    for k in ("eq_select", "eq_none", "plugin_select", "plugin_none", "flash_pan", "flash_trim",
                                              "flash_send", "flash_eq1", "flash_eq2", "flash_plugin", "flash_scene_next",
                                              "flash_scene_prev", "flash_macro", "macro_busy", "macro_denied",
                                              "macro_missing")}
        try:
            self._load_doc()
        except Exception as e:
            self._lose_console(str(e))
            return
        self._set_state(ST_CONNECTED)

    def _refresh_rights(self):
        """Droits, monitoring de l'opérateur et disposition : tout ce qui peut changer côté serveur
        sans que le document change. Relu à chaque document et toutes les RIGHTS_REFRESH_S."""
        self.next_rights = self.world.now() + RIGHTS_REFRESH_S
        perms = self.world.perms(self.user)
        self.client.perms = perms
        self.adapter.writable = "plugins.operate" in perms
        op = self.world.operator()
        cid = self.cfg.get("id")
        try:
            mon = op.monitor(self.console, self.user) or {}
            self.adapter.set_operator_listen(mon.get("current"))
        except Exception as e:
            log.warning("ControlSurface[%s]: operator monitoring unreadable: %s", cid, e)
        try:
            whole = op.whole(self.console, self.user, self.adapter.n)
            arr = pick_arrangement(op.arrangements(self.console, self.user), self.layout_id) if self.layout_id else None
        except Exception as e:
            log.warning("ControlSurface[%s]: arrangements unreadable: %s", cid, e)
            return
        if self.layout_id and arr is None and not self.layout_warned:
            log.info("ControlSurface[%s]: arrangement %r not offered to the operator — following the whole console",
                     cid, self.layout_id)
        self.layout_warned = bool(self.layout_id and arr is None)
        self.layout_found = arr is not None or not self.layout_id
        self.adapter.set_arrangement(arr or whole, whole)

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
        self.adapter.load_doc(doc)
        self._refresh_rights()
        g = self.groups.get(self.group_key)
        self.adapter.set_mode(g["mode"], g["aux"], g.get("sub", 0))

    def _lose_console(self, err):
        self.client = None
        self.meters = None
        self.console = None
        self.next_rights = self.world.now() + RETRY_S
        self._set_state(ST_NO_CONSOLE, err)

    def _command(self, c):
        if c[0] == "select":
            if self.client is not None:
                try:
                    st = self.world.operator().select(self.console, self.user, c[1])
                    self.sel_seq = st.get("seq")
                except Exception as e:
                    log.warning("ControlSurface[%s]: selection not shared: %s", self.cfg.get("id"), e)
        elif c[0] == "shift":
            self.groups.shift(self.group_key, c[1], self.adapter.slot_count())
        elif c[0] == "mode":
            self.groups.update(self.group_key, mode=c[1], aux=c[2], sub=c[3] if len(c) > 3 else 0)
        elif c[0] == "goto":
            self.groups.update(self.group_key, offset=c[1])
        elif c[0] == "macro":
            h = self.adapter.param_hints
            ok, info = self.world.run_macro(c[1], self.user)
            if ok:
                self.adapter.show(h.get("flash_macro", "Macro|{name}").format(name=info))
            else:
                log.info("ControlSurface[%s]: F%d macro %s not run: %s", self.cfg.get("id"), c[2] + 1, c[1], info)
                self.adapter.show(h.get("macro_" + info, "Macro|" + info))

    def _read_macros(self):
        """LED des touches F à macro : allumée tant que la macro tourne (d'où qu'elle ait été lancée)."""
        self.adapter.macro_running = {i for i, k in enumerate(self.adapter.fkeys)
                                      if k.get("fn") == "macro" and k.get("macro") and self.world.macro_running(k["macro"])}

    def _sync_group(self):
        g = self.groups.get(self.group_key)
        if g["rev"] == self.group_rev:
            return
        self.group_rev = g["rev"]
        off = g["offset"] + self.index * self.adapter.n
        if off != self.adapter.offset:
            self.adapter.set_offset(off)
            self.meter_seq = None
        if (g["mode"], g["aux"], g.get("sub", 0)) != (self.adapter.mode, self.adapter.aux_bus, self.adapter.sub):
            try:
                self.adapter.set_mode(g["mode"], g["aux"], g.get("sub", 0))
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

    def wallclock(self):
        return time.time()

    def lang(self, user):
        """Langue des écrans : celle de l'opérateur, sinon celle de l'interface par défaut."""
        from app import i18n
        if (user or {}).get("lang") in i18n.LANG_CODES:
            return user["lang"]
        try:
            from app import settings as st
            g = st.get("ui_lang_default")
        except Exception:
            g = None
        return g if g in i18n.LANG_CODES else i18n.DEFAULT_LANG

    def text(self, key, lang):
        from app import i18n
        return i18n.t("service.control_surface." + key, lang)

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

    def catalog(self):
        """Catalogue des modules de la console (bornes des réglages EQ / Plug-in) — le fichier que son
        manifeste déclare (`param_tree.by_id.catalog`), lu comme le fait l'arbre des macros."""
        from app import plugins
        from app.param_tree_id import _load_catalog
        from .console_client import CONSOLE_TYPE
        m = plugins.get(CONSOLE_TYPE) or {}
        return _load_catalog(m.get("_dir"), ((m.get("param_tree") or {}).get("by_id") or {}).get("catalog"))

    def run_macro(self, mid, user):
        """Lance la macro `mid` au nom de l'opérateur, avec SES droits (mêmes règles que les routes de lancement :
        macro système = accès global ou publiée vers un projet où il est opérateur ; macro de projet = opérateur du
        projet). → (True, nom) ou (False, code : missing | denied | busy)."""
        from app import auth, macros
        from app.database import db_get_macro
        try:
            m = db_get_macro(int(mid))
        except (TypeError, ValueError):
            m = None
        if not m or not user:
            return False, "missing" if not m else "denied"
        if m.get("project_id") is None:
            pids = m.get("published_to") or []
            ok = auth.has_global_access(user) or any(
                auth.project_role_at_least(auth.project_role_for(p, user), "operator") for p in pids)
        else:
            ok = auth.project_role_at_least(auth.project_role_for(m["project_id"], user), "operator")
        if not ok:
            return False, "denied"
        run, err = macros.run_macro(m["id"], user=user.get("username"),
                                    allow_system_config="containers.deploy" in self.perms(user))
        return (True, m.get("name") or str(m["id"])) if run else (False, "busy")

    def macro_running(self, mid):
        from app import macros
        try:
            mid = int(mid)
        except (TypeError, ValueError):
            return False
        with macros._runs_lock:                 # lu à 10 Hz : l'indicateur seul, pas run_status() qui copie le journal
            run = macros._runs.get(mid)
        return bool(run and run.running)

    def perms(self, user):
        from app import auth
        return set(auth.ROLES.get((user or {}).get("role"), set()))

    def operator(self):
        from .sources import ConsoleOperatorSource
        return ConsoleOperatorSource()
