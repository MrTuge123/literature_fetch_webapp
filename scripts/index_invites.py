"""Populate the admin directory once after deploying the API that maintains it.

Run via scripts/deploy.sh. The original records stay in place, including during
concurrent signups. A completed migration costs one point read on later deploys.
"""
import argparse
import time

import boto3
from boto3.dynamodb.conditions import Attr

from digest.dynamo_store import DIRECTORY_MARKER, DynamoStore


def backfill(store):
    table = store.table
    state = table.get_item(Key=DIRECTORY_MARKER, ConsistentRead=True).get("Item", {})
    if state.get("complete"):
        return
    print("Indexing existing invitations at limited speed. This can take several minutes.", flush=True)
    options = {
        "FilterExpression": Attr("SK").eq("META") & (
            Attr("PK").begins_with("INVITE#") | Attr("PK").begins_with("INVREQ#")),
        "ProjectionExpression": "PK, #ttl",
        "ExpressionAttributeNames": {"#ttl": "ttl"},
        "ReturnConsumedCapacity": "TOTAL",
        "ConsistentRead": True,
        "Limit": 10,
    }
    if state.get("cursor"):
        options["ExclusiveStartKey"] = state["cursor"]
    pages = 0
    while True:
        start = time.monotonic()
        page = table.scan(**options)
        for row in page["Items"]:
            store.index_invite(row["PK"], row.get("ttl"), backfill=True)
        # Leave capacity for live traffic on the provisioned 10 RCU / 10 WCU table.
        seconds = max(page["ConsumedCapacity"]["CapacityUnits"] / 6, len(page["Items"]) / 4)
        time.sleep(max(0, seconds - (time.monotonic() - start)))
        pages += 1
        if "LastEvaluatedKey" not in page:
            table.put_item(Item={**DIRECTORY_MARKER, "complete": True})
            print("Invitation directory ready.")
            return
        options["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        if pages % 20 == 0:
            table.put_item(Item={**DIRECTORY_MARKER, "cursor": page["LastEvaluatedKey"]})
            print(f"Invitation directory progress: {pages} pages checked this run.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="litfetch")
    args = parser.parse_args()
    backfill(DynamoStore(table_name="LitFetch", session=boto3.Session(profile_name=args.profile)))
