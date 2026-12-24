from datetime import datetime, timedelta, timezone
from typing import NamedTuple

SHANGHAI = timezone(timedelta(hours=8))
SAME_INCIDENT_WITHIN = timedelta(hours=24)
FAULT, REMIND = "fault", "remind"
SCHEDULE = {FAULT: ((0, 2, 6), 7), REMIND: ((0,), 14)}
OTHER_REASON = {"no_new_frames": "grab_waits_for_upload", "grab_waits_for_upload": "no_new_frames"}


class Verdict(NamedTuple):
    action: str
    faults: list
    reminders: list
    recovered: list
    stopped: bool


def parse_time(text):
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=SHANGHAI)


def valid_entry(key, entry, now):
    if key.partition(":")[2] not in SCHEDULE or not isinstance(entry, dict):
        return False
    since = parse_time(entry.get("since"))
    closed_ok = entry.get("closed") is None or parse_time(entry["closed"]) is not None
    return since is not None and since <= now and type(entry.get("sent")) is int and closed_ok


def expired(entry, now):
    closed = parse_time(entry.get("closed"))
    return closed is not None and now - closed > SAME_INCIDENT_WITHIN


def reopen(entry, now):
    if entry is None or expired(entry, now):
        return {"since": now.isoformat(), "sent": 0, "told": False, "closed": None}
    return {**entry, "closed": None}


def close_gone(entries, current, unknown, now):
    kept, recovered = {}, []
    for key, entry in entries.items():
        code = key.partition(":")[0]
        if key in current:
            continue
        if code not in unknown and entry.get("closed") is None:
            changed = current.get(f"{OTHER_REASON.get(code)}:{FAULT}")
            if changed:
                changed["told"] = bool(changed.get("told") or entry.get("told"))
            elif entry.get("told") and f"{code}:{FAULT}" not in current:
                recovered.append(key)
            entry = {**entry, "told": False, "closed": now.isoformat()}
        if not expired(entry, now):
            kept[key] = entry
    return kept, recovered


def notices_due(key, entry, today):
    early, every = SCHEDULE[key.partition(":")[2]]
    days = (today - parse_time(entry["since"]).astimezone(SHANGHAI).date()).days
    return sum(day <= days for day in early) + max(0, days - early[-1]) // every


def codes_at(keys, level):
    return [key for key in keys if key.endswith(f":{level}")]


def names(keys):
    return [key.partition(":")[0] for key in keys]


def stored_entries(state, now):
    stored = state.get("problems")
    return {key: entry for key, entry in (stored if isinstance(stored, dict) else {}).items()
            if valid_entry(key, entry, now)}


def action_for(current, pending, recovered, mailed_today):
    new_fault = any(current[key]["sent"] == 0 for key in codes_at(pending, FAULT))
    if pending and (new_fault or not mailed_today):
        return "alert"
    if codes_at(recovered, FAULT):
        return "alert" if pending else "recovered"
    return "none"


def mark_sent(current, due):
    return {key: {**entry, "sent": max(entry["sent"], due[key]), "told": True} for key, entry in current.items()}


def packed(mailed_day, problems, waiting_since):
    state = {"mailed_day": mailed_day, "problems": problems,
             "waiting_since": waiting_since and waiting_since.isoformat()}
    return {name: value for name, value in state.items() if value}


def decide(state, findings, now):
    today = now.astimezone(SHANGHAI).date()
    entries = stored_entries(state, now)
    current = {key: reopen(entries.get(key), now)
               for key in (f"{code}:{level}" for code, level in findings.found.items())}
    kept, recovered = close_gone(entries, current, findings.unknown, now)
    due = {key: notices_due(key, entry, today) for key, entry in current.items()}
    pending = [key for key, entry in current.items() if due[key] > entry["sent"]]
    mailed_day = state.get("mailed_day")
    action = action_for(current, pending, recovered, mailed_day == today.isoformat())
    if action != "none":
        mailed_day, current = today.isoformat(), mark_sent(current, due)
    verdict = Verdict(action, names(codes_at(current, FAULT)), names(codes_at(current, REMIND)),
                      names(recovered), findings.stopped)
    return verdict, packed(mailed_day, {**kept, **current}, findings.waiting_since)
