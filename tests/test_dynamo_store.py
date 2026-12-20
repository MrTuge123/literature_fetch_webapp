"""DynamoDB-only behavior: item layout, TTL, minimal writes, preferences."""
import copy
import time

import pytest

from digest import paper
from tests.test_prefs import FILES, merged
from tests.test_store_contract import A, B

pytest.importorskip("moto")
from digest.dynamo_store import SEEN_TTL_DAYS, DynamoStore, from_dynamo, to_dynamo  # noqa: E402
from digest.prefs import Preferences  # noqa: E402


@pytest.fixture
def ds(dynamo_table):
    return DynamoStore()


def items(table):
    return sorted(table.scan()["Items"], key=lambda i: (i["PK"], i["SK"]))


def test_decimal_round_trip_keeps_types():
    data = {"a": 7, "b": 7.5, "c": 7.0, "d": [0.3, 2], "e": None, "f": "x", "g": True}
    assert from_dynamo(to_dynamo(data)) == data
    assert [type(v) for v in from_dynamo(to_dynamo(data)).values()] == [int, float, float, list, type(None), str, bool]


def test_item_layout(ds, dynamo_table):
    ds.add_seen("lab", {"10.1/a"})
    ds.save_history("lab", [A], posted=[A])
    keys = [(i["PK"], i["SK"]) for i in items(dynamo_table)]
    assert ("USER#lab", "SEEN#10.1/a") in keys
    assert ("USER#lab", "HIST#" + min(paper.ids(A))) in keys


def test_seen_items_expire_after_more_than_a_year(ds, dynamo_table):
    ds.add_seen("lab", {"10.1/a"})
    (item,) = items(dynamo_table)
    days = (int(item["ttl"]) - time.time()) / 86400
    assert 365 < days <= SEEN_TTL_DAYS


def test_an_unchanged_run_writes_nothing(ds, dynamo_table, monkeypatch):
    ds.save_history("lab", [A, B], posted=[A])
    writes = []
    real = dynamo_table.meta.client.batch_write_item
    monkeypatch.setattr(dynamo_table.meta.client, "batch_write_item",
                        lambda **kw: writes.append(kw) or real(**kw))
    ds.merge_history("lab", copy.deepcopy(ds.load_history("lab")))   # the same records again
    ds.add_seen("lab", set())
    assert writes == []


@pytest.mark.parametrize("path", FILES)
def test_preferences_round_trip_for_every_settings_file(ds, path):
    prefs = Preferences.model_validate(merged(path))
    assert ds.save_preferences(prefs) is True
    back = ds.load_preferences(prefs.id)
    expected = {k: v for k, v in prefs.to_sub().items() if k != "file"}
    assert back.to_sub() == expected                          # floats, ints, lists, None all survive


def test_save_preferences_can_refuse_to_overwrite(ds):
    prefs = Preferences.model_validate(merged("subscribers/_template.yaml"))
    assert ds.save_preferences(prefs) is True
    changed = prefs.model_copy(update={"name": "Changed"})
    assert ds.save_preferences(changed, overwrite=False) is False
    assert ds.load_preferences(prefs.id).name == prefs.name


def test_list_subscribers_and_missing_preferences(ds):
    assert ds.load_preferences("nobody") is None
    for sid in ("b_lab", "a_lab"):
        ds.save_preferences(Preferences.model_validate({**merged("subscribers/_template.yaml"), "id": sid}))
    ds.add_seen("c_lab", {"x"})                               # seen only: not a subscriber
    assert ds.list_subscribers() == ["a_lab", "b_lab"]


# ---- M5: accounts and invites ----

def template_prefs(sid):
    return Preferences.model_validate({**merged("subscribers/_template.yaml"), "id": sid})


def test_paused_subscribers_are_left_out_of_the_round(ds):
    ds.save_preferences(template_prefs("a_lab"))
    ds.save_preferences(template_prefs("b_lab"), paused=True, email="b@umich.edu")
    assert ds.list_subscribers() == ["a_lab"]
    assert ds.list_subscribers(include_paused=True) == ["a_lab", "b_lab"]
    assert ds.profile("b_lab")["paused"] is True and ds.profile("b_lab")["email"] == "b@umich.edu"
    assert ds.profile("a_lab")["paused"] is False and ds.profile("nobody") is None


def test_delete_user_removes_everything_of_theirs_only(ds, dynamo_table):
    ds.save_preferences(template_prefs("a_lab"))
    ds.add_seen("a_lab", {"x", "y"})
    ds.save_history("a_lab", [A], posted=[A])
    ds.add_seen("other", {"z"})
    assert ds.delete_user("a_lab") == 4
    assert [i["PK"] for i in dynamo_table.scan()["Items"]] == ["USER#other"]


def test_daily_quota(ds):
    assert [ds.take_quota("a", "test", 3) for _ in range(4)] == [True, True, True, False]
    assert ds.take_quota("b", "test", 3) is True                     # per user


def test_invites_are_single_use(ds):
    code, = ds.create_invites(1, days=7, created_by="tiger", note="lab")
    assert ds.use_invite(code.lower(), "new@umich.edu") is True      # case doesn't matter
    assert ds.use_invite(code, "again@umich.edu") is False           # already used
    assert ds.use_invite("NOPE1234", "x@umich.edu") is False and ds.use_invite("", "x") is False
    (inv,) = ds.list_invites()
    assert inv["code"] == code and inv["used_by"] == "new@umich.edu" and inv["note"] == "lab"


def test_expired_invites_are_refused(ds):
    code, = ds.create_invites(1, days=-1)
    assert ds.use_invite(code, "late@umich.edu") is False


def test_set_paused_keeps_settings(ds):
    ds.save_preferences(template_prefs("a_lab"))
    assert ds.set_paused("a_lab") is True
    assert ds.list_subscribers() == [] and ds.load_preferences("a_lab") is not None
    assert ds.set_paused("a_lab", False) is True and ds.list_subscribers() == ["a_lab"]
    assert ds.set_paused("nobody") is False


def test_invite_requests_one_pending_per_address(ds):
    assert ds.request_invite("a@umich.edu", "Ann", "Wang lab") is True
    assert ds.request_invite("a@umich.edu", "Ann", "again") is False          # still pending
    assert ds.get_invite_request("a@umich.edu")["note"] == "Wang lab"
    req = ds.decide_invite_request("a@umich.edu", "approved", "tiger@umich.edu", "ABCD1234")
    assert req["status"] == "approved" and req["code"] == "ABCD1234"
    assert ds.decide_invite_request("a@umich.edu", "rejected", "tiger@umich.edu") is None   # decided once
    assert ds.request_invite("a@umich.edu", "Ann", "lost my code") is True    # may ask again later


def test_invite_requests_list_pending_first(ds):
    ds.request_invite("a@umich.edu", "Ann")
    ds.request_invite("b@umich.edu", "Bo")
    ds.decide_invite_request("a@umich.edu", "rejected", "tiger@umich.edu")
    assert [r["email"] for r in ds.list_invite_requests()] == ["b@umich.edu", "a@umich.edu"]
    assert ds.list_invites() == [] and ds.list_subscribers() == []            # separate from both


def test_invitation_directory_backfills_once_without_changing_records(ds, monkeypatch):
    from scripts.index_invites import backfill
    monkeypatch.setattr(time, "sleep", lambda _: None)
    code = {"PK": "INVITE#OLD", "SK": "META", "expires_at": "2099-01-01", "note": "old"}
    req = {"PK": "INVREQ#a@example.org", "SK": "META", "email": "a@example.org",
           "name": "A", "status": "pending", "ttl": 4000000000}
    for row in [code, req] + [{"PK": "USER#lab", "SK": f"HIST#{n}"} for n in range(22)]:
        ds.table.put_item(Item=row)
    backfill(ds)
    assert ds.table.get_item(Key={"PK": code["PK"], "SK": "META"})["Item"] == code
    assert ds.table.get_item(Key={"PK": req["PK"], "SK": "META"})["Item"] == req
    pointers = [row for row in items(ds.table) if "target" in row]
    assert {row["target"] for row in pointers} == {code["PK"], req["PK"]}
    assert next(row for row in pointers if row["target"] == req["PK"])["ttl"] == req["ttl"]
    monkeypatch.setattr(ds.table, "scan", lambda **kw: pytest.fail("repeat scan"))
    backfill(ds)
    assert ds.use_invite("OLD", "a@example.org")
    assert not ds.use_invite("OLD", "b@example.org")
    assert ds.list_invites()[0]["used_by"] == "a@example.org"
    assert ds.decide_invite_request(req["email"], "rejected", "admin")
    assert ds.list_invite_requests()[0]["status"] == "rejected"


def test_directory_handles_missing_targets_and_unprocessed_keys(ds, monkeypatch):
    monkeypatch.setattr(ds.table, "scan", lambda **kw: pytest.fail("admin scan"))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ds.index_invite("INVITE#orphan")
    codes = ds.create_invites(23)
    assert ds.request_invite("a@example.org", "A")
    assert len(ds.list_invite_requests()) == 1
    calls = []
    real = ds.db.batch_get_item

    def partial(RequestItems):
        calls.append(RequestItems)
        if len(calls) == 1:
            return {"Responses": {}, "UnprocessedKeys": RequestItems}
        return real(RequestItems=RequestItems)

    monkeypatch.setattr(ds.db, "batch_get_item", partial)
    assert {i["code"] for i in ds.list_invites()} == set(codes)
    assert len(calls) == 3 and calls[0] == calls[1]
    assert all(len(c["LitFetch"]["Keys"]) <= 20 for c in calls)


def test_directory_resume_after_interruption(ds, monkeypatch):
    from scripts.index_invites import backfill
    from digest.dynamo_store import DIRECTORY_MARKER

    monkeypatch.setattr(time, "sleep", lambda _: None)
    old = {"PK": "INVREQ#old@example.org", "SK": "META", "ttl": 4000000000}
    ds.table.put_item(Item=old)
    ds.index_invite(old["PK"], ttl=4100000000)
    cursor = {"PK": "INVITE#A", "SK": "META"}
    ds.table.put_item(Item={**DIRECTORY_MARKER, "cursor": cursor})
    real_scan = ds.table.scan
    seen = []

    def scan(**kw):
        seen.append(kw.get("ExclusiveStartKey"))
        return real_scan(**kw)

    monkeypatch.setattr(ds.table, "scan", scan)
    assert not ds.directory_ready()
    backfill(ds)
    assert seen[0] == cursor and ds.directory_ready()
    pointer, = ds.table.query(KeyConditionExpression="PK = :pk",
                              ExpressionAttributeValues={":pk": "ADMIN#INVREQ"})["Items"]
    assert pointer["ttl"] == 4100000000
