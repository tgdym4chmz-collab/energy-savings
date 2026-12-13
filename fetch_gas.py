"""Daily gas usage and cost from Octopus, saved as daily totals only.

Smart gas meters report either kWh or cubic metres. Cubic metres are
converted to kWh with the standard UK formula:
    kWh = m3 x 1.02264 (volume correction) x calorific value / 3.6
"""
import json
import os
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc
START_DATE = datetime(2025, 10, 1, tzinfo=UTC)
OUTPUT_FILE = "data/octopus_gas.json"
BASE = "https://api.octopus.energy/v1"
CALORIFIC_VALUE = 39.5  # MJ per m3, a typical UK figure
M3_TO_KWH = 1.02264 * CALORIFIC_VALUE / 3.6

api_key = os.environ["OCTOPUS_API_KEY"]
account = os.environ["OCTOPUS_ACCOUNT_NUMBER"]
auth = (api_key, "")
now = datetime.now(UTC)


def parse(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def fmt(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_all(url, params=None, use_auth=True, soft=False):
    """Every page of results. Errors stay short so no private details
    reach the public logs."""
    rows = []
    while url:
        try:
            r = requests.get(
                url, params=params, auth=auth if use_auth else None, timeout=60
            )
        except requests.RequestException:
            if soft:
                return None
            raise SystemExit("Could not reach Octopus.")
        if r.status_code != 200:
            if soft:
                return None
            raise SystemExit(f"Octopus returned status {r.status_code}.")
        data = r.json()
        rows.extend(data.get("results", []))
        url = data.get("next")
        params = None
    return rows


class Rates:
    def __init__(self, rows):
        self.rows = sorted(rows, key=lambda row: row[0])
        self.starts = [row[0] for row in self.rows]

    def at(self, t):
        i = bisect_right(self.starts, t) - 1
        if i < 0:
            return None
        start, end, value = self.rows[i]
        if end is not None and t >= end:
            return None
        return value


def load_rates(tariff_code, kind, start, end):
    product = tariff_code[5:-2]
    url = f"{BASE}/products/{product}/gas-tariffs/{tariff_code}/{kind}/"
    params = {"period_from": fmt(start), "period_to": fmt(end), "page_size": 1500}
    rows = get_all(url, params, use_auth=False, soft=True) or []
    return Rates(
        [
            (
                parse(row["valid_from"]),
                parse(row["valid_to"]) if row.get("valid_to") else None,
                row["value_inc_vat"],
            )
            for row in rows
        ]
    )


def write(rows):
    os.makedirs("data", exist_ok=True)
    with open(OUTPUT_FILE, "w") as f:
        json.dump(rows, f, indent=2)


try:
    r = requests.get(f"{BASE}/accounts/{account}/", auth=auth, timeout=60)
except requests.RequestException:
    raise SystemExit("Could not reach Octopus.")
if r.status_code != 200:
    raise SystemExit(f"Octopus account lookup returned status {r.status_code}.")

points = [
    mp
    for prop in r.json().get("properties", [])
    for mp in prop.get("gas_meter_points", [])
    if any(
        parse(a["valid_from"]) <= now
        and (a.get("valid_to") is None or parse(a["valid_to"]) > now)
        for a in mp.get("agreements", [])
    )
]
print(f"Gas meter points in use: {len(points)}")
if not points:
    write([])
    raise SystemExit(0)

raw = defaultdict(float)
pence = defaultdict(float)
standing = defaultdict(float)
unpriced = 0
readings = {}

for mp in points:
    agreements = []
    for a in mp.get("agreements", []):
        start = max(parse(a["valid_from"]), START_DATE)
        end = min(parse(a["valid_to"]) if a.get("valid_to") else now, now)
        if end <= start:
            continue
        code = a["tariff_code"]
        agreements.append(
            {
                "start": start,
                "end": end,
                "unit": load_rates(code, "standard-unit-rates", start, end),
                "standing": load_rates(code, "standing-charges", start, end),
            }
        )
        print(f"Gas agreement {code[5:-2]} {start.date()} to {end.date()}")

    for meter in mp.get("meters", []):
        url = (
            f"{BASE}/gas-meter-points/{mp['mprn']}"
            f"/meters/{meter.get('serial_number')}/consumption/"
        )
        params = {
            "period_from": fmt(START_DATE),
            "period_to": fmt(now),
            "page_size": 25000,
            "order_by": "period",
        }
        for row in get_all(url, params, soft=True) or []:
            readings[row["interval_start"]] = row["consumption"]

    def find(t):
        for a in agreements:
            if a["start"] <= t < a["end"]:
                return a
        return None

    # Work out the units: a home's annual gas use is roughly 8,000 to
    # 15,000 kWh, which is about 700 to 1,350 cubic metres
    total = sum(readings.values())
    days = len({parse(k).astimezone(LONDON).date() for k in readings}) or 1
    in_m3 = total / days * 365 < 3000
    factor = M3_TO_KWH if in_m3 else 1.0
    print(f"Gas readings: {len(readings)} over {days} days, units: "
          f"{'cubic metres (converted to kWh)' if in_m3 else 'kWh'}")

    days_seen = set()
    for start_text, value in readings.items():
        t = parse(start_text)
        day = t.astimezone(LONDON).date().isoformat()
        days_seen.add(day)
        kwh = value * factor
        raw[day] += kwh
        a = find(t)
        rate = a["unit"].at(t) if a else None
        if rate is None:
            unpriced += 1
        else:
            pence[day] += kwh * rate

    for day in days_seen:
        midnight = datetime.fromisoformat(day).replace(tzinfo=LONDON)
        a = find(midnight)
        charge = a["standing"].at(midnight) if a else None
        if charge is not None:
            standing[day] += charge

print(f"Gas readings without a price: {unpriced}")

today = datetime.now(LONDON).date().isoformat()
rows = [
    {
        "date": day,
        "gas_kwh": round(raw[day], 3),
        "gas_cost_gbp": round(pence[day] / 100, 2),
        "gas_standing_gbp": round(standing[day] / 100, 2),
    }
    for day in sorted(raw)
    if day != today
]
write(rows)
print(f"Saved {len(rows)} gas days.")
