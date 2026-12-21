"""Weekly digest slots are local New York hours, even on delayed invocations."""
import datetime as dt
import os
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")


def hours():
    return tuple(map(int, os.getenv("LITFETCH_DIGEST_HOURS", "7,8,9,10,11,12").split(",")))


def scheduled_time(timestamp):
    when = dt.datetime.fromisoformat(timestamp)
    if when.tzinfo is None:
        raise ValueError("scheduled_time needs a timezone")
    local = when.astimezone(EASTERN)
    if local.weekday() or local.hour not in hours():
        raise ValueError("unexpected Monday schedule time")
    return local.date().isoformat(), local.hour


NEW_USER_TOKENS = 25_000


def balance(weights, slots, existing):
    """Keep valid assignments. Place the largest unassigned jobs first."""
    loads = dict.fromkeys(slots, 0)
    result = {}
    for sid, weight in weights.items():
        if existing.get(sid) in loads:
            hour = existing[sid]
            result[sid] = hour
            loads[hour] += weight
    for sid in sorted(weights.keys() - result.keys(), key=lambda u: (-weights[u], u)):
        hour = min(loads, key=loads.get)
        result[sid] = hour
        loads[hour] += weights[sid]
    return result, loads


def plan(store, slots, *, initial=None, apply=False):
    existing = store.digest_slots()
    users = store.list_subscribers()
    initial = initial or {}
    if any(sid not in users or hour not in slots for sid, hour in initial.items()):
        raise ValueError("initial assignments require active subscribers and configured hours")
    weights = {sid: store.peak_digest_tokens(sid) or NEW_USER_TOKENS for sid in users}
    result, loads = balance(weights, slots, initial | existing)
    if apply:
        for sid, hour in result.items():
            if existing.get(sid) != hour:
                assigned = store.assign_slot(sid, hour, existing.get(sid))
                if assigned != hour:
                    raise RuntimeError("concurrent schedule change, retry planning")
    # A full bucket plus replenishment between the first and last slot.
    capacity = 200_000 + (slots[-1] - slots[0]) * 200_000 // 24
    total = sum(loads.values())
    print(f"Projected Monday tokens: {total}, slot loads: {loads}")
    if total >= min(270_000, capacity - 10_000):
        print(f"Warning: projected Groq usage near capacity ({capacity}). Review digestHours.")
    return result, loads


def scheduled_users(store, hour):
    # Reconcile new signups once per Monday. Later invocations only query the
    # small assignment partition and check for pauses/deletions before enqueue.
    slots = plan(store, hours(), apply=True)[0] if hour == hours()[0] else store.digest_slots()
    return sorted(sid for sid, slot in slots.items() if slot == hour and store.active(sid))
