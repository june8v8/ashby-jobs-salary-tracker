"""Fetch Ashby job listings or compare them with a local snapshot."""
import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

ACTOR = "turquoise_trombone_nct~ashby-jobs-salary-bands"
ENDPOINT = f"https://api.apify.com/v2/actors/{ACTOR}/run-sync-get-dataset-items"
BOARD = re.compile(r"(?:https://jobs\.ashbyhq\.com/)?([a-zA-Z0-9][a-zA-Z0-9_-]{0,79})/?")
SALARY = ("has_salary", "salary_min", "salary_max", "salary_currency",
          "salary_interval", "salary_band_count", "salary_bands")
ROLE = ("title", "department", "team", "employment_type", "workplace_type",
        "is_remote", "location", "secondary_locations", "job_url", "apply_url", "published_at")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(settings):
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("Set APIFY_TOKEN to your Apify API token.")
    cap = settings["limit"] * 2 / 1000
    request = Request(
        f"{ENDPOINT}?format=json&maxTotalChargeUsd={cap:.3f}",
        data=json.dumps(settings).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with build_opener(NoRedirects()).open(request, timeout=310) as response:
            status = response.status
            headers = response.headers
            rows = json.load(response)
    except HTTPError as error:
        raise ValueError(f"Apify returned HTTP {error.code}. Check your run before retrying.") from None
    except (OSError, HTTPException, json.JSONDecodeError, UnicodeError):
        raise ValueError("Could not read the response. Check your run before retrying.") from None
    if status not in (200, 201) or not isinstance(rows, list):
        raise ValueError("Expected a successful response with a JSON array.")
    for field, expected in (("Offset", 0), ("Count", len(rows)), ("Total", len(rows))):
        if headers.get(f"X-Apify-Pagination-{field}") != str(expected):
            raise ValueError("Cannot verify a complete dataset page.")
    return rows


def index(rows, settings):
    if not isinstance(rows, list) or len(rows) > settings["limit"]:
        raise ValueError("Invalid dataset size.")
    boards = {name.casefold() for name in settings["boards"]}
    jobs = {}
    for row in rows:
        if not isinstance(row, dict) or not all(field in row for field in SALARY + ROLE):
            raise ValueError("Incomplete job record.")
        if not all(isinstance(row.get(field), str) and row[field].strip()
                   for field in ("job_id", "board", "title", "job_url")):
            raise ValueError("Missing job identity or title.")
        key = (row["board"].casefold(), row["job_id"])
        if key[0] not in boards or key in jobs:
            raise ValueError("Unexpected board or duplicate job ID.")
        bands = row["salary_bands"]
        locations = row["secondary_locations"]
        if (not isinstance(bands, list) or len(bands) != row["salary_band_count"]
                or not all(isinstance(band, dict) and
                           {"tier_id", "tier", "min", "max", "currency", "interval"} <= band.keys()
                           for band in bands)
                or not isinstance(locations, list)
                or not all(isinstance(place, str) for place in locations)):
            raise ValueError("Invalid salary bands or locations.")
        jobs[key] = row
    return jobs


def compare(previous, current):
    changes = []
    for key, row in current.items():
        if key not in previous:
            changes.append({"event": "new_match", "job": row})
            continue
        before = previous[key]
        fields = {}
        for field in SALARY + ROLE:
            old, new = before[field], row[field]
            if field in ("salary_bands", "secondary_locations"):
                if sorted(old, key=canonical) == sorted(new, key=canonical):
                    continue
            if old != new:
                fields[field] = {"before": old, "after": new}
        if fields:
            changes.append({"event": "changed", "job": row, "fields": fields})
    for key, row in previous.items():
        if key not in current:
            changes.append({"event": "possibly_no_longer_matching", "job": row})
    return changes


def canonical(value):
    return json.dumps(value, sort_keys=True)


def update(settings, rows, saved):
    current = index(rows, settings)
    report = {"matches": len(rows), "boards": {}, "events": []}
    if len(rows) == settings["limit"]:
        report["status"] = "limit_reached"
        return report, None
    if not rows:
        report["status"] = "empty"
        return report, None

    checked = datetime.now(timezone.utc).isoformat()
    snapshots = saved.copy()
    for name in settings["boards"]:
        board = name.casefold()
        jobs = {key: row for key, row in current.items() if key[0] == board}
        if not jobs:
            report["boards"][name] = {"status": "empty"}
            continue
        if board in saved:
            prior = saved[board]
            previous = index(prior["jobs"], settings)
            if not previous or any(key[0] != board for key in previous):
                raise ValueError("Invalid board snapshot.")
            report["boards"][name] = {"status": "compared", "since": prior["checked_at"]}
            report["events"].extend(compare(previous, jobs))
        else:
            report["boards"][name] = {"status": "baseline"}
        snapshots[board] = {"checked_at": checked, "jobs": list(jobs.values())}
    report.update(status="ok", checked_at=checked)
    return report, snapshots


def watch(settings, path):
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A check is already running for this snapshot.") from None
        saved = {}
        if path.exists():
            state = json.loads(path.read_text(encoding="utf-8"))
            if state["actor"] != ACTOR or state["input"] != settings:
                raise ValueError("Search changed. Choose another --snapshot path.")
            saved = state["boards"]
            if not isinstance(saved, dict):
                raise ValueError("Invalid board snapshot.")
        report, snapshots = update(settings, fetch(settings), saved)
        if snapshots is not None:
            state = {"actor": ACTOR, "input": settings, "boards": snapshots}
            with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
                try:
                    json.dump(state, tmp, allow_nan=False)
                    tmp.close()
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
        return report


def demo_job():
    band = {"tier_id": None, "tier": None, "min": 80000, "max": 100000,
            "currency": "USD", "interval": "1 YEAR"}
    job = {field: None for field in ROLE}
    job.update(board="example", job_id="a", title="Analyst", secondary_locations=[],
               job_url="https://jobs.ashbyhq.com/example/a", has_salary=True,
               salary_min=80000, salary_max=100000, salary_currency="USD",
               salary_interval="1 YEAR", salary_bands=[band], salary_band_count=1)
    return job


def demo():
    settings = {"boards": ["example"], "limit": 5}
    job = demo_job()
    previous = dict(job, job_id="b", job_url="https://jobs.ashbyhq.com/example/b")
    changed = dict(job, salary_max=110000, salary_bands=[dict(job["salary_bands"][0], max=110000)])
    added = dict(job, job_id="c", title="Designer", job_url="https://jobs.ashbyhq.com/example/c")
    first, saved = update(settings, [job, previous], {})
    second, _ = update(settings, [changed, added], saved)
    return {"day_one": first, "day_two": second}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", action="append", help="Repeat for up to five authorized boards.")
    parser.add_argument("--query", default="")
    parser.add_argument("--remote", action="store_true")
    parser.add_argument("--all-jobs", action="store_true", help="Include jobs without salary bands.")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--snapshot", type=Path, help="Compare with this local file on each run.")
    parser.add_argument("--demo", action="store_true", help="Use fictional data offline.")
    args = parser.parse_args()
    if args.demo:
        return demo()
    boards = []
    for value in args.board or ["openai"]:
        match = BOARD.fullmatch(value)
        if not match or (value.endswith("/") and not value.startswith("https://")):
            parser.error("Use a board name or an https://jobs.ashbyhq.com/ board URL.")
        boards.append(match[1])
    if not 1 <= len(boards) <= 5 or len({name.casefold() for name in boards}) != len(boards):
        parser.error("Supply one to five distinct boards.")
    if not 1 <= args.limit <= 500 or len(args.query) > 200:
        parser.error("Use a limit of 1–500 and a query of up to 200 characters.")
    settings = {"boards": boards, "query": args.query, "remote": args.remote,
                "salaryOnly": not args.all_jobs, "limit": args.limit}
    if args.snapshot:
        return watch(settings, args.snapshot.expanduser())
    rows = fetch(settings)
    index(rows, settings)
    return rows


if __name__ == "__main__":
    try:
        print(json.dumps(main(), indent=2, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError, ImportError) as error:
        sys.exit(f"Check failed: {error}")
