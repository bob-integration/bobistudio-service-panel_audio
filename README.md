# Surfaces de contrôle audio de Bobi.Studio

*[English version](README.en.md)*

Pilote les surfaces de contrôle physiques de la [console audio](https://github.com/bob-integration/bobistudio-plugin-audio_console).
Sous-module de [bobi.studio](https://github.com/bob-integration/bobistudio), monté sur `services/panel_audio/`.
Il s'appuie sur [`services/audio`](https://github.com/bob-integration/bobistudio-service-audio).

## Ce que ça fait

- **Protocoles MCU et HUI**, par le réseau (UDP) ou en USB MIDI : faders motorisés, toucher, boutons,
  encodeurs, vu-mètres et afficheurs.
- **Une surface = une console et un opérateur.** Elle agit avec les droits de l'opérateur (zones de la
  console) et sa pré-écoute part dans son monitoring.
- **Plusieurs surfaces** d'un même opérateur peuvent s'enchaîner (faders 1-8, 9-16…) ou rester
  indépendantes, au choix par surface.
- **Répartitions** : une surface affiche les pages de tranches, bus et VCA que l'opérateur a composées.
- **Profils** fournis : surface 8 faders motorisés et son extension 8 faders.

La surface vise la console par son emplacement, jamais par son conteneur : une console recréée
garde sa surface. En haute disponibilité, seul le contrôleur actif pilote les surfaces.

## Réglage

Réglages › Protocoles & Pupitres › Surfaces de contrôle audio : activer le service (éteint par défaut),
puis ajouter une surface et choisir son profil, sa console et son opérateur.

## Licence

GNU GPL v3 ou ultérieure — voir `LICENSE`.
