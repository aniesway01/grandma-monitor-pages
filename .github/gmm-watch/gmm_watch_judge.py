import argparse
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from gmm_watch_notices import FAULT, REMIND, SHANGHAI, decide, parse_time

HOST = "shenzhen-lenovo"
SNAPSHOT_STALE_AFTER = timedelta(hours=36)
STATUS_STALE_AFTER = timedelta(hours=30)
NO_FRAMES_AFTER = timedelta(hours=30)
NOT_SHIPPED_AFTER = timedelta(hours=36)
DVR_KEEP_DAYS = 36
SILENT_WITHIN_DAYS = 2
ONE_WINDOW = timedelta(hours=6)
RISK_MARGIN_DAYS = 5
DISKS = {"frames_disk": ("frames_free_gb", 150, 50), "data_disk": ("data_free_gb", 25, 15)}
CAMERA_CODES = {ch: f"camera_silent_CH{ch:02d}" for ch in range(1, 7)}
ADVICE = {
    "snapshot_missing": "no readable health snapshot: check gmm-health.timer on the host and the /health worker",
    "snapshot_stale": "the host stopped reporting: check power, network and the proxy; "
                      "the recorder overwrites footage after 36 days",
    "frames_disk": "picture disk: below 150 GB is a reminder, below 50 GB or folder missing is a fault; "
                   "check that the disk is mounted, then check that uploads run",
    "data_disk": "system disk: below 25 GB is a reminder, below 15 GB or folder missing is a fault; "
                 "delete files that are not needed",
    "grab_silent": "grab wrote no status for 30 hours: check gmm-grab.timer, gmm-grab.service and its log",
    "no_new_frames": "no frame saved for 30 hours while frames are missing: check the recorder link and the grab log",
    "grab_waits_for_upload": "grab is paused because pictures wait for upload: check ship.json, the upload log, "
                             "the Drive token and the relay",
    "footage_at_risk": "the recorder overwrites the oldest ungrabbed day in less than 5 days: get grab running",
    "recorder_silent": "the recorder has no footage of any camera for a whole day in the last two days: check its hard disk "
                       "and its recording settings; do not restart it",
    **{code: f"camera {ch} gave no picture for two days while other cameras did: check its power, cable and lens, "
             "and its channel on the recorder; do not restart the recorder" for ch, code in CAMERA_CODES.items()},
    "ship_silent": "the upload program wrote no status for 30 hours: check its timer, service and log",
    "upload_stalled": "packs wait but none was confirmed for 36 hours: check the Drive token, relay and upload log",
    "packs_skipped": "pictures of some hour are lost or unreadable on the host: check the upload log and the picture disk",
}


class Findings(NamedTuple):
    found: dict
    unknown: set
    stopped: bool = False
    waiting_since: datetime | None = None


def positive(value):
    return isinstance(value, int) and value > 0


def disk_level(free, low, critical):
    if not isinstance(free, (int, float)) or free < critical:
        return FAULT
    return REMIND if free < low else None


def is_silent(part, taken):
    at = parse_time(part.get("at"))
    return at is None or taken - at > STATUS_STALE_AFTER


def footage_at_risk(grab, now):
    try:
        oldest = date.fromisoformat(grab.get("oldest_pending"))
    except (TypeError, ValueError):
        return False
    left = oldest + timedelta(days=DVR_KEEP_DAYS) - now.astimezone(SHANGHAI).date()
    return left.days < RISK_MARGIN_DAYS


def newest_skipped(grab):
    try:
        return max(map(date.fromisoformat, grab.get("skipped_days")), default=None)
    except (TypeError, ValueError):
        return None


def recorder_findings(grab):
    at, got = parse_time(grab.get("at")), parse_time(grab.get("last_got"))
    newest = newest_skipped(grab)
    if newest is not None and (at.astimezone(SHANGHAI).date() - newest).days <= SILENT_WITHIN_DAYS:
        return {"recorder_silent": FAULT}, set()
    got_none = positive(grab.get("missing")) and (got is None or at - got > ONE_WINDOW)
    return {}, {"recorder_silent"} if got_none else set()


def camera_findings(grab):
    silent = grab.get("silent_cameras")
    if not isinstance(silent, list):
        return {}, set(CAMERA_CODES.values())
    return {code: FAULT for ch, code in CAMERA_CODES.items() if ch in silent}, set()


def grab_findings(grab, taken, now):
    found = {"footage_at_risk": FAULT} if footage_at_risk(grab, now) else {}
    if is_silent(grab, taken):
        unknown = {"no_new_frames", "grab_waits_for_upload", "footage_at_risk", "recorder_silent",
                   *CAMERA_CODES.values()} - set(found)
        return {**found, "grab_silent": FAULT}, unknown
    silent, unknown = recorder_findings(grab)
    cameras, unjudged = camera_findings(grab)
    found.update(silent | cameras)
    got = parse_time(grab.get("last_got"))
    if positive(grab.get("missing")) and (got is None or taken - got > NO_FRAMES_AFTER):
        found["grab_waits_for_upload" if grab.get("waiting_for_upload") is True else "no_new_frames"] = FAULT
    return found, unknown | unjudged


def ship_findings(ship, taken, waiting_since):
    if is_silent(ship, taken):
        return {"ship_silent": FAULT}, {"upload_stalled", "packs_skipped"}, waiting_since
    waiting = positive(ship.get("waiting_packs"))
    if not waiting:
        waiting_since = None
    elif waiting_since is None or waiting_since > taken:
        waiting_since = taken
    shipped = parse_time(ship.get("last_shipped")) or waiting_since
    stalled = waiting and taken - max(shipped, waiting_since) > NOT_SHIPPED_AFTER
    found = {"upload_stalled": FAULT} if stalled else {}
    if positive(ship.get("skipped")):
        found["packs_skipped"] = FAULT
    return found, set(), waiting_since


def blind(code, waiting_since):
    return Findings({code: FAULT}, set(ADVICE) - {code}, waiting_since=waiting_since)


def sight(snapshot, now):
    taken = parse_time(snapshot.get("ts"))
    if taken is None or not all(key in snapshot for key, _, _ in DISKS.values()):
        return "snapshot_missing", None
    return ("snapshot_stale" if now - taken > SNAPSHOT_STALE_AFTER else None), taken


def disk_findings(snapshot):
    levels = {code: disk_level(snapshot[key], low, critical) for code, (key, low, critical) in DISKS.items()}
    return {code: level for code, level in levels.items() if level}


def section(snapshot, name):
    part = snapshot.get(name)
    return part if isinstance(part, dict) else {}


def assess(snapshot, waiting_since, now):
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    problem, taken = sight(snapshot, now)
    if problem:
        return blind(problem, waiting_since)
    grab = section(snapshot, "grab")
    grabbed, grab_unknown = grab_findings(grab, taken, now)
    shipped, ship_unknown, waiting_since = ship_findings(section(snapshot, "ship"), taken, waiting_since)
    stopped = grab.get("stopped_by_disk") is True and not is_silent(grab, taken)
    found = {**disk_findings(snapshot), **grabbed, **shipped}
    return Findings(found, grab_unknown | ship_unknown, stopped, waiting_since)


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def check(health_path, state_path, now):
    state = read_json(state_path)
    findings = assess(read_json(health_path).get(HOST), parse_time(state.get("waiting_since")), now)
    verdict, updated = decide(state, findings, now)
    if updated != state:
        target = Path(state_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(updated, indent=1) + "\n", encoding="utf-8")
    return verdict


def summary(verdict):
    parts = []
    for title, names in (("fault", verdict.faults), ("reminder", verdict.reminders),
                         ("recovered", verdict.recovered)):
        stopped = verdict.stopped and title != "recovered"
        labels = [f"{name} (grabbing stopped)" if stopped and name in DISKS else name for name in names]
        if labels:
            parts.append(f"{title}: {', '.join(labels)}")
    return " | ".join(parts) or "no problems"


def main(argv=None, now=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--health", required=True)
    parser.add_argument("--state", required=True)
    args = parser.parse_args(argv)
    verdict = check(args.health, args.state, now or datetime.now(SHANGHAI))
    line = summary(verdict)
    print(f"action={verdict.action} {line}")
    for name in dict.fromkeys(verdict.faults + verdict.reminders):
        print(f"  {name}: {ADVICE[name]}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"action={verdict.action}\nreasons={line}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
