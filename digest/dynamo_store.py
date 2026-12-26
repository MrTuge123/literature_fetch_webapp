"""DynamoStore: the Store (digest/storage.py) on the LitFetch DynamoDB table, plus what the
website needs on top (preferences, the list of subscribers). Same behavior as FileStore: the
tests in tests/test_store_contract.py run against both.

Items (PK = USER#<subscriber id>):
    SK = PREFS               {"name", "settings": <Preferences.to_sub() minus id/file>, "updated_at"}
    SK = SEEN#<paper id>     {"sent_at", "ttl"}   one per ID (PMID, DOI, arxiv:..., title:...)
    SK = HIST#<paper id>     {"record": <digest.history.record>}   id = the record's smallest ID
    SK = DIGEST#<time>#<id>  {"usage", "ttl"}   one measurement per digest attempt
    SK = QUOTA#<what>#<day>  {"count", "ttl"}   per-user daily limits (e.g. test messages)
Admin directory (PK = ADMIN#INVITE or ADMIN#INVREQ, SK = hash of target PK): target, optional ttl
Invites (PK = INVITE#<code>, SK = META): {"created_by", "note", "expires_at", "used_by", "used_at"}
Invite requests (PK = INVREQ#<email>, SK = META): {"email", "name", "note", "status", "requested_at",
    "decided_by", "decided_at", "code", "ttl"}   status: pending | approved | rejected; gone after 180 days

DynamoDB has no float type: numbers go in as Decimal and come back as int (7) or float (7.5)
exactly as they went in (to_dynamo / from_dynamo)."""
import datetime as dt
import hashlib
import secrets
import json
import os
import time
from decimal import Decimal
from uuid import uuid4

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.config import Config
from botocore.exceptions import ClientError

from digest import history, usage
from digest.prefs import Preferences

DEFAULT_TABLE = "LitFetch"
REGION = "us-east-2"
ROSTER_MARKER = {"PK": "SCHEDULE#META", "SK": "roster-v1"}
DIRECTORY_MARKER = {"PK": "ADMIN#MIGRATIONS", "SK": "invite-directory-v1"}
SEEN_TTL_DAYS = 400        # longer than any days_back (max 365), so an expired ID can't come back in a search
DIGEST_USAGE_TTL_DAYS = 90
# Provisioned capacity throttles bursts (e.g. the migration); back off and retry instead of failing.
RETRIES = Config(retries={"max_attempts": 12, "mode": "adaptive"})


def to_dynamo(obj):
    """JSON-like data -> what boto3 accepts: floats become Decimal('7.5'), ints stay ints."""
    return json.loads(json.dumps(obj), parse_float=Decimal)


def from_dynamo(obj):
    """What boto3 returns -> plain Python: Decimal('7') -> 7, Decimal('7.5') -> 7.5, Decimal('7.0') -> 7.0."""
    if isinstance(obj, list):
        return [from_dynamo(v) for v in obj]
    if isinstance(obj, dict):
        return {k: from_dynamo(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return int(obj) if obj.as_tuple().exponent >= 0 else float(obj)
    return obj


def _pk(sid):
    return f"USER#{sid}"


def _hist_sk(r):
    """One stable key per paper: its smallest ID (records are merged on shared IDs, so a paper's
    smallest ID only changes when two records merge, and then the old item is deleted)."""
    if r.get("ids"):
        return "HIST#" + min(r["ids"])
    return "HIST#untitled:" + hashlib.sha1((r.get("title") or "").encode()).hexdigest()[:16]


class DynamoStore:
    def __init__(self, table_name=None, session=None, region=REGION):
        """table_name: default $LITFETCH_TABLE or LitFetch. session: e.g.
        boto3.Session(profile_name="litfetch") locally; the default (the Lambda's role) on AWS."""
        session = session or boto3.Session()
        name = table_name or os.getenv("LITFETCH_TABLE") or DEFAULT_TABLE
        self.db = session.resource("dynamodb", region_name=region, config=RETRIES)
        self.table = self.db.Table(name)
        usage.count_boto_calls(self.table.meta.client, "dynamodb")

    def _query(self, sid, prefix):
        """Every item of this subscriber whose SK starts with prefix ("" = all of them), all pages."""
        cond = Key("PK").eq(_pk(sid))
        kw = {"KeyConditionExpression": cond & Key("SK").begins_with(prefix) if prefix else cond}
        items = []
        while True:
            r = self.table.query(**kw)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                return items
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    # ---- seen ----

    def load_seen(self, sid):
        return {i["SK"][len("SEEN#"):] for i in self._query(sid, "SEEN#")}

    def add_seen(self, sid, ids):
        new = set(ids) - self.load_seen(sid)                 # only write what isn't there yet
        if not new:
            return
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        expires = int(time.time()) + SEEN_TTL_DAYS * 86400
        with self.table.batch_writer() as b:
            for i in sorted(new):
                b.put_item(Item={"PK": _pk(sid), "SK": "SEEN#" + i, "sent_at": today, "ttl": expires})

    # ---- history ----

    def _history(self, sid):
        """{SK: record} as stored."""
        return {i["SK"]: from_dynamo(i["record"]) for i in self._query(sid, "HIST#")}

    def load_history(self, sid):
        """One record per paper, oldest first (by first_seen, like the file's order)."""
        return sorted(self._history(sid).values(), key=lambda r: r.get("first_seen") or "")

    def history_page(self, sid, start, end, after=None, *, ranked=False):
        """One bounded Query. HIST# is keyed by paper, so filtering can leave an empty
        page with a continuation. Never accept a partition key from the caller."""
        pk = _pk(sid)
        options = {"ExclusiveStartKey": {"PK": pk, "SK": after}} if after else {}
        # Only the ranked export includes candidates which were never delivered.
        field = Attr("record.last_seen" if ranked else "record.posted_at")
        selected = field.between(start or "0001-01-01", end)
        if ranked and start is None:
            # Keep legacy records without a ranking date in the all-history export.
            selected = selected | field.not_exists() | field.eq(None)
        page = self.table.query(
            KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with("HIST#"),
            FilterExpression=selected,
            Limit=100,
            **options,
        )
        return ([(item["SK"], from_dynamo(item["record"])) for item in page["Items"]],
                page.get("LastEvaluatedKey", {}).get("SK"))

    def save_history(self, sid, ranked, posted):
        self.merge_history(sid, history.new_records(ranked, posted))

    def save_digest_usage(self, sid, report):
        self.table.put_item(Item={"PK": _pk(sid),
                                  "SK": f"DIGEST#{report['started_at']}#{uuid4()}",
                                  "usage": report,
                                  "ttl": int(time.time()) + DIGEST_USAGE_TTL_DAYS * 86400})

    def merge_history(self, sid, records):
        """Add records with the same merge rule as the history/ files (digest.history.combine).
        Writes only items that changed and deletes ones merged into another, so a weekly run
        rewrites ~100 items, not the whole history."""
        self._write(sid, self._history(sid), records)

    def set_references(self, sid, updates):
        if not updates:
            return
        stored = self._history(sid)
        changed = history.apply_references(json.loads(json.dumps(list(stored.values()))), updates)
        self._write(sid, stored, changed, replace=True)

    def set_years(self, sid, years):
        """Fill in publication years looked up later, {OpenAlex ID or DOI: year}
        (scripts/backfill_years.py). Rewrites only the items that get a year."""
        if not years:
            return
        stored = self._history(sid)
        changed = history.apply_years(json.loads(json.dumps(list(stored.values()))), years)
        self._write(sid, stored, changed, replace=True)

    def _write(self, sid, stored, records, replace=False):
        """Make the subscriber's HIST# items equal combine(stored + records) (or combine(records)
        when replace=True), touching only the items that differ."""
        combined = history.combine(list(records) if replace else list(stored.values()) + list(records))
        want = {_hist_sk(r): r for r in combined}
        with self.table.batch_writer(overwrite_by_pkeys=["PK", "SK"]) as b:
            for sk, r in want.items():
                if stored.get(sk) != r:
                    b.put_item(Item={"PK": _pk(sid), "SK": sk, "record": to_dynamo(r)})
            for sk in stored.keys() - want.keys():           # merged into another record
                b.delete_item(Key={"PK": _pk(sid), "SK": sk})

    # ---- preferences (the website and the scheduler use these) ----

    def save_preferences(self, prefs: Preferences, overwrite=True, paused=None, email=None):
        """Store a subscriber's settings. overwrite=False keeps an existing item (returns False).
        paused=True keeps the settings but leaves them out of the weekly round (list_subscribers).
        email: the website account's address (shown to admins; scripts leave it out)."""
        # Index first. An orphan is harmless since dispatch checks PREFS too.
        self.index_subscriber(prefs.id)
        settings = {k: v for k, v in prefs.to_sub().items() if k not in ("id", "file")}
        item = {"PK": _pk(prefs.id), "SK": "PREFS", "name": prefs.name, "settings": to_dynamo(settings),
                "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        if paused is not None:
            item["paused"] = bool(paused)
        if email:
            item["email"] = email
        kw = {} if overwrite else {"ConditionExpression": Attr("PK").not_exists()}
        try:
            self.table.put_item(Item=item, **kw)
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def set_paused(self, sid, paused=True):
        """Pause (or resume) a subscriber's weekly digest, keeping their settings.
        Returns False if they have no PREFS item."""
        try:
            self.table.update_item(Key={"PK": _pk(sid), "SK": "PREFS"}, UpdateExpression="SET paused = :p",
                                   ConditionExpression=Attr("PK").exists(),
                                   ExpressionAttributeValues={":p": bool(paused)})
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def load_preferences(self, sid):
        """The subscriber's Preferences, or None if they have none."""
        item = self.table.get_item(Key={"PK": _pk(sid), "SK": "PREFS"}).get("Item")
        if not item:
            return None
        return Preferences.model_validate({**from_dynamo(item["settings"]), "id": sid})

    def profile(self, sid):
        """{"paused", "updated_at", "email"} of a subscriber's PREFS item, or None if they have none."""
        item = self.table.get_item(Key={"PK": _pk(sid), "SK": "PREFS"},
                                   ProjectionExpression="paused, updated_at, email").get("Item")
        if item is None:
            return None
        return {"paused": bool(item.get("paused", False)), "updated_at": item.get("updated_at"),
                "email": item.get("email")}

    def list_subscribers(self, include_paused=False, *, paced=False):
        """Every subscriber id with a PREFS item, paused ones only if asked (a Scan: fine for a
        lab, add an index past ~1,000 users)."""
        flt = Attr("SK").eq("PREFS")
        if not include_paused:
            flt = flt & Attr("paused").ne(True)
        kw = {"FilterExpression": flt, "ProjectionExpression": "PK"}
        if paced:
            kw.update(Limit=40, ReturnConsumedCapacity="TOTAL")
        ids = []
        while True:
            r = self.table.scan(**kw)
            if paced and "LastEvaluatedKey" in r:
                # Keep roster discovery below the table's 10 provisioned RCU/s.
                time.sleep(float(r["ConsumedCapacity"]["CapacityUnits"]) / 7)
            ids += [i["PK"][len("USER#"):] for i in r["Items"]]
            if "LastEvaluatedKey" not in r:
                return sorted(ids)
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    # ---- weekly schedule, separate from editable preferences ----

    def index_subscriber(self, sid):
        try:
            self.table.put_item(Item={"PK": "SCHEDULE#ROSTER", "SK": sid},
                                ConditionExpression=Attr("PK").not_exists())
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            pass  # already indexed, preserve the roster entry

    def roster_ready(self):
        return "Item" in self.table.get_item(Key=ROSTER_MARKER, ConsistentRead=True)

    def backfill_roster(self):
        if not self.roster_ready():
            for sid in self.list_subscribers(include_paused=True, paced=True):
                self.index_subscriber(sid)
            self.table.put_item(Item=ROSTER_MARKER)

    def priority(self):
        key = {"PK": "SCHEDULE#META", "SK": "priority"}
        return self.table.get_item(Key=key, ConsistentRead=True).get("Item", {}).get("users", [])

    def set_priority(self, users):
        self.table.put_item(Item={"PK": "SCHEDULE#META", "SK": "priority", "users": users})

    def peak_digest_tokens(self, sid):
        # A resumed digest can span many attempts. Count them together.
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
        totals = {}
        completed = set()
        for item in self._query(sid, "DIGEST#"):
            r = item["usage"]
            if r.get("dry_run") or dt.datetime.fromisoformat(r["started_at"]) < cutoff:
                continue
            group = r.get("week") or item["SK"]
            totals[group] = totals.get(group, 0) + int(r["input_tokens"] + r["output_tokens"])
            if r["status"] == "completed":
                completed.add(group)
        return max((totals[key] for key in completed), default=0)

    def active(self, sid):
        item = self.table.get_item(Key={"PK": _pk(sid), "SK": "PREFS"}, ConsistentRead=True,
                                   ProjectionExpression="PK, paused").get("Item")
        return bool(item and not item.get("paused"))

    def roster(self):
        args = {"KeyConditionExpression": Key("PK").eq("SCHEDULE#ROSTER"), "ConsistentRead": True}
        users = []
        while True:
            page = self.table.query(**args)
            users.extend(i["SK"] for i in page["Items"])
            if "LastEvaluatedKey" not in page:
                return users
            args["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def weekly_marker(self, sid, week, phase, *, save=False):
        key = {"PK": f"SCHEDULE#{week}#{phase}", "SK": hashlib.sha256(sid.encode()).hexdigest()}
        if save:
            self.table.put_item(Item={**key, "ttl": int(time.time()) + 21 * 86400})
        else:
            return "Item" in self.table.get_item(Key=key, ConsistentRead=True)

    # ---- accounts (the website) ----

    def delete_user(self, sid):
        """Delete every item of this subscriber (settings, seen papers, history). Returns how many."""
        self.table.delete_item(Key={"PK": "SCHEDULE#ROSTER", "SK": sid})
        keys = [{"PK": i["PK"], "SK": i["SK"]} for i in self._query(sid, "")]
        with self.table.batch_writer() as b:
            for k in keys:
                b.delete_item(Key=k)
        return len(keys)

    def take_quota(self, sid, what, limit):
        """Count one use of `what` today; False (and nothing counted) once `limit` is reached."""
        day = dt.datetime.now(dt.timezone.utc).date().isoformat()
        try:
            self.table.update_item(
                Key={"PK": _pk(sid), "SK": f"QUOTA#{what}#{day}"},
                UpdateExpression="ADD #c :one SET #t = :ttl",
                ConditionExpression="attribute_not_exists(#c) OR #c < :limit",
                ExpressionAttributeNames={"#c": "count", "#t": "ttl"},
                ExpressionAttributeValues={":one": 1, ":limit": limit, ":ttl": int(time.time()) + 2 * 86400},
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    # ---- invites ----

    def directory_ready(self):
        return self.table.get_item(Key=DIRECTORY_MARKER, ConsistentRead=True).get("Item", {}).get("complete", False)

    def index_invite(self, target, ttl=None, *, backfill=False):
        """Write the pointer before publishing a new record. Missing targets are harmless.
        A hash keeps email addresses and live codes out of pagination URLs.
        """
        kind = target.split("#", 1)[0]
        if kind not in ("INVITE", "INVREQ"):
            raise ValueError("unexpected invitation key")
        item = {"PK": f"ADMIN#{kind}", "SK": hashlib.sha256(target.encode()).hexdigest(), "target": target}
        if ttl is not None:
            item["ttl"] = ttl
        if not backfill:
            self.table.put_item(Item=item)
            return
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def _admin_page(self, kind, cursor):
        """Read only this page's targets, including the latest signup/approval state."""
        pk = f"ADMIN#{kind}"
        options = {"ExclusiveStartKey": {"PK": pk, "SK": cursor}} if cursor else {}
        page = self.table.query(KeyConditionExpression=Key("PK").eq(pk), ConsistentRead=True,
                                Limit=20, **options)
        keys = [{"PK": row["target"], "SK": "META"} for row in page["Items"]
                if row["target"].startswith(kind + "#")]
        items = []
        pending = {self.table.name: {"Keys": keys, "ConsistentRead": True}} if keys else {}
        for attempt in range(6):
            if not pending:
                break
            if attempt:
                time.sleep(0.15 * 2 ** (attempt - 1))
            result = self.db.batch_get_item(RequestItems=pending)
            items.extend(result["Responses"].get(self.table.name, []))
            pending = result.get("UnprocessedKeys")
        if pending:
            raise RuntimeError("DynamoDB did not return all invitation records")
        return items, page.get("LastEvaluatedKey", {}).get("SK")

    def _admin_items(self, kind):
        cursor = None
        while True:
            items, cursor = self._admin_page(kind, cursor)
            yield from items
            if not cursor:
                return

    def create_invites(self, count=1, days=14, created_by="admin", note=""):
        """New single-use invite codes, valid for `days` days."""
        expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).isoformat(timespec="seconds")
        codes = []
        with self.table.batch_writer() as b:
            for _ in range(count):
                code = secrets.token_hex(4).upper()                       # e.g. 9F3A61C2
                self.index_invite(f"INVITE#{code}")
                codes.append(code)
                b.put_item(Item={"PK": f"INVITE#{code}", "SK": "META", "created_by": created_by,
                                 "note": note, "expires_at": expires})
        return codes

    def prepare_email_invite(self, code, email, days, created_by):
        """Reserve a browser-generated code once, including across retries after a timeout."""
        key = {"PK": f"INVITE#{code}", "SK": "META"}
        now = dt.datetime.now(dt.timezone.utc)
        self.index_invite(key["PK"])
        recipient = hashlib.sha256(email.encode()).hexdigest()
        expires = (now + dt.timedelta(days=days)).isoformat(timespec="seconds")
        try:
            self.table.put_item(
                Item={**key, "created_by": created_by, "note": "Bulk invite", "expires_at": expires,
                      "recipient_hash": recipient, "days": days},
                ConditionExpression="attribute_not_exists(PK)")
            return "ready"
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
        item = self.table.get_item(Key=key, ConsistentRead=True).get("Item", {})
        if (item.get("recipient_hash") != recipient or item.get("created_by") != created_by
                or item.get("days") != days or "used_by" in item
                or item["expires_at"] <= now.isoformat(timespec="seconds")):
            return "unavailable"
        return "sent" if item.get("emailed") else "ready"

    def mark_invite_emailed(self, code):
        self.table.update_item(Key={"PK": f"INVITE#{code}", "SK": "META"},
                               UpdateExpression="SET emailed = :sent",
                               ExpressionAttributeValues={":sent": True},
                               ConditionExpression="attribute_exists(PK)")

    def use_invite(self, code, email):
        """Mark an invite used by `email`. False if it doesn't exist, was used, or expired."""
        if not code:
            return False
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        try:
            self.table.update_item(
                Key={"PK": f"INVITE#{code.strip().upper()}", "SK": "META"},
                UpdateExpression="SET used_by = :e, used_at = :now",
                ConditionExpression="attribute_exists(PK) AND attribute_not_exists(used_by) AND expires_at > :now",
                ExpressionAttributeValues={":e": email, ":now": now},
            )
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def invite_page(self, cursor=None):
        items, cursor = self._admin_page("INVITE", cursor)
        return [_invite(i) for i in items], cursor

    def list_invites(self):
        return sorted((_invite(i) for i in self._admin_items("INVITE")),
                      key=lambda i: i["expires_at"] or "", reverse=True)

    # ---- invite requests (people asking for a code on the website) ----

    REQUEST_DAYS = 180              # a request (whatever its status) is deleted this long after it's made

    def request_invite(self, email, name, note=""):
        """Record that `email` asks for an invite. One pending request per address: returns False
        (and changes nothing) if one is already waiting. A decided request can be made again."""
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        ttl = int(time.time()) + self.REQUEST_DAYS * 86400
        self.index_invite(f"INVREQ#{email}", ttl)
        try:
            self.table.put_item(
                Item={"PK": f"INVREQ#{email}", "SK": "META", "email": email, "name": name, "note": note,
                      "status": "pending", "requested_at": now,
                      "ttl": ttl},
                ConditionExpression="attribute_not_exists(PK) OR #s <> :pending",
                ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":pending": "pending"})
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def get_invite_request(self, email):
        item = self.table.get_item(Key={"PK": f"INVREQ#{email}", "SK": "META"}).get("Item")
        return _request(item) if item else None

    def decide_invite_request(self, email, status, decided_by, code=None):
        """Mark a pending request approved or rejected. Returns the updated request, or None if
        there is no pending request for this address (so it can't be decided twice)."""
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        values = {":st": status, ":by": decided_by, ":now": now, ":pending": "pending"}
        update = "SET #s = :st, decided_by = :by, decided_at = :now"
        if code:
            update += ", code = :code"
            values[":code"] = code
        try:
            r = self.table.update_item(
                Key={"PK": f"INVREQ#{email}", "SK": "META"}, UpdateExpression=update,
                ConditionExpression="#s = :pending", ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues=values, ReturnValues="ALL_NEW")
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        return _request(r["Attributes"])

    def request_page(self, cursor=None):
        items, cursor = self._admin_page("INVREQ", cursor)
        return [_request(i) for i in items], cursor

    def list_invite_requests(self):
        """Every request: pending ones first, then newest first."""
        out = [_request(i) for i in self._admin_items("INVREQ")]
        out.sort(key=lambda i: i["requested_at"] or "", reverse=True)
        return sorted(out, key=lambda i: i["status"] != "pending")


def _invite(item):
    return {"code": item["PK"][len("INVITE#"):], **{k: item.get(k) for k in
            ("created_by", "note", "expires_at", "used_by", "used_at")}}


def _request(item):
    return {k: item.get(k) for k in ("email", "name", "note", "status", "requested_at",
                                     "decided_by", "decided_at", "code")}
