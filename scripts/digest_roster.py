"""Preview priority and Monday order. --apply indexes subscribers and saves priority only."""
import argparse
import json
from pathlib import Path

import boto3

from digest.dynamo_store import DynamoStore
from digest.scheduling import ordered_roster


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--priority", type=Path, help="private JSON list of ordered subscriber IDs")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    store = DynamoStore(session=boto3.Session(profile_name="litfetch", region_name="us-east-2"))
    users = json.loads(args.priority.read_text()) if args.priority else store.priority()
    if (not isinstance(users, list) or not all(isinstance(s, str) and s for s in users)
            or len(users) != len(set(users))):
        parser.error("priority must be a list of unique subscriber IDs")
    if args.priority and any(store.profile(sid) is None for sid in users):
        parser.error("one or more priority users have no saved preferences")
    if args.apply:
        store.backfill_roster()
        if args.priority:
            store.set_priority(users)
    print("Saved roster" if args.apply else "Preview only")
    for n, sid in enumerate(ordered_roster(store, users), 1):
        print(f"{n:3}  {sid}")


if __name__ == "__main__":
    main()
