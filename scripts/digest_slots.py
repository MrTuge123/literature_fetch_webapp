"""Preview the Monday roster. --apply indexes existing accounts and persists the plan."""
import argparse
import json
from pathlib import Path

import boto3

from digest.dynamo_store import DynamoStore
from digest.scheduling import plan, projected_balance


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initial", type=Path, help="private JSON file mapping active IDs to hours")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    config = Path(__file__).resolve().parents[1] / "infra" / "cdk.json"
    context = json.loads(config.read_text())["context"]
    initial = json.loads(args.initial.read_text()) if args.initial else {}
    store = DynamoStore(session=boto3.Session(profile_name="litfetch", region_name="us-east-2"))
    if args.apply:
        store.backfill_roster()
    assignments, loads = plan(store, context["digestHours"], initial=initial, apply=args.apply,
                              overflow=context.get("overflowHour"))
    for growth in (0, 10, 20, 30):
        print(f"+{growth}% demand: minimum projected balance {projected_balance(loads, growth):,}")
    print("Saved" if args.apply else "Preview only")
    for hour in hours:
        members = sorted(sid for sid, slot in assignments.items() if slot == hour)
        print(f"{hour:02}:00 ET  {loads[hour]:,} tokens  {', '.join(members)}")


if __name__ == "__main__":
    main()
