// Pull the replay's inputs from a Home Assistant instance over its websocket API, on Node's built-in
// WebSocket: the production meter's hourly energy and the seven weather fields the integration
// archives. Writes production.json, weather.json and installation.json in data/, next to this file.
//
//   HA_HOST=homeassistant.local:8123 HA_TOKEN=... PRODUCTION=sensor.your_meter_energy ENTRY=01ABC... node tools/replay/fetch.mjs
//
// ENTRY is the config entry's id, the last part of the address of the integration's page once opened.
import { haCall } from "./ha-ws.mjs";
import fs from "node:fs";
import path from "node:path";
const here = path.dirname(new URL(import.meta.url).pathname);
const production = process.env.PRODUCTION;
const entry = process.env.ENTRY?.toLowerCase();
if (!process.env.HA_TOKEN || !production || !entry) { console.error("HA_TOKEN, PRODUCTION and ENTRY are required"); process.exit(1); }
const days = Number(process.env.DAYS ?? 75);
const end = new Date(); const start = new Date(end.getTime() - days * 86400e3);
const common = { type: "recorder/statistics_during_period", start_time: start.toISOString(), end_time: end.toISOString(), period: "hour" };
const prod = await haCall({ ...common, statistic_ids: [production], types: ["change"], units: { energy: "kWh" } });
fs.mkdirSync(path.join(here, "data"), { recursive: true });
fs.writeFileSync(path.join(here, "data", "production.json"), JSON.stringify((prod[production] ?? []).map((r) => [r.start, r.end, r.change])));
const fields = ["cloud_cover", "ghi", "direct", "diffuse", "temperature", "wind_speed", "snow_depth"];
const prefix = `helios_forecast:${entry}_`;
const wx = await haCall({ ...common, statistic_ids: fields.map((f) => prefix + f), types: ["mean"] });
const out = {};
for (const [id, rows] of Object.entries(wx)) out[id.replace(prefix, "")] = rows.map((r) => [r.start, r.mean]);
// The panels, to be checked by hand: the layout command gives the geometry, not the inverter's limit.
const { lines, home } = await haCall({ type: "helios_forecast/layout", entry_id: process.env.ENTRY });
const { time_zone } = await haCall({ type: "get_config" });
fs.writeFileSync(path.join(here, "data", "installation.json"), JSON.stringify({ latitude: home.lat, longitude: home.lon, time_zone, inverter_max_kw: null, arrays: lines.map((l) => ({ tilt: l.tilt, azimuth: l.azimuth, kwp: l.kwp, tracker: l.tracker ?? "none" })) }, null, 2));
fs.writeFileSync(path.join(here, "data", "weather.json"), JSON.stringify(out));
console.log(`production: ${(prod[production] ?? []).length} hours | weather: ${Object.values(out).map((v) => v.length).join("/")} hours`);
