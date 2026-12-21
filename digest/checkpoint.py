"""Short-lived snapshots of a scheduled digest. Publish the pointer last."""
import hashlib
import json
import time
import zlib
from uuid import uuid4

from boto3.dynamodb.conditions import Key

CHUNK = 7 * 1024  # leave room within the table's 10 provisioned write units per second


class Checkpoint:
    def __init__(self, table, prefs, week, dry):
        self.table = table
        self.pk = "USER#" + prefs.id
        self.prefix = f"RESUME#{week}#{int(dry)}"
        self.key = {"PK": self.pk, "SK": self.prefix}
        settings = json.dumps(prefs.to_sub(), sort_keys=True).encode()
        self.signature = hashlib.sha256(settings).hexdigest()

    def save(self, state):
        if not state.get("papers"):
            return
        # No secrets, exception details, destinations or raw OpenAlex results.
        blob = zlib.compress(json.dumps(state, ensure_ascii=False).encode())
        prefix = self.prefix + "#" + uuid4().hex + "#"
        expires = int(time.time()) + 8 * 86400
        for offset in range(0, len(blob), CHUNK):
            self.table.put_item(Item={"PK": self.pk, "SK": prefix + f"{offset:010}",
                                      "data": blob[offset:offset + CHUNK], "ttl": expires})
        self.table.put_item(Item={**self.key, "signature": self.signature, "prefix": prefix,
                                  "size": len(blob), "ttl": expires})

    def load(self):
        item = self.table.get_item(Key=self.key, ConsistentRead=True).get("Item")
        if not item or item["signature"] != self.signature or item["ttl"] <= time.time():
            return {}
        args = {"KeyConditionExpression": Key("PK").eq(self.pk) & Key("SK").begins_with(item["prefix"]),
                "ConsistentRead": True}
        blob = bytearray()
        while True:
            page = self.table.query(**args)
            for part in page["Items"]:
                blob.extend(bytes(part["data"]))
            if "LastEvaluatedKey" not in page:
                break
            args["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        if len(blob) != item["size"]:
            raise RuntimeError("incomplete digest checkpoint")
        return json.loads(zlib.decompress(blob))
