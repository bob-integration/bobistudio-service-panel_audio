# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
# Auteur : Cyril Mazouer, pour le compte de BOBI SAS
# Distribué sous licence GNU GPL v3 (ou ultérieure) ; voir le fichier LICENSE.

"""Sources ABSTRAITES dont le contrat n'est pas encore posé côté console (2026-10-17).

Décisions de l'exploitant (2026-10-17), contrats à venir de la session Audio :
  - MONITORING DE L'OPÉRATEUR : un lien opérateur → monitoring tenu CÔTÉ SERVEUR, que la surface
    suit d'elle-même. Tant qu'il n'existe pas, `NullMonitorSource` ne sait rien et la résolution
    (adapter.resolve_listen) retombe sur la surcharge de la surface, puis sur le premier monitoring ;
  - DISPOSITIONS : l'ordre et les pages des tranches, comme les « Dispositions » de l'interface
    (générales, ou propres à un opérateur). `NullDispositionSource` n'en connaît aucune : la surface
    suit la disposition générale (toutes les tranches dans l'ordre du document).

À FAIRE quand les contrats arrivent : une sous-classe par source, inscrite dans RealWorld
(session.py) — rien d'autre ne change, l'adaptateur ne connaît que les formes ci-dessous.

Formes :
  monitor  : listen_for(console, user, doc) → id d'un bus d'écoute, ou None
  layouts  : list_for(console, user) → [{id, name, scope: "global"|"user"}]
             get(console, user, layout_id, doc) → {id, pages: [[id de tranche, …], …]} ou None
`console` = le conteneur (dict), `user` = l'opérateur (dict), `doc` = le document vivant.
"""


class MonitorSource:
    def listen_for(self, console, user, doc):
        raise NotImplementedError


class NullMonitorSource(MonitorSource):
    def listen_for(self, console, user, doc):
        return None


class FakeMonitorSource(MonitorSource):
    """Faux : {user id: id du bus d'écoute}."""

    def __init__(self, by_user=None):
        self.by_user = dict(by_user or {})

    def listen_for(self, console, user, doc):
        return self.by_user.get((user or {}).get("id"))


class DispositionSource:
    def list_for(self, console, user):
        raise NotImplementedError

    def get(self, console, user, layout_id, doc):
        raise NotImplementedError


class NullDispositionSource(DispositionSource):
    def list_for(self, console, user):
        return []

    def get(self, console, user, layout_id, doc):
        return None


class FakeDispositionSource(DispositionSource):
    """Faux : {layout_id: {id, name, scope, pages, user_id?}} ; une disposition d'opérateur
    (`user_id`) n'est rendue qu'à cet opérateur."""

    def __init__(self, layouts=None):
        self.layouts = dict(layouts or {})

    def _visible(self, lay, user):
        return lay.get("user_id") in (None, (user or {}).get("id"))

    def list_for(self, console, user):
        return [{"id": k, "name": v.get("name") or k, "scope": "user" if v.get("user_id") else "global"}
                for k, v in self.layouts.items() if self._visible(v, user)]

    def get(self, console, user, layout_id, doc):
        lay = self.layouts.get(layout_id)
        return dict(lay, id=layout_id) if lay and self._visible(lay, user) else None
