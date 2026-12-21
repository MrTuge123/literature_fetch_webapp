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


def scheduled_users(store, hour):
    slots = store.digest_slots()
    if hour == hours()[0]:
        for index, sid in enumerate(store.list_subscribers()):
            if slots.get(sid) not in hours():
                slots[sid] = store.assign_slot(sid, hours()[index % len(hours())], slots.get(sid))
    return sorted(sid for sid, slot in slots.items() if slot == hour and store.active(sid))
