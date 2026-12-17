"""Fetch Strava run/bike/weight-training activities for a given date and
write them to a daily markdown log file.

Reads credentials from .env (STRAVA_CLIENT_ID, STRAVA_CLIENT_SECRET,
STRAVA_REFRESH_TOKEN), refreshes the access token, fetches activities whose
local start date matches the target date, filters to runs, bicycle rides,
and weight-training sessions, and writes the per-activity stats into a log
file named `log-<year>-<month>-<day>-<dayofweek>.md` in the chosen
directory.

If the file does not yet exist it is created empty; only blocks for activity
types that actually occurred are added. If the file already exists, any
`[time of day]` placeholders are filled and extra activities are added.
Activity blocks are then ordered by start time.

Usage:
    python strava-obsidian.py                                 # today, current dir
    python strava-obsidian.py --date 2026-05-27               # specific date
    python strava-obsidian.py --date_range 2026-03-24 2026-06-09  # inclusive range
    python strava-obsidian.py --dir /path/to/vault            # output directory
    python strava-obsidian.py --date 2026-05-27 --dir ./logs  # both
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

TOKEN_URL = "https://www.strava.com/oauth/token"
ACTIVITIES_URL = "https://www.strava.com/api/v3/athlete/activities"
ACTIVITY_URL = "https://www.strava.com/api/v3/activities"  # single activity detail

METERS_PER_MILE = 1609.344
METERS_PER_FOOT = 0.3048

PLACEHOLDER = "[time of day]"
DESCRIPTION_BULLET = "- Description"

# A filled heading's time of day, e.g. the "2:33PM" in "# Run 2:33PM #long_run".
TIME_OF_DAY_RE = re.compile(r"\b\d{1,2}:\d{2}[AP]M\b")
TIME_OF_DAY_FORMAT = "%I:%M%p"


# --- Activity kinds ---------------------------------------------------------

@dataclass(frozen=True)
class ActivityKind:
    """One supported activity type and the markdown block used for it."""
    name: str                        # short label for logging
    heading_prefix: str              # "# Run", "# Bike", "# #Strength"
    sport_keywords: tuple[str, ...]  # match Strava's sport_type substring
    template_lines: tuple[str, ...]  # heading + body lines for fresh blocks
    # Strava `workout_type` value -> tag appended to the heading.
    workout_tags: tuple[tuple[int, str], ...] = ()

    def matches_activity(self, act: dict[str, Any]) -> bool:
        s = act.get("sport_type") or act.get("type") or ""
        return any(k in s for k in self.sport_keywords)

    def matches_heading(self, heading: str) -> bool:
        return heading.startswith(self.heading_prefix)

    def workout_tag(self, act: dict[str, Any]) -> str | None:
        return dict(self.workout_tags).get(act.get("workout_type"))

    @property
    def description_indent(self) -> str | None:
        """Indent of the template's `- Description` bullet, or None if absent."""
        for line in self.template_lines:
            if line.strip() == DESCRIPTION_BULLET:
                return line[: len(line) - len(line.lstrip())]
        return None


# Body shared by Run and Bike: the stats line, then the link / description /
# private-note bullets nested under it.
_RUN_BIKE_BODY = (
    "- 📏 mi, ⏱️, ⛰️ ft, ↔️❤️ bpm, ⬆️❤️ bpm\n",
    f"\t{DESCRIPTION_BULLET}\n",
)

KINDS: tuple[ActivityKind, ...] = (
    ActivityKind(
        name="run", heading_prefix="# Run",
        sport_keywords=("Run",),
        template_lines=("# Run [time of day]\n", *_RUN_BIKE_BODY),
        # Strava run workout_type: 0 default, 1 race, 2 long run, 3 workout.
        workout_tags=((2, "#long_run"), (3, "#runworkout")),
    ),
    ActivityKind(
        name="bike", heading_prefix="# Bike",
        sport_keywords=("Ride", "Bike"),
        template_lines=("# Bike [time of day]\n", *_RUN_BIKE_BODY),
    ),
    ActivityKind(
        # No stats line, so the link / description / private-note bullets sit
        # at the top level. Strava's set/rep tracker isn't exposed by the
        # public API, so the description is the only source of exercise data.
        name="strength", heading_prefix="# #Strength",
        sport_keywords=("WeightTraining",),
        template_lines=("# #Strength [time of day]\n", f"{DESCRIPTION_BULLET}\n"),
    ),
)


# --- Strava API -------------------------------------------------------------

def refresh_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    """Exchange the refresh token for a short-lived access token."""
    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    token = payload.get("access_token")
    if not token:
        raise RuntimeError(f"no access_token in response: {payload}")
    return token


def strava_get(
    url: str, access_token: str, params: dict[str, Any] | None = None
) -> requests.Response:
    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        params=params,
        timeout=30,
    )
    resp.raise_for_status()
    return resp


def local_start_date(act: dict[str, Any]) -> dt.date | None:
    s = act.get("start_date_local") or ""
    try:
        return dt.datetime.fromisoformat(s.rstrip("Z")).date()
    except ValueError:
        return None


def fetch_activities_between(
    access_token: str, first: dt.date, last: dt.date
) -> list[dict[str, Any]]:
    """Return activities whose local start date is in [first, last].

    Uses a UTC window padded by a day on each side for the API's
    after/before params so we don't miss activities recorded in any
    timezone, then filters by local date.
    """
    start = dt.datetime.combine(
        first - dt.timedelta(days=1), dt.time.min, tzinfo=dt.timezone.utc
    )
    end = dt.datetime.combine(
        last + dt.timedelta(days=1), dt.time.max, tzinfo=dt.timezone.utc
    )
    base_params = {
        "after": int(start.timestamp()),
        "before": int(end.timestamp()),
        "per_page": 200,  # Strava's max page size
    }

    activities: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = strava_get(
            ACTIVITIES_URL, access_token, {**base_params, "page": page}
        ).json()
        if not batch:
            break
        activities.extend(batch)
        page += 1

    return [
        a for a in activities
        if (d := local_start_date(a)) is not None and first <= d <= last
    ]


def fetch_activity_detail(access_token: str, activity_id: int) -> dict[str, Any]:
    """Fetch one activity's DetailedActivity. Needed for fields like
    `description` that aren't included in the list endpoint's SummaryActivity.
    """
    return strava_get(f"{ACTIVITY_URL}/{activity_id}", access_token).json()


# --- Formatting -------------------------------------------------------------

def format_duration(seconds: int | float | None) -> str:
    """`h:mm:ss` for >=1h, `m:ss` for shorter activities, `""` for None."""
    if seconds is None:
        return ""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def format_time_of_day(start_date_local: str) -> str:
    parsed = dt.datetime.fromisoformat(start_date_local.rstrip("Z"))
    return parsed.strftime("%-I:%M%p")


def render_data_line(act: dict[str, Any]) -> str:
    distance_mi = (act.get("distance") or 0) / METERS_PER_MILE
    duration = format_duration(act.get("moving_time") or act.get("elapsed_time"))
    elev_ft = (act.get("total_elevation_gain") or 0) / METERS_PER_FOOT
    avg_hr = act.get("average_heartrate")
    max_hr = act.get("max_heartrate")
    avg = f"{avg_hr:.0f}" if avg_hr else ""
    mx = f"{max_hr:.0f}" if max_hr else ""
    return (
        f"- 📏{distance_mi:.2f} mi, ⏱️{duration}, ⛰️{elev_ft:.0f} ft, "
        f"↔️❤️{avg} bpm, ⬆️❤️{mx} bpm"
    )


# --- Markdown blocks --------------------------------------------------------

Block = tuple[str, list[str]]  # (heading_line, body_lines)


def parse_blocks(lines: list[str]) -> list[Block]:
    """Split lines into (heading, body) blocks at every `# ` heading.

    The first block always holds the preamble (lines before any heading) and
    uses `""` as its heading. The input's final line is normalized to end
    with `\\n` so that blocks appended later start on a fresh line — without
    this, an existing file whose last line wasn't newline-terminated would
    cause the next heading to run on to the same line.
    """
    if lines and not lines[-1].endswith("\n"):
        lines = lines[:-1] + [lines[-1] + "\n"]

    blocks: list[Block] = []
    heading = ""
    body: list[str] = []
    for line in lines:
        if line.startswith("# "):
            blocks.append((heading, body))
            heading, body = line, []
        else:
            body.append(line)
    blocks.append((heading, body))
    return blocks


def render_blocks(blocks: list[Block]) -> str:
    out: list[str] = []
    for heading, body in blocks:
        if heading:
            out.append(heading)
        out.extend(body)
    return "".join(out)


def _nonempty_lines(text: str | None) -> list[str]:
    return [s.strip() for s in (text or "").splitlines() if s.strip()]


def render_notes(act: dict[str, Any], indent: str) -> list[str]:
    """Bullets (without trailing newlines) for the activity link, each line
    of the public description, and the private note.

    The private note's first line goes on a labeled bullet; any further lines
    are nested beneath it so they stay distinguishable from the description.
    """
    activity_id = act.get("id")
    public_url = f"https://strava.com/activities/{activity_id}"
    print(f"Public url: {public_url}")
    lines = [f"{indent}- {public_url}"]
    lines += [f"{indent}- {s}" for s in _nonempty_lines(act.get("description"))]
    private = _nonempty_lines(act.get("private_note"))
    if private:
        lines.append(f"{indent}- notes: {private[0]}")
        lines += [f"{indent}\t- {s}" for s in private[1:]]
    return lines


def fill_block(
    heading: str, body: list[str], act: dict[str, Any], kind: ActivityKind
) -> Block:
    """Fill `[time of day]` (plus any workout tag), the 📏 data line, and the
    `- Description` bullet.

    If the body has no `- Description` bullet — e.g. a bare
    `# #Strength [time of day]` heading from a daily-note template — the notes
    are added at the end of the body, at the indent the kind's own template
    uses.
    """
    time_text = format_time_of_day(act["start_date_local"])
    tag = kind.workout_tag(act)
    if tag:
        time_text += f" {tag}"
    new_heading = heading.replace(PLACEHOLDER, time_text)

    new_body: list[str] = []
    wrote_notes = False
    for line in body:
        newline = "\n" if line.endswith("\n") else ""
        if "📏" in line:
            new_body.append(render_data_line(act) + newline)
        elif line.strip() == DESCRIPTION_BULLET:
            indent = line[: len(line) - len(line.lstrip())]
            new_body.extend(n + newline for n in render_notes(act, indent))
            wrote_notes = True
        else:
            new_body.append(line)

    if not wrote_notes and kind.description_indent is not None:
        # Insert before any trailing blank lines so spacing between blocks
        # is preserved.
        end = len(new_body)
        while end > 0 and not new_body[end - 1].strip():
            end -= 1
        new_body[end:end] = [
            n + "\n" for n in render_notes(act, kind.description_indent)
        ]
    return new_heading, new_body


def heading_time(heading: str) -> str | None:
    """The time of day in a filled heading, e.g. "2:33PM" from
    "# Run 2:33PM #long_run". None for placeholder or non-activity headings.
    """
    m = TIME_OF_DAY_RE.search(heading)
    return m.group(0) if m else None


def is_activity_heading(heading: str) -> bool:
    return any(k.matches_heading(heading) for k in KINDS)


def existing_times(blocks: list[Block], kind: ActivityKind) -> set[str]:
    """Times of day already written under filled headings of the given kind."""
    times: set[str] = set()
    for heading, _ in blocks:
        if not kind.matches_heading(heading) or PLACEHOLDER in heading:
            continue
        t = heading_time(heading)
        if t:
            times.add(t)
    return times


def fill_or_insert(
    blocks: list[Block],
    activities: list[dict[str, Any]],
    kind: ActivityKind,
) -> list[Block]:
    """Fill `[time of day]` placeholders for this kind, then append the rest."""
    if not activities:
        return blocks

    already = existing_times(blocks, kind)
    pending = [
        a for a in activities
        if format_time_of_day(a["start_date_local"]) not in already
    ]
    if not pending:
        return blocks

    result = list(blocks)
    idx = 0

    # Pass 1: fill any heading with a [time of day] placeholder.
    for i, (heading, body) in enumerate(result):
        if idx >= len(pending):
            break
        if kind.matches_heading(heading) and PLACEHOLDER in heading:
            result[i] = fill_block(heading, body, pending[idx], kind)
            idx += 1

    # Pass 2: append fresh blocks built from the kind's template. Insert after
    # the last existing activity block (of any kind) so activities stay
    # together; sort_by_time_of_day then puts them in chronological order. If
    # there are no activity blocks yet, append at the end of the file.
    if idx < len(pending):
        insert_at = len(result)
        for i, (heading, _) in enumerate(result):
            if is_activity_heading(heading):
                insert_at = i + 1
        for act in pending[idx:]:
            block = fill_block(
                kind.template_lines[0], list(kind.template_lines[1:]), act, kind
            )
            result.insert(insert_at, block)
            insert_at += 1

    return result


def sort_by_time_of_day(blocks: list[Block]) -> list[Block]:
    """Reorder filled activity blocks chronologically by start time.

    Only blocks whose heading is an activity heading with a time get moved,
    and they're shuffled among the positions they already occupy — so the
    preamble, non-activity headings (e.g. `# Notes`), and still-unfilled
    `[time of day]` placeholders stay where they are. The sort is stable, so
    activities with the same start time keep their relative order.
    """
    slots = [
        i for i, (heading, _) in enumerate(blocks)
        if is_activity_heading(heading) and heading_time(heading)
    ]

    def start_time(block: Block) -> dt.time:
        t = heading_time(block[0]) or ""
        return dt.datetime.strptime(t, TIME_OF_DAY_FORMAT).time()

    ordered = sorted((blocks[i] for i in slots), key=start_time)
    result = list(blocks)
    for i, block in zip(slots, ordered):
        result[i] = block
    return result


def enrich_with_detail(
    activities: list[dict[str, Any]],
    blocks: list[Block],
    access_token: str,
) -> None:
    """Mutate `activities` in place, attaching Strava's free-form
    `description` and `private_note`.

    Both are only on the DetailedActivity schema (and `private_note` is only
    returned to the activity's owner), so each lookup costs one extra API
    call. Activities already logged in `blocks` are skipped, so idempotent
    re-runs cost nothing.
    """
    for act in activities:
        kind = next((k for k in KINDS if k.matches_activity(act)), None)
        if kind is None or kind.description_indent is None:
            continue
        if format_time_of_day(act["start_date_local"]) in existing_times(blocks, kind):
            continue
        detail = fetch_activity_detail(access_token, act["id"])
        act["description"] = detail.get("description")
        act["private_note"] = detail.get("private_note")
        act["workout_type"] = detail.get("workout_type", act.get("workout_type"))


def integrate_activities(
    blocks: list[Block], activities: list[dict[str, Any]]
) -> list[Block]:
    """Place each activity into the right kind's block(s), then order all
    activity blocks by start time."""
    for kind in KINDS:
        same_kind = sorted(
            [a for a in activities if kind.matches_activity(a)],
            key=lambda a: a.get("start_date_local", ""),
        )
        blocks = fill_or_insert(blocks, same_kind, kind)
    return sort_by_time_of_day(blocks)


# --- Entry point ------------------------------------------------------------

def write_day_log(
    target_date: dt.date,
    activities: list[dict[str, Any]],
    out_dir: Path,
    access_token: str,
) -> Path:
    """Fill or create one day's log file with that day's activities."""
    log_path = out_dir / f"log-{target_date.strftime('%Y-%m-%d-%a')}.md"

    if log_path.exists():
        with open(log_path, encoding="utf-8") as f:
            lines = f.readlines()
    else:
        lines = []

    blocks = parse_blocks(lines)
    # Fetch DetailedActivity (for description / private note) only for
    # activities we're actually going to write — keeps idempotent re-runs
    # free of extra calls.
    enrich_with_detail(activities, blocks, access_token)
    blocks = integrate_activities(blocks, activities)

    with open(log_path, "w", encoding="utf-8") as f:
        f.write(render_blocks(blocks))

    summary = ", ".join(
        f"{sum(1 for a in activities if k.matches_activity(a))} {k.name}"
        for k in KINDS
    )
    print(
        f"Wrote {len(activities)} activities ({summary}) "
        f"for {target_date} to {log_path}",
        flush=True,
    )
    return log_path


def iso_date(s: str) -> dt.date:
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid date {s!r}, expected YYYY-MM-DD"
        ) from None


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    when = parser.add_mutually_exclusive_group()
    when.add_argument(
        "--date", type=iso_date,
        help="date in YYYY-MM-DD format (default: today)",
    )
    when.add_argument(
        "--date_range", "--date-range", nargs=2, type=iso_date,
        metavar=("START", "END"),
        help="inclusive range of dates, each YYYY-MM-DD; one log file is "
             "written per day that has activities",
    )
    parser.add_argument(
        "--dir", default=".",
        help="directory for the log file (default: current directory)",
    )
    args = parser.parse_args()

    if args.date_range:
        first, last = args.date_range
        if first > last:
            parser.error(f"--date_range START ({first}) is after END ({last})")
    else:
        first = last = args.date or dt.date.today()

    script_dir = Path(__file__).resolve().parent
    load_dotenv(dotenv_path=script_dir / ".env")
    creds = {
        v: os.getenv(v) for v in
        ("STRAVA_CLIENT_ID", "STRAVA_CLIENT_SECRET", "STRAVA_REFRESH_TOKEN")
    }
    missing = [k for k, v in creds.items() if not v]
    if missing:
        print(f"ERROR: missing env vars: {', '.join(missing)}", file=sys.stderr)
        print("Run authorize.py to obtain a refresh token.", file=sys.stderr)
        return 1

    access_token = refresh_access_token(
        creds["STRAVA_CLIENT_ID"],
        creds["STRAVA_CLIENT_SECRET"],
        creds["STRAVA_REFRESH_TOKEN"],
    )
    out_dir = Path(args.dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)

    # One list call (paginated) covers the whole range; group by local date.
    by_date: dict[dt.date, list[dict[str, Any]]] = {}
    for a in fetch_activities_between(access_token, first, last):
        if any(k.matches_activity(a) for k in KINDS):
            by_date.setdefault(local_start_date(a), []).append(a)

    if not args.date_range:
        # Single day: always write the file, even if there are no activities.
        by_date.setdefault(first, [])

    total = 0
    for day in sorted(by_date):
        write_day_log(day, by_date[day], out_dir, access_token)
        total += len(by_date[day])

    if args.date_range:
        print(
            f"Done: {total} activities across {len(by_date)} days "
            f"from {first} to {last}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
