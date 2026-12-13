"""Solar, battery and house figures from the AlphaESS Open API.

Publishes daily totals only, to data/alpha_daily.json.
Half-hourly house use goes to .cache/ (kept in GitHub's private build
cache, never committed) so the savings can be priced half hour by half hour.
"""
import hashlib
import json
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

BASE = "https://openapi.alphaess.com/api"
LONDON = ZoneInfo("Europe/London")
FIRST_DAY = date(2026, 8, 1)  # before the install, so nothing is missed
REFRESH_DAYS = 3  # re-fetch the most recent days, which can still change
DAILY_FILE = "data/alpha_daily.json"
CACHE_DIR = ".cache/alpha_halfhour_v2"

app_id = os.environ["ALPHA_APP_ID"]
app_secret = os.environ["ALPHA_APP_SECRET"]
serial = os.environ["ALPHA_SERIAL"]


def call(path, params, retries=3):
    """One API call. Messages never include the serial or keys."""
    for attempt in range(retries):
        ts = str(int(time.time()))
        headers = {
            "appId": app_id,
            "timeStamp": ts,
            "sign": hashlib.sha512((app_id + app_secret + ts).encode()).hexdigest(),
        }
        try:
            r = requests.get(f"{BASE}/{path}", params=params, headers=headers, timeout=60)
        except requests.RequestException:
            time.sleep(5)
            continue
        if r.status_code != 200:
            print(f"{path}: HTTP {r.status_code}")
            time.sleep(5)
            continue
        body = r.json()
        if body.get("code") == 200 or body.get("msg") == "Success":
            return body.get("data")
        print(f"{path}: AlphaESS code {body.get('code')}")
        time.sleep(5 * (attempt + 1))
    return None


def num(d, key):
    v = d.get(key) if d else None
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


# Load what is already saved
daily = {}
if os.path.exists(DAILY_FILE):
    with open(DAILY_FILE) as f:
        daily = {row["date"]: row for row in json.load(f)}
os.makedirs(CACHE_DIR, exist_ok=True)

today = datetime.now(LONDON).date()
yesterday = today - timedelta(days=1)
refresh_from = yesterday - timedelta(days=REFRESH_DAYS - 1)

# Check the connection once before the loop
if call("getEssList", {}) is None:
    raise SystemExit("AlphaESS rejected the request. Check the ALPHA_ secrets.")

fields_logged = False
fetched = 0
d = FIRST_DAY
while d <= yesterday:
    key = d.isoformat()
    cache_file = f"{CACHE_DIR}/{key}.json"
    have_daily = key in daily
    have_cache = os.path.exists(cache_file)
    if have_daily and have_cache and d < refresh_from:
        d += timedelta(days=1)
        continue

    energy = call("getOneDateEnergyBySn", {"sysSn": serial, "queryDate": key})
    power = call("getOneDayPowerBySn", {"sysSn": serial, "queryDate": key})
    fetched += 1
    time.sleep(1)

    if not fields_logged and power:
        # Field names only, never values or serials
        p_keys = sorted(k for k in power[0] if k != "sysSn")
        print("5-minute power fields:", p_keys)
        fields_logged = True

    solar = num(energy, "epv")
    grid_in = num(energy, "eInput")
    grid_out = num(energy, "eOutput")
    charge = num(energy, "eCharge")
    discharge = num(energy, "eDischarge")
    grid_charge = num(energy, "eGridCharge")
    house = solar + grid_in + discharge - grid_out - charge

    if energy and (solar or grid_in or charge or discharge):
        daily[key] = {
            "date": key,
            "solar_kwh": round(solar, 2),
            "house_kwh": round(max(house, 0), 2),
            "grid_import_kwh": round(grid_in, 2),
            "grid_export_kwh": round(grid_out, 2),
            "battery_charge_kwh": round(charge, 2),
            "battery_discharge_kwh": round(discharge, 2),
            "battery_grid_charge_kwh": round(grid_charge, 2),
            "ev_charger_kwh": round(num(energy, "eChargingPile"), 2),
        }

    # Half-hourly energy from the 5-minute power readings (watts). Every
    # numeric field is kept, split into its positive and negative parts.
    if power:
        halves = defaultdict(lambda: defaultdict(float))
        for p in power:
            stamp = p.get("uploadTime")
            if not stamp:
                continue
            local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=LONDON)
            slot = local.replace(minute=0 if local.minute < 30 else 30, second=0).isoformat()
            for k, v in p.items():
                if k in ("sysSn", "uploadTime", "cbat"):
                    continue
                w = num(p, k)
                halves[slot][k + "+"] += max(w, 0) * 5 / 60 / 1000
                halves[slot][k + "-"] += max(-w, 0) * 5 / 60 / 1000
        with open(cache_file, "w") as f:
            json.dump({s: {k: round(v, 4) for k, v in f_.items()} for s, f_ in halves.items()}, f)

        # Daily sums per field next to the inverter's own daily totals, so
        # the field meanings can be checked. Totals only, no serials.
        if key == (yesterday - timedelta(days=1)).isoformat():
            sums = defaultdict(float)
            for f_ in halves.values():
                for k, v in f_.items():
                    sums[k] += v
            print("Check day 5-minute sums (kWh):", {k: round(v, 1) for k, v in sorted(sums.items()) if v > 0.05})
            print("Check day daily totals (kWh):", {k: round(num(energy, k), 1) for k in ("epv", "eInput", "eOutput", "eCharge", "eDischarge", "eGridCharge")})

    d += timedelta(days=1)

rows = [daily[k] for k in sorted(daily)]
os.makedirs("data", exist_ok=True)
with open(DAILY_FILE, "w") as f:
    json.dump(rows, f, indent=2)
print(f"Fetched {fetched} days from AlphaESS. Saved {len(rows)} days in total.")
