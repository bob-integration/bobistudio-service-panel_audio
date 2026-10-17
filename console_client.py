# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Client HTTP d'UNE console, au nom d'UN opérateur.

Joint le conteneur en direct sur son port de contrôle (:8082) avec les en-têtes d'agent, comme le
font l'AFV et les déclencheurs « fader start » — pas par le proxy Flask, qui exige une session
navigateur. Le proxy appliquait les DROITS ; on les applique donc ICI, avec la même fonction que lui
(app/plugin_zones.filter_request) et les permissions de l'OPÉRATEUR RATTACHÉ (jamais celles du
service) : une surface ne peut rien que son opérateur ne pourrait à l'écran.

Après chaque écriture, `plugin_persist.after_post` : un réglage posé à la surface doit survivre à un
redémarrage de la console autant qu'un réglage posé à la souris (lots par paquets, cf. ce module).
"""
import json
import logging

log = logging.getLogger(__name__)

CONSOLE_TYPE = "audio_console"
DOC_PARAM = "console"
READ_TIMEOUT_S = 0.4
DOC_TIMEOUT_S = 2.0
WRITE_TIMEOUT_S = 1.0
OPERATE_PERMISSION = "plugins.operate"      # ce que le proxy exige pour un POST de plugin


class ConsoleUnavailable(Exception):
    pass


def resolve_console(ref):
    """Référence de console → conteneur (dict) ou None. Même convention opaque que l'AFV :
    "role:<clé d'emplacement>" (3e barreau, survit au REMPLACEMENT) ou "uuid:<instance_uuid>"."""
    from app.database import db_container_by_instance, db_role_get_by_key
    kind, _, val = str(ref or "").partition(":")
    if kind == "role" and val:
        val = (db_role_get_by_key(val) or {}).get("instance_uuid")
    elif kind != "uuid":
        return None
    c = db_container_by_instance(val) if val else None
    if not c:
        return None
    dc = c.get("deploy_config")
    try:
        dc = json.loads(dc) if isinstance(dc, str) else (dc or {})
    except ValueError:
        dc = {}
    return c if dc.get("type") == CONSOLE_TYPE else None


def operator_rights(user, vmid):
    """(permissions, zones attribuées, restreint) de l'opérateur sur cette console."""
    from app import auth, plugin_zones
    perms = set(auth.ROLES.get((user or {}).get("role"), set()))
    if not user:
        return perms, set(), True
    mine = plugin_zones.granted_zones(plugin_zones.scope_of(vmid), user["id"])
    return perms, mine, bool(mine)


class ConsoleClient:
    def __init__(self, container, user):
        from app import plugins
        self.c = container
        self.vmid = container["vmid"]
        self.user = user or None
        self.manifest = plugins.get(CONSOLE_TYPE) or {}
        self.port = int(((self.manifest.get("control") or {}).get("port")) or 8082)
        self.perms = set()
        self.doc = {}                           # dernier document lu (zones comprises) : base du filtre
        self.refused = 0

    # ── transport HTTP ──
    def _url(self, path):
        from app.addressing import get_container_ip
        ip = get_container_ip(self.vmid)
        if not ip:
            raise ConsoleUnavailable("no IP for console #%s" % self.vmid)
        return "http://%s:%d%s" % (ip, self.port, path)

    def _headers(self):
        from app.deploy import agent_headers
        try:
            return agent_headers(self.vmid)
        except Exception:
            return {}

    def _get(self, path, timeout):
        import requests
        try:
            r = requests.get(self._url(path), headers=self._headers(), timeout=timeout)
            return r.json()
        except ConsoleUnavailable:
            raise
        except Exception as e:
            raise ConsoleUnavailable("GET %s: %s" % (path.split("?")[0], e))

    def _post(self, path, body):
        import requests
        try:
            r = requests.post(self._url(path), json=body, headers=self._headers(), timeout=WRITE_TIMEOUT_S)
        except Exception as e:
            raise ConsoleUnavailable("POST %s: %s" % (path, e))
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {}

    # ── lectures ──
    def get_doc(self):
        d = self._get("/doc?live=1", DOC_TIMEOUT_S)
        if isinstance(d, dict):
            self.doc = d
        return d

    def get_faders(self):
        return self._get("/doc?faders=1", READ_TIMEOUT_S)

    def get_meters(self, ids, step=0.5):
        return self._get("/meters?ids=%s&step=%s" % (",".join(ids), step), READ_TIMEOUT_S)

    # ── écritures (droits de l'opérateur) ──
    def write(self, writes):
        """[("set", path, value) | ("mute", id, on)] → nombre d'écritures appliquées.
        Les /set partent en UN lot ; un refus de zone est journalisé, jamais avalé."""
        if not writes:
            return 0
        if OPERATE_PERMISSION not in self.perms:
            self.refused += len(writes)
            log.warning("ControlSurface: console #%s — %d write(s) dropped: operator lacks %s",
                        self.vmid, len(writes), OPERATE_PERMISSION)
            return 0
        sets = {}
        for w in writes:
            if w[0] == "set":
                sets[w[1]] = w[2]                # dernier geste gagne (coalescence par chemin)
        done = 0
        if sets:
            done += self._send("/set", {"sets": [{"path": p, "value": v} for p, v in sets.items()]})
        for w in writes:
            if w[0] == "mute":
                done += self._send("/mute", {"id": w[1], "on": bool(w[2])})
        return done

    def _send(self, endpoint, body):
        from app import plugin_zones, plugin_persist
        allowed, refused, err = plugin_zones.filter_request(
            self.vmid, self.manifest, self.user, endpoint, body, perms=self.perms, doc=self.doc)
        if refused:
            self.refused += len(refused)
            log.warning("ControlSurface: console #%s — refused by zones for operator %s: %s",
                        self.vmid, (self.user or {}).get("username"), refused)
        if err or allowed is None:
            return 0
        code, resp = self._post(endpoint, allowed)
        if code != 200:
            log.warning("ControlSurface: console #%s %s -> HTTP %s %s", self.vmid, endpoint, code,
                        (resp or {}).get("error") or "")
            return 0
        try:
            plugin_persist.after_post(self.vmid, self.manifest, endpoint, code)
        except Exception as e:
            log.debug("ControlSurface: persist after %s: %s", endpoint, e)
        items = allowed.get("sets") if isinstance(allowed.get("sets"), list) else [allowed]
        return len(items)
