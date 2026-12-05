"""Turn the group's public Google Calendar into data/events.json for Hugo.

Runs in GitHub Actions before every build. Reads the calendar's public iCal
address from data/site.yaml (calendar_ics), expands repeating events, and
writes upcoming events plus month grids. If the calendar can't be fetched,
the existing events.json is left alone so the site still builds.
"""

import base64
import calendar
import datetime as dt
import json
import pathlib
import re
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import icalendar
import nh3
import recurring_ical_events
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "events.json"
TZ = ZoneInfo("Europe/Dublin")
DAYS_AHEAD = 183
MAX_MONTHS = 6


def subscribe_links(ics_url):
    """Google 'add calendar' link and a webcal:// link for Apple/Outlook."""
    path = urllib.parse.urlparse(ics_url).path  # /calendar/ical/<id>/public/basic.ics
    parts = path.split("/")
    cal_id = urllib.parse.unquote(parts[3]) if len(parts) > 3 else ""
    google = ""
    if cal_id:
        cid = base64.b64encode(cal_id.encode()).decode().rstrip("=")
        google = "https://calendar.google.com/calendar/u/0?cid=" + cid
    webcal = "webcal://" + ics_url.split("://", 1)[-1]
    return google, webcal


def as_local(value, end=False):
    """Return (datetime in Dublin time, all_day) for a DTSTART/DTEND value."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=TZ)
        return value.astimezone(TZ), False
    # A plain date: an all-day event. DTEND is exclusive, so step back a day.
    day = value - dt.timedelta(days=1) if end else value
    return dt.datetime(day.year, day.month, day.day, tzinfo=TZ), True


# Google Calendar's "Description" box allows bold, italic, lists and links, and
# its iCal feed passes them on as HTML. Keep only those; drop everything else.
DESC_TAGS = {"a", "b", "strong", "i", "em", "u", "br", "p", "ul", "ol", "li"}


# Every event is a practice unless its Google Calendar description has the tag
# #performance in it (any case). The tag itself isn't shown on the site.
PERFORMANCE_TAG = re.compile(r"#performance\b", re.I)


def description_html(raw):
    """Safe HTML for an event description; plain-text line breaks become <br>."""
    raw = PERFORMANCE_TAG.sub("", raw).strip()
    if not raw:
        return ""
    if "<" not in raw:
        raw = raw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br>")
    html = nh3.clean(raw, tags=DESC_TAGS, attributes={"a": {"href"}},
                     link_rel="noopener", url_schemes={"http", "https", "mailto", "tel"})
    return re.sub(r"^(\s*<br>)+|(<br>\s*)+$", "", html.strip()).strip()


def text(component, key):
    value = component.get(key)
    return str(value).strip() if value else ""


def main():
    site = yaml.safe_load((ROOT / "data" / "site.yaml").read_text())
    ics_url = (site or {}).get("calendar_ics", "").strip()
    if not ics_url:
        print("No calendar_ics in data/site.yaml; leaving events.json as is.")
        return

    try:
        req = urllib.request.Request(ics_url, headers={"User-Agent": "bloco-ara-site"})
        raw = urllib.request.urlopen(req, timeout=30).read()
        cal = icalendar.Calendar.from_ical(raw)
    except Exception as exc:  # network trouble: keep the last good data
        print(f"::warning::Couldn't fetch the calendar ({exc}); keeping existing events.json")
        return

    now = dt.datetime.now(TZ)
    today = now.date()
    window_end = today + dt.timedelta(days=DAYS_AHEAD)

    events = []
    for ev in recurring_ical_events.of(cal).between(today, window_end):
        start, all_day = as_local(ev["DTSTART"].dt)
        end_raw = ev.get("DTEND")
        end = as_local(end_raw.dt, end=True)[0] if end_raw else start
        if (end if not all_day else end + dt.timedelta(days=1)) < now:
            continue  # already over
        title = text(ev, "SUMMARY") or "Event"
        events.append({
            "title": title,
            "kind": "performance" if PERFORMANCE_TAG.search(text(ev, "DESCRIPTION")) else "practice",
            "date": start.strftime("%Y-%m-%d"),
            "day": start.strftime("%a"),
            "daynum": start.day,
            "month_short": start.strftime("%b"),
            "time": "" if all_day else start.strftime("%H:%M"),
            "end_time": "" if all_day or end.date() != start.date() else end.strftime("%H:%M"),
            "location": text(ev, "LOCATION"),
            # Places picked in Google Calendar read "Name, street, town, ...":
            # the site shows only the name and links the full address to a map.
            "place": text(ev, "LOCATION").split(",")[0].strip(),
            "description": description_html(text(ev, "DESCRIPTION")),
            "sort": start.isoformat(),
        })
    events.sort(key=lambda e: (e["sort"], e["title"]))

    # Month grids: this month through the month of the last event (capped).
    by_date = {}
    for e in events:
        by_date.setdefault(e["date"], []).append({
            "title": e["title"], "kind": e["kind"],
            "id": "event-%s-%s" % (e["date"], e["time"].replace(":", "")),
        })
    last = dt.date.fromisoformat(events[-1]["date"]) if events else today
    months = []
    y, m = today.year, today.month
    while (y, m) <= (last.year, last.month) and len(months) < MAX_MONTHS:
        weeks = []
        for week in calendar.Calendar(firstweekday=0).monthdatescalendar(y, m):
            weeks.append([{
                "date": d.isoformat(),
                "num": d.day,
                "in_month": d.month == m,
                "events": by_date.get(d.isoformat(), []),
            } for d in week])
        months.append({"label": dt.date(y, m, 1).strftime("%B %Y"), "weeks": weeks})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    google, webcal = subscribe_links(ics_url)
    data = {
        "events": [{k: v for k, v in e.items() if k != "sort"} for e in events],
        "months": months,
        "subscribe_google": google,
        "subscribe_ics": webcal,
    }
    OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print(f"Wrote {len(events)} events across {len(months)} months to {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    sys.exit(main())
