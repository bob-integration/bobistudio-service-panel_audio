# Bobi.Studio audio control surfaces

*[Version française](README.md)*

Drives the physical control surfaces of the [audio console](https://github.com/bob-integration/bobistudio-plugin-audio_console).
Submodule of [bobi.studio](https://github.com/bob-integration/bobistudio), mounted at `services/panel_audio/`.
It relies on [`services/audio`](https://github.com/bob-integration/bobistudio-service-audio).

## What it does

- **MCU and HUI protocols**, over the network (UDP) or USB MIDI: motorised faders, touch, buttons,
  encoders, meters and displays.
- **One surface = one console and one operator.** It acts with the operator's rights (console zones)
  and its pre-fade listen goes to the operator's monitoring.
- **Several surfaces** of the same operator can be chained (faders 1-8, 9-16…) or stay independent,
  chosen per surface.
- **Layouts**: a surface shows the pages of strips, buses and VCAs the operator has composed.
- **Profiles** provided: 8-motorised-fader surface and its 8-fader extension.

A surface targets the console by its slot, never by its container: a recreated console keeps its
surface. In high availability, only the active controller drives the surfaces.

## Setup

Settings › Protocols & Panels › Audio control surfaces: enable the service (off by default), then add
a surface and choose its profile, console and operator.

## License

GNU GPL v3 or later — see `LICENSE`.
