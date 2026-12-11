import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

LONDON = ZoneInfo("Europe/London")
START_DATE = datetime(2025, 10, 1, tzinfo=timezone.utc)
OUTPUT_FILE = "data/octopus_daily.json"

api_key = os.environ["OCTOPUS_API_KEY"]
mpan = os.environ["OCTOPUS_MPAN"]
serial = os.environ["OCTOPUS_METER_SERIAL"]

now = datetime.now(timezone.utc)
start = START_DATE

url = (
    "https://api.octopus.energy/v1/electricity-meter-points/"
    f"{mpan}/meters/{serial}/consumption/"
)
params = {
    "period_from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "period_to": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "page_size": 25000,
    "order_by": "period",
}

# Errors are kept short on purpose so no meter details end up in public logs
try:
    response = requests.get(url, params=params, auth=(api_key, ""), timeout=60)
except requests.RequestException:
    raise SystemExit("Could not reach Octopus.")

if response.status_code != 200:
    raise SystemExit(f"Octopus returned status {response.status_code}.")

results = response.json().get("results", [])

# Add up half-hourly readings into UK calendar days
totals = defaultdict(float)
for reading in results:
    interval_start = datetime.fromisoformat(
        reading["interval_start"].replace("Z", "+00:00")
    )
    day = interval_start.astimezone(LONDON).date().isoformat()
    totals[day] += reading["consumption"]

# Today is incomplete, so leave it out
today = datetime.now(LONDON).date().isoformat()
totals.pop(today, None)

# Merge with any days already saved
existing = {}
if os.path.exists(OUTPUT_FILE):
    with open(OUTPUT_FILE) as f:
        existing = {row["date"]: row["import_kwh"] for row in json.load(f)}

for day, kwh in totals.items():
    existing[day] = round(kwh, 3)

os.makedirs("data", exist_ok=True)
rows = [{"date": d, "import_kwh": existing[d]} for d in sorted(existing)]
with open(OUTPUT_FILE, "w") as f:
    json.dump(rows, f, indent=2)

print(f"Saved {len(rows)} days. Latest: {rows[-1]['date']}")
