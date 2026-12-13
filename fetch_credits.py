"""Octopus account credits such as Charge Pack and Weekend Happy Hours.

Reads the account's transactions through the Octopus GraphQL API and keeps
only credits that match the categories below, as daily totals by category.
Nothing else from the account is saved, and the logs show counts only.
"""
import json
import os
import re
from collections import defaultdict
from datetime import date

import requests

URL = "https://api.octopus.energy/v1/graphql/"
OUTPUT_FILE = "data/octopus_credits.json"
START = date(2025, 10, 1)

CATEGORIES = [
    ("charge_pack", re.compile(r"charge\s*pack|battery", re.I)),
    ("happy_hour", re.compile(r"happy\s*hour", re.I)),
    ("saving_session", re.compile(r"saving\s*session|octopoint|octoplus|power[\s-]*up|flex", re.I)),
]

api_key = os.environ["OCTOPUS_API_KEY"]
account = os.environ["OCTOPUS_ACCOUNT_NUMBER"]


def gql(query, variables=None, token=None):
    headers = {"Authorization": token} if token else {}
    try:
        r = requests.post(URL, json={"query": query, "variables": variables or {}},
                          headers=headers, timeout=60)
    except requests.RequestException:
        raise SystemExit("Could not reach Octopus.")
    if r.status_code != 200:
        raise SystemExit(f"Octopus GraphQL returned status {r.status_code}.")
    body = r.json()
    if body.get("errors"):
        # GraphQL error messages describe the query, not the account
        for e in body["errors"][:3]:
            print("GraphQL error:", str(e.get("message", ""))[:200])
    return body.get("data")


data = gql(
    "mutation($k: String!) { obtainKrakenToken(input: {APIKey: $k}) { token } }",
    {"k": api_key},
)
token = (data or {}).get("obtainKrakenToken", {}).get("token")
if not token:
    raise SystemExit("Could not sign in to the Octopus account API.")

QUERY = """
query($acc: String!, $after: String) {
  account(accountNumber: $acc) {
    transactions(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      edges { node { __typename postedDate title amounts { gross } } }
    }
  }
}
"""

daily = defaultdict(lambda: defaultdict(float))
counts = defaultdict(int)
after = None
pages = 0
while pages < 30:
    pages += 1
    data = gql(QUERY, {"acc": account, "after": after}, token)
    tx = (((data or {}).get("account") or {}).get("transactions")) or {}
    edges = tx.get("edges") or []
    if not edges:
        break
    stop = False
    for edge in edges:
        node = edge.get("node") or {}
        posted = node.get("postedDate")
        if not posted:
            continue
        if date.fromisoformat(posted[:10]) < START:
            stop = True
            continue
        counts[node.get("__typename", "?")] += 1
        if node.get("__typename") != "Credit":
            continue
        title = node.get("title") or ""
        category = next((name for name, rx in CATEGORIES if rx.search(title)), None)
        if not category:
            counts["credit_other"] += 1
            continue
        gross = ((node.get("amounts") or {}).get("gross")) or 0
        daily[posted[:10]][category] += abs(gross) / 100
        counts[category] += 1
    info = tx.get("pageInfo") or {}
    if stop or not info.get("hasNextPage"):
        break
    after = info.get("endCursor")

print("Transactions read by type and credit category:", dict(counts))

rows = [
    {"date": d, **{k: round(v, 2) for k, v in sorted(cats.items())}}
    for d, cats in sorted(daily.items())
]
os.makedirs("data", exist_ok=True)
with open(OUTPUT_FILE, "w") as f:
    json.dump(rows, f, indent=2)
totals = defaultdict(float)
for r in rows:
    for k, v in r.items():
        if k != "date":
            totals[k] += v
print("Credit totals (£):", {k: round(v, 2) for k, v in totals.items()})
