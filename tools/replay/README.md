# Replay

Re-forecast past days offline, as the integration would have forecast them that morning, and
score them against the meter. The sky map and the analog library are rebuilt from the
history available at 06:00 local; the archived weather stands in for the forecast weather, so the
weather error is out of the picture on purpose. What this measures is the learning.

    HA_HOST=homeassistant.local:8123 HA_TOKEN=... PRODUCTION=sensor.your_meter_energy ENTRY=your_entry_id \
      node tools/replay/fetch.mjs
    python tools/replay/replay.py --days 30

`fetch.mjs` writes everything in `data/`, which stays out of git: it holds your home's position. Check
`data/installation.json` before replaying, and add your inverter's limit (`inverter_max_kw`) if it has one.

To try an idea before writing it, change a constant of `analog.py` for one run:

    python tools/replay/replay.py --days 60 --set _W_ALT=3 --set _BANDWIDTH2=0.03

One roof proves nothing: what helps yours can hurt the next one. The weights in place were chosen on dozens of
installations of the [public benchmark](https://helios-ha.org/benchmark), and checked on others.
