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
OUTPUT_FILE = "data/octopus_money.json"
BASE = "https://api.octopus.energy/v1"

api_key = os.environ["OCTOPUS_API_KEY"]
account = os.environ["OCTOPUS_ACCOUNT_NUMBER"]
auth = (api_key, "")
now = datetime.now(UTC)


def parse(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def fmt(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_all(url, params=None, use_auth=True, soft=False):
    """Fetch every page of results. Errors stay short so no private
    details ever reach the public logs."""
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
    """A list of prices, each valid for a period of time."""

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
    if not tariff_code.startswith("E-1R-"):
        raise SystemExit("This tariff type is not supported yet.")
    product = tariff_code[5:-2]
    url = f"{BASE}/products/{product}/electricity-tariffs/{tariff_code}/{kind}/"
    params = {"period_from": fmt(start), "period_to": fmt(end), "page_size": 1500}
    rows = get_all(url, params, use_auth=False)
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


def load_agreements(mp, is_export):
    agreements = []
    for a in mp.get("agreements", []):
        start = max(parse(a["valid_from"]), START_DATE)
        end = parse(a["valid_to"]) if a.get("valid_to") else now
        end = min(end, now)
        if end <= start:
            continue
        code = a["tariff_code"]
        unit = load_rates(code, "standard-unit-rates", start, end)
        day_rates = night_rates = None
        if not unit.rows:
            # Day/night tariffs (such as the newer Intelligent Octopus Go
            # products) publish separate day and night rate lists
            day_rates = load_rates(code, "day-unit-rates", start, end)
            night_rates = load_rates(code, "night-unit-rates", start, end)
        agreements.append(
            {
                "start": start,
                "end": end,
                "unit": unit,
                "day": day_rates,
                "night": night_rates,
                "standing": None
                if is_export
                else load_rates(code, "standing-charges", start, end),
            }
        )
        # Safe summary: public product name and counts only
        print(
            f"Agreement {code[5:-2]} {start.date()} to {end.date()}: "
            f"{len(unit.rows)} standard, "
            f"{len(day_rates.rows) if day_rates else 0} day, "
            f"{len(night_rates.rows) if night_rates else 0} night rate rows"
        )
    return agreements


def unit_rate(agreement, t):
    """Price in pence per kWh for the half hour starting at t."""
    if agreement.get("day") and agreement.get("night"):
        local = t.astimezone(LONDON)
        minutes = local.hour * 60 + local.minute
        # The cheap night window is 23:30 to 05:30 UK local time
        is_night = minutes >= 23 * 60 + 30 or minutes < 5 * 60 + 30
        return agreement["night" if is_night else "day"].at(t)
    return agreement["unit"].at(t)


def find_agreement(agreements, t):
    for a in agreements:
        if a["start"] <= t < a["end"]:
            return a
    return None


def load_readings(mp):
    readings = {}
    for meter in mp.get("meters", []):
        url = (
            f"{BASE}/electricity-meter-points/{mp['mpan']}"
            f"/meters/{meter.get('serial_number')}/consumption/"
        )
        params = {
            "period_from": fmt(START_DATE),
            "period_to": fmt(now),
            "page_size": 25000,
            "order_by": "period",
        }
        rows = get_all(url, params, soft=True)
        for row in rows or []:
            readings[row["interval_start"]] = row["consumption"]
    return readings


# Find the meters on your account that are currently in use
try:
    r = requests.get(f"{BASE}/accounts/{account}/", auth=auth, timeout=60)
except requests.RequestException:
    raise SystemExit("Could not reach Octopus.")
if r.status_code != 200:
    raise SystemExit(f"Octopus account lookup returned status {r.status_code}.")

points = []
for prop in r.json().get("properties", []):
    for mp in prop.get("electricity_meter_points", []):
        if any(
            parse(a["valid_from"]) <= now
            and (a.get("valid_to") is None or parse(a["valid_to"]) > now)
            for a in mp.get("agreements", [])
        ):
            points.append(mp)

print(
    f"Meter points in use: {len(points)} "
    f"({sum(1 for p in points if p.get('is_export'))} export)"
)

import_kwh = defaultdict(float)
import_pence = defaultdict(float)
standing_pence = defaultdict(float)
export_kwh = defaultdict(float)
export_pence = defaultdict(float)

for mp in points:
    is_export = bool(mp.get("is_export"))
    agreements = load_agreements(mp, is_export)
    readings = load_readings(mp)
    if not is_export:
        import_agreements = agreements
        import_readings = {parse(k): v for k, v in readings.items()}
    else:
        export_agreements = agreements
    kwh_total = export_kwh if is_export else import_kwh
    pence_total = export_pence if is_export else import_pence
    days_seen = set()
    unpriced = 0

    for start_text, consumption in readings.items():
        t = parse(start_text)
        day = t.astimezone(LONDON).date().isoformat()
        days_seen.add(day)
        kwh_total[day] += consumption
        agreement = find_agreement(agreements, t)
        rate = unit_rate(agreement, t) if agreement else None
        if rate is not None:
            pence_total[day] += consumption * rate
        else:
            unpriced += 1

    print(
        f"{'Export' if is_export else 'Import'} readings: {len(readings)}, "
        f"without a price: {unpriced}"
    )

    if not is_export:
        for day in days_seen:
            midnight = datetime.fromisoformat(day).replace(tzinfo=LONDON)
            agreement = find_agreement(agreements, midnight)
            if agreement and agreement["standing"]:
                charge = agreement["standing"].at(midnight)
                if charge is not None:
                    standing_pence[day] += charge

# What the house would have paid with no panels and no battery: every
# half hour of house use (from the AlphaESS inverter) bought from the
# grid at the import price for that half hour
#
# The Tesla charger is outside the inverter, so in each half hour:
#   car charging = Octopus import minus what the inverter drew from the grid
# Intelligent Octopus Go bills car charging at the night rate whenever it
# happens, so that part is priced at the night rate.
no_solar_pence = defaultdict(float)
# Panels alone, no battery: solar covers the house when it can, the rest is
# bought at the import rate and any surplus sold at the export rate
panels_only_pence = defaultdict(float)
house_import_pence = defaultdict(float)
ev_kwh = defaultdict(float)
ev_pence = defaultdict(float)
alpha_days = set()
CACHE_DIR = ".cache/alpha_halfhour_v2"


def ev_rate(agreement, t):
    if agreement.get("night"):
        return agreement["night"].at(t)
    return unit_rate(agreement, t)


if os.path.isdir(CACHE_DIR) and "import_agreements" in globals():
    for name in sorted(os.listdir(CACHE_DIR)):
        day = name[:-5]
        with open(os.path.join(CACHE_DIR, name)) as f:
            halves = json.load(f)
        if not halves:
            continue
        alpha_by_t = {
            datetime.fromisoformat(k).astimezone(UTC): v for k, v in halves.items()
        }
        slots = [t for t in import_readings if t.astimezone(LONDON).date().isoformat() == day]
        complete = bool(slots)
        for t in slots:
            agreement = find_agreement(import_agreements, t.astimezone(UTC))
            rate = unit_rate(agreement, t.astimezone(UTC)) if agreement else None
            if rate is None:
                complete = False
                break
            octopus = import_readings[t]
            a = alpha_by_t.get(t.astimezone(UTC), {})
            inverter_grid = a.get("gridCharge+")
            car = max(0.0, octopus - inverter_grid) if inverter_grid is not None else 0.0
            house_part = octopus - car
            house_import_pence[day] += house_part * rate
            ev_kwh[day] += car
            ev_pence[day] += car * ev_rate(agreement, t.astimezone(UTC))
            load = a.get("load+", 0.0)
            solar = a.get("ppv+", 0.0)
            no_solar_pence[day] += load * rate
            export_rate = 0.0
            if "export_agreements" in globals():
                ea = find_agreement(export_agreements, t.astimezone(UTC))
                export_rate = (unit_rate(ea, t.astimezone(UTC)) if ea else 0.0) or 0.0
            panels_only_pence[day] += (
                max(0.0, load - solar) * rate - max(0.0, solar - load) * export_rate
            )
        if complete:
            alpha_days.add(day)
    print(f"Days with solar and battery pricing: {len(alpha_days)}")
    print(f"Car charging found: {round(sum(ev_kwh[d] for d in alpha_days))} kWh")

# Today is incomplete, so leave it out
today = datetime.now(LONDON).date().isoformat()
rows = []
for day in sorted(set(import_kwh) | set(export_kwh)):
    if day == today:
        continue
    row = {
        "date": day,
        "import_kwh": round(import_kwh[day], 3),
        "import_cost_gbp": round(import_pence[day] / 100, 2),
        "standing_charge_gbp": round(standing_pence[day] / 100, 2),
        "export_kwh": round(export_kwh[day], 3),
        "export_earned_gbp": round(export_pence[day] / 100, 2),
    }
    if day in alpha_days:
        house_cost = house_import_pence[day] / 100
        ev_cost = ev_pence[day] / 100
        # More accurate than the plain half-hour pricing above, because
        # car charging is priced at the night rate
        row["import_cost_gbp"] = round(house_cost + ev_cost, 2)
        row["house_import_cost_gbp"] = round(house_cost, 2)
        row["ev_kwh"] = round(ev_kwh[day], 2)
        row["ev_cost_gbp"] = round(ev_cost, 2)
        row["no_solar_cost_gbp"] = round(no_solar_pence[day] / 100, 2)
        row["panels_only_net_gbp"] = round(panels_only_pence[day] / 100, 2)
    rows.append(row)

if not rows:
    raise SystemExit("No data found.")

os.makedirs("data", exist_ok=True)
with open(OUTPUT_FILE, "w") as f:
    json.dump(rows, f, indent=2)

print(f"Saved {len(rows)} days. Latest: {rows[-1]['date']}")
