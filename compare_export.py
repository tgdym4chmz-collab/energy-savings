"""One-off: what your real exports would have earned on each Octopus
export tariff. Prints totals only, never meter numbers or account details.

Scenarios
  actual      Outgoing Octopus, as billed (flat rate)
  prime_same  Prime Outgoing at the same export times (16p 4pm-7pm, 9p otherwise)
  agile_same  Agile Outgoing at the same export times
  prime_best  Prime with the battery moving as much export as it can into 4pm-7pm
  agile_best  Agile with the battery moving exports into each day's best half hours
The "best" figures are upper limits: they assume the battery always had
the energy to export at the best moment, up to the inverter's limit.
"""
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

BASE = "https://api.octopus.energy/v1"
LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc
BATTERY_DAY = datetime(2026, 9, 15, tzinfo=LONDON)
MAX_EXPORT_PER_HALF_HOUR = 2.5  # kWh: a 5 kW inverter for 30 minutes
PRIME_PEAK, PRIME_OFF = 16.0, 9.0  # p/kWh, from octopus.energy/export

api_key = os.environ["OCTOPUS_API_KEY"]
account = os.environ["OCTOPUS_ACCOUNT_NUMBER"]
auth = (api_key, "")
now = datetime.now(UTC)


def parse(t):
    return datetime.fromisoformat(t.replace("Z", "+00:00"))


def fmt(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_all(url, params=None, use_auth=True):
    rows = []
    while url:
        r = requests.get(url, params=params, auth=auth if use_auth else None, timeout=60)
        if r.status_code != 200:
            raise SystemExit(f"Octopus returned status {r.status_code}.")
        d = r.json()
        rows.extend(d.get("results", []))
        url, params = d.get("next"), None
    return rows


r = requests.get(f"{BASE}/accounts/{account}/", auth=auth, timeout=60)
if r.status_code != 200:
    raise SystemExit(f"Account lookup returned status {r.status_code}.")
export_mp = None
for prop in r.json().get("properties", []):
    for mp in prop.get("electricity_meter_points", []):
        if mp.get("is_export") and any(a.get("valid_to") is None or parse(a["valid_to"]) > now
                                       for a in mp.get("agreements", [])):
            export_mp = mp
if not export_mp:
    raise SystemExit("No export meter found.")

current = max(export_mp["agreements"], key=lambda a: a["valid_from"])
region = current["tariff_code"][-1]
print(f"Current export tariff: {current['tariff_code'][5:-2]}, region {region}")

start = (datetime.fromisoformat(os.environ["START_DATE"]).replace(tzinfo=LONDON)
         if os.environ.get("START_DATE") else BATTERY_DAY).astimezone(UTC)
print(f"From {start.astimezone(LONDON).date()}")

# Actual export readings, half hourly
readings = {}
for meter in export_mp.get("meters", []):
    url = (f"{BASE}/electricity-meter-points/{export_mp['mpan']}"
           f"/meters/{meter.get('serial_number')}/consumption/")
    for row in get_all(url, {"period_from": fmt(start), "period_to": fmt(now),
                             "page_size": 25000, "order_by": "period"}):
        readings[parse(row["interval_start"]).astimezone(UTC)] = row["consumption"]
print(f"Export half hours read: {len(readings)}")


def rates_for(tariff_code):
    product = tariff_code[5:-2]
    url = f"{BASE}/products/{product}/electricity-tariffs/{tariff_code}/standard-unit-rates/"
    rows = get_all(url, {"period_from": fmt(start), "period_to": fmt(now), "page_size": 1500},
                   use_auth=False)
    out = []
    for row in rows:
        out.append((parse(row["valid_from"]).astimezone(UTC),
                    parse(row["valid_to"]).astimezone(UTC) if row.get("valid_to") else None,
                    row["value_inc_vat"]))
    out.sort()
    return out


def rate_at(rates, t):
    for s, e, v in reversed(rates):
        if s <= t and (e is None or t < e):
            return v
    return None


# Actual rates from your export agreements
actual_rates = []
for a in export_mp["agreements"]:
    actual_rates += rates_for(a["tariff_code"])
actual_rates.sort()

# Agile Outgoing: find the current product
products = get_all(f"{BASE}/products/", {"brand": "OCTOPUS_ENERGY", "page_size": 100}, use_auth=False)
agile_codes = [p["code"] for p in products if p["code"].startswith("AGILE-OUTGOING")]
print("Agile Outgoing products found:", agile_codes)
agile = []
agile_by_t = {}
if agile_codes:
    agile = rates_for(f"E-1R-{agile_codes[0]}-{region}")
    for s, e, v in agile:
        agile_by_t[s] = v
print(f"Agile half-hour prices read: {len(agile_by_t)}")


def prime_rate(t):
    local = t.astimezone(LONDON)
    return PRIME_PEAK if 16 <= local.hour < 19 else PRIME_OFF


totals = defaultdict(lambda: defaultdict(float))
days = defaultdict(list)
missing_agile = 0
for t, kwh in readings.items():
    month = t.astimezone(LONDON).strftime("%Y-%m")
    day = t.astimezone(LONDON).date()
    days[day].append(t)
    a = rate_at(actual_rates, t) or 0
    totals[month]["kwh"] += kwh
    totals[month]["actual"] += kwh * a / 100
    totals[month]["prime_same"] += kwh * prime_rate(t) / 100
    ag = agile_by_t.get(t)
    if ag is None:
        missing_agile += 1
        ag = 0
    totals[month]["agile_same"] += kwh * ag / 100


def best(day_slots, price_of, kwh_total):
    """Fill the best-priced half hours first, up to the inverter limit."""
    earned, left = 0.0, kwh_total
    for t in sorted(day_slots, key=price_of, reverse=True):
        if left <= 0:
            break
        take = min(MAX_EXPORT_PER_HALF_HOUR, left)
        earned += take * price_of(t) / 100
        left -= take
    return earned


for day, slots in days.items():
    month = day.strftime("%Y-%m")
    kwh = sum(readings[t] for t in slots)
    totals[month]["prime_best"] += best(slots, prime_rate, kwh)
    totals[month]["agile_best"] += best(slots, lambda t: agile_by_t.get(t, 0), kwh)

credits = {}
if os.path.exists("data/octopus_credits.json"):
    for c in json.load(open("data/octopus_credits.json")):
        if c["date"] >= "2026-09-15":
            credits.setdefault(c["date"][:7], 0)
            credits[c["date"][:7]] += c.get("charge_pack", 0)

print(f"Half hours without an Agile price: {missing_agile}")
keys = ["kwh", "actual", "prime_same", "prime_best", "agile_same", "agile_best"]
print("month   " + "  ".join(f"{k:>10}" for k in keys) + "  chargepack")
grand = defaultdict(float)
for m in sorted(totals):
    row = totals[m]
    for k in keys:
        grand[k] += row[k]
    grand["charge_pack"] += credits.get(m, 0)
    print(f"{m}  " + "  ".join(f"{row[k]:10.2f}" for k in keys) + f"  {credits.get(m, 0):10.2f}")
print("TOTAL    " + "  ".join(f"{grand[k]:10.2f}" for k in keys) + f"  {grand['charge_pack']:10.2f}")

# Typical Agile export prices by time of day, to show the shape
by_hour = defaultdict(list)
for t, v in agile_by_t.items():
    by_hour[t.astimezone(LONDON).hour].append(v)
print("Average Agile export price by hour (p):",
      {h: round(sum(v) / len(v), 1) for h, v in sorted(by_hour.items())})
share_peak = sum(kwh for t, kwh in readings.items() if 16 <= t.astimezone(LONDON).hour < 19)
print(f"Share of your exports already in 4pm-7pm: {share_peak / max(grand['kwh'], 1) * 100:.0f}%")
