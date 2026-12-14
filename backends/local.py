#!/usr/bin/env python3
"""Calendar for Omarchy's local writable calendar helper (backends/Local.js runs it).

Keeps writable calendar groups in ~/.config/omacal/local.json and one .ics file
per group under ~/.config/omacal/local/ (mode 600, atomic writes).

  local.py probe                 {"ok": true, "groups": 3}
  local.py list                  [{id, name, color}]
  local.py calendars             [{id, name, color, kind, owned}]
  local.py weeks KEY...          one {"week", "events"} line per week
  local.py write < request       {"ok": true, "message": ...}
  local.py add-group < request   {"ok": true, "message": ...}
  local.py rename-group < req    {"ok": true, "message": ...}
  local.py remove-group ID       {"ok": true, "message": ...}
"""
import datetime as dt
import json
import os
import re
import secrets
import sys
import tempfile
import urllib.parse
import uuid
from zoneinfo import ZoneInfo

OUTPUT_LIMIT = 4 * 1024 * 1024
ICS_LIMIT = 20 * 1024 * 1024
INPUT_LIMIT = 256 * 1024
EVENT_LIMIT = 2000
MAX_GROUPS = 50
MAX_WEEKS = 8
PRODID = "-//Calendar for Omarchy//Local//EN"
COLORS = ["blue", "orange", "green", "purple", "pink", "gold", "red", "brown", "teal"]
SEED_GROUPS = [
    ("Universidad", "blue"),
    ("Trabajo", "orange"),
    ("Personal", "green"),
]
REMIND_LEADS = {"10m": 600, "30m": 1800, "1h": 3600, "1d": 86400}
GROUP_ID_RE = re.compile(r"^g[0-9a-f]{16}$")


class Failure(Exception):
    pass


def local_zone():
    name = os.environ.get("TZ", "").lstrip(":")
    if name:
        try:
            return ZoneInfo(name)
        except (ValueError, KeyError, OSError):
            pass
    try:
        with open("/etc/localtime", "rb") as handle:
            return ZoneInfo.from_file(handle)
    except (OSError, ValueError):
        return None


LOCAL = local_zone()


def local(naive):
    return naive.replace(tzinfo=LOCAL) if LOCAL is not None else naive.astimezone()


def midnight(day):
    return local(dt.datetime.combine(day, dt.time()))


# ---------------------------------------------------------------------------
# Paths and storage
# ---------------------------------------------------------------------------

def base_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "omacal")


def registry_path():
    return os.path.join(base_dir(), "local.json")


def calendars_dir():
    return os.path.join(base_dir(), "local")


def valid_group_id(group_id):
    return isinstance(group_id, str) and bool(GROUP_ID_RE.fullmatch(group_id))


def group_ics_path(group_or_id):
    if isinstance(group_or_id, dict):
        custom = str(group_or_id.get("path") or "").strip()
        if custom:
            return custom
        group_id = group_or_id.get("id")
    else:
        group_id = group_or_id
    if not valid_group_id(group_id):
        raise Failure("That local group is not valid.")
    return os.path.join(calendars_dir(), group_id + ".ics")


def display_path(path):
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~/" + path[len(home) + 1:]
    return path


def clean_custom_path(raw):
    text = str(raw if raw is not None else "").strip()
    if not text:
        return ""
    if len(text) > 512 or any(c in text for c in ("\r", "\n", "\x00")):
        raise Failure("That .ics path is not valid.")
    if text.lower().startswith("file://"):
        parts = urllib.parse.urlsplit(text)
        if parts.scheme.lower() != "file" or parts.netloc.lower() not in ("", "localhost") \
                or parts.username or parts.password or parts.query or parts.fragment:
            raise Failure("Use a local file:// address or a local .ics path.")
        text = urllib.parse.unquote(parts.path)
        if any(c in text for c in ("\r", "\n", "\x00")):
            raise Failure("That .ics path is not valid.")
    if not (text.startswith("/") or text.startswith("~/")):
        raise Failure("Use an absolute path or ~/ path ending in .ics.")
    path = os.path.abspath(os.path.expanduser(text))
    if len(path) > 512:
        raise Failure("That .ics path is too long.")
    base = os.path.basename(path)
    if not base.lower().endswith(".ics") or len(base) <= 4:
        raise Failure("Give a .ics file path (for example ~/calendars/work.ics).")
    if os.path.islink(path):
        raise Failure("Custom .ics path cannot be a symlink.")
    if os.path.isdir(path):
        raise Failure("That path is a folder, not a .ics file.")
    if os.path.exists(path) and not os.path.isfile(path):
        raise Failure("That path is not a regular .ics file.")
    return path


def new_group_id():
    return "g" + secrets.token_hex(8)


def atomic_write(path, content):
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=parent, prefix=".local.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise Failure("Calendar for Omarchy could not save local calendar data to %s." % path) from None


def empty_ics():
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:%s\r\nEND:VCALENDAR\r\n" % PRODID


def save_groups(groups):
    payload = json.dumps({"groups": groups}, indent=2, ensure_ascii=False) + "\n"
    atomic_write(registry_path(), payload)


def ensure_store():
    path = registry_path()
    try:
        with open(path, "rb") as handle:
            raw = json.loads(handle.read(1024 * 1024))
    except FileNotFoundError:
        groups = []
        for name, color in SEED_GROUPS:
            gid = new_group_id()
            groups.append({"id": gid, "name": name, "color": color})
            atomic_write(group_ics_path(gid), empty_ics())
        save_groups(groups)
        return groups
    except (OSError, ValueError):
        raise Failure("Calendar for Omarchy could not read its local group list, %s." % path) from None

    items = raw.get("groups") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise Failure("Calendar for Omarchy could not read its local group list, %s." % path)
    groups = []
    for item in items:
        if not isinstance(item, dict) or not valid_group_id(item.get("id")):
            continue
        name = clean_group_name(item.get("name"), raise_on_empty=False)
        if not name:
            continue
        color = str(item.get("color") or "")[:32] or COLORS[len(groups) % len(COLORS)]
        entry = {"id": item["id"], "name": name, "color": color}
        custom = str(item.get("path") or "").strip()[:512]
        if custom:
            entry["path"] = custom
        groups.append(entry)
    return groups[:MAX_GROUPS]


def next_color(groups):
    used = {g["color"] for g in groups}
    for color in COLORS:
        if color not in used:
            return color
    return COLORS[len(groups) % len(COLORS)]


def clean_group_name(raw, raise_on_empty=True):
    name = re.sub(r"[\r\n\t]+", " ", str(raw if raw is not None else "")).strip()
    if not name:
        if raise_on_empty:
            raise Failure("Give the group a name.")
        return ""
    if len(name) > 128:
        raise Failure("Group name is too long (maximum 128 characters).")
    return name


# ---------------------------------------------------------------------------
# Group CRUD
# ---------------------------------------------------------------------------

def add_group(request):
    if not isinstance(request, dict):
        raise Failure("Calendar for Omarchy could not read that group.")
    name = clean_group_name(request.get("name"))
    custom_path = clean_custom_path(request.get("path"))
    groups = ensure_store()
    if len(groups) >= MAX_GROUPS:
        raise Failure("Calendar for Omarchy supports up to %d local groups." % MAX_GROUPS)
    if any(g["name"].casefold() == name.casefold() for g in groups):
        raise Failure("A group named “%s” already exists." % name)
    gid = new_group_id()
    entry = {"id": gid, "name": name, "color": next_color(groups)}
    if custom_path:
        if any(os.path.abspath(group_ics_path(g)) == custom_path for g in groups):
            raise Failure("Another local group already uses that .ics file.")
        if os.path.exists(custom_path):
            try:
                with open(custom_path, "rb") as handle:
                    raw = handle.read(ICS_LIMIT + 1)
            except OSError:
                raise Failure("Could not read existing .ics file %s." % custom_path) from None
            if len(raw) > ICS_LIMIT:
                raise Failure("A local calendar is larger than Calendar for Omarchy will read.")
            text = raw.decode("utf-8", "replace")
            if not re.search(r"(?im)^BEGIN:VCALENDAR\s*$", text):
                raise Failure("That existing file is not a valid .ics calendar.")
        else:
            atomic_write(custom_path, empty_ics())
        entry["path"] = custom_path
    else:
        atomic_write(group_ics_path(gid), empty_ics())
    groups.append(entry)
    save_groups(groups)
    return "Added “%s”." % name


def rename_group(request):
    if not isinstance(request, dict):
        raise Failure("Calendar for Omarchy could not read that group.")
    gid = request.get("id")
    if not valid_group_id(gid):
        raise Failure("That local group is not valid.")
    name = clean_group_name(request.get("name"))
    groups = ensure_store()
    target = next((g for g in groups if g["id"] == gid), None)
    if target is None:
        raise Failure("That local group is not there any more.")
    if any(g["id"] != gid and g["name"].casefold() == name.casefold() for g in groups):
        raise Failure("A group named “%s” already exists." % name)
    target["name"] = name
    save_groups(groups)
    return "Renamed to “%s”." % name


def remove_group(group_id):
    if not valid_group_id(group_id):
        raise Failure("That local group is not valid.")
    groups = ensure_store()
    target = next((g for g in groups if g["id"] == group_id), None)
    if target is None:
        raise Failure("That local group is not there any more.")
    if len(groups) <= 1:
        raise Failure("Keep at least one local group.")
    kept = [g for g in groups if g["id"] != group_id]
    save_groups(kept)
    if not target.get("path"):
        try:
            os.unlink(group_ics_path(target))
        except FileNotFoundError:
            pass
        except OSError:
            pass
    return "Removed “%s”." % target["name"]


# ---------------------------------------------------------------------------
# iCalendar (RFC 5545) reading & writing
# ---------------------------------------------------------------------------

def unfold(text):
    return re.sub(r"\r?\n[ \t]", "", text).splitlines()


def parse_line(line):
    i, quoted, cut = 0, False, -1
    while i < len(line):
        c = line[i]
        if c == '"':
            quoted = not quoted
        elif c == ":" and not quoted:
            cut = i
            break
        i += 1
    if cut <= 0:
        return None
    head, value = line[:cut], line[cut + 1:]
    pieces = re.findall(r'(?:[^;"]|"[^"]*")+', head)
    if not pieces:
        return None
    params = {}
    for piece in pieces[1:]:
        if "=" in piece:
            key, val = piece.split("=", 1)
            params[key.upper()] = val.strip('"')
    return pieces[0].upper(), params, value


def escape_ics(value):
    text = str(value if value is not None else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    return text


def unescape_ics(value):
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def fold_line(line):
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    chunks = []
    limit = 75
    pos = 0
    while pos < len(raw):
        end = min(pos + limit, len(raw))
        while end > pos and end < len(raw) and (raw[end] & 0xC0) == 0x80:
            end -= 1
        chunk = raw[pos:end].decode("utf-8")
        chunks.append(chunk if pos == 0 else " " + chunk)
        pos = end
        limit = 74
    return "\r\n".join(chunks)


def components(text):
    events = []
    stack = []
    for raw in unfold(text):
        parsed = parse_line(raw)
        if parsed is None:
            continue
        name, params, value = parsed
        if name == "BEGIN":
            kind = value.strip().upper()
            stack.append(kind)
            if kind == "VEVENT":
                events.append({"props": [], "alarms": []})
            elif kind == "VALARM" and events and "VEVENT" in stack:
                events[-1]["alarms"].append([])
            if len(events) > EVENT_LIMIT * 2:
                raise Failure("A local calendar has more events than Calendar for Omarchy will read.")
            continue
        if name == "END":
            if stack:
                stack.pop()
            continue
        if not stack or not events:
            continue
        if stack[-1] == "VEVENT":
            events[-1]["props"].append((name, params, value))
        elif stack[-1] == "VALARM" and "VEVENT" in stack and events[-1]["alarms"]:
            events[-1]["alarms"][-1].append((name, params, value))
    return events


def first(props, name):
    for prop in props:
        if prop[0] == name:
            return prop
    return None


def zone(name):
    try:
        return ZoneInfo(str(name))
    except (ValueError, KeyError, OSError):
        raise Failure("“%s” is not a time zone I know." % name) from None


def zone_for(tzid):
    name = str(tzid or "").strip().strip('"')
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ValueError, KeyError, OSError):
        return None


def parse_when(value, params):
    text = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", text):
        return dt.date(int(text[:4]), int(text[4:6]), int(text[6:8])), ""
    match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", text)
    if not match:
        raise ValueError("not a date")
    naive = dt.datetime(*[int(g) for g in match.groups()[:6]])
    if match.group(7):
        return naive.replace(tzinfo=dt.timezone.utc), "UTC"
    tzid = str(params.get("TZID") or "").strip().strip('"')
    tz = zone_for(tzid)
    if tz is not None:
        return naive.replace(tzinfo=tz), tzid
    return local(naive), ""


def parse_duration(text):
    match = re.fullmatch(r"([+-]?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", text.strip())
    if not match:
        return None
    sign = -1 if match.group(1) == "-" else 1
    weeks, days, hours, minutes, seconds = [int(g or 0) for g in match.groups()[1:]]
    return sign * dt.timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def alarm_leads(alarms):
    leads = []
    for alarm in alarms:
        action = first(alarm, "ACTION")
        trigger = first(alarm, "TRIGGER")
        if not trigger or (action and action[2].strip().upper() not in ("DISPLAY", "AUDIO")):
            continue
        if trigger[1].get("RELATED", "START").upper() != "START" or trigger[1].get("VALUE", "").upper() == "DATE-TIME":
            continue
        lead = parse_duration(trigger[2])
        if lead is not None and lead <= dt.timedelta(0):
            leads.append(int(-lead.total_seconds()))
    return sorted(set(leads))[:8]


def format_trigger(seconds):
    if seconds <= 0:
        return "PT0S"
    if seconds % 86400 == 0:
        return "-P%dD" % (seconds // 86400)
    if seconds % 3600 == 0:
        return "-PT%dH" % (seconds // 3600)
    if seconds % 60 == 0:
        return "-PT%dM" % (seconds // 60)
    return "-PT%dS" % seconds


def parse_component(component):
    props = component["props"]
    start_prop = first(props, "DTSTART")
    if not start_prop:
        return None
    try:
        start, start_tz = parse_when(start_prop[2], start_prop[1])
    except ValueError:
        return None
    all_day = not isinstance(start, dt.datetime)
    end_prop = first(props, "DTEND")
    if end_prop:
        try:
            end, end_tz = parse_when(end_prop[2], end_prop[1])
        except ValueError:
            end, end_tz = start, start_tz
    else:
        end = start + (dt.timedelta(days=1) if all_day else dt.timedelta(0))
        end_tz = start_tz
    if type(end) is not type(start):
        end, end_tz = start, start_tz
    if end < start:
        end, end_tz = start, start_tz
    uid_prop = first(props, "UID")
    uid = unescape_ics(uid_prop[2]).strip()[:160] if uid_prop else ""
    if not uid:
        return None
    summary_prop = first(props, "SUMMARY")
    location_prop = first(props, "LOCATION")
    dtstamp_prop = first(props, "DTSTAMP")
    return {
        "uid": uid,
        "dtstamp": dtstamp_prop[2].strip() if dtstamp_prop else dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "all_day": all_day,
        "start": start,
        "end": end,
        "start_tz": start_tz,
        "end_tz": end_tz,
        "title": unescape_ics(summary_prop[2]).strip()[:256] if summary_prop else "(untitled)",
        "location": unescape_ics(location_prop[2]).strip()[:256] if location_prop else "",
        "leads": alarm_leads(component["alarms"]),
    }


def read_group_events(group_or_id):
    path = group_ics_path(group_or_id)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(ICS_LIMIT + 1)
    except FileNotFoundError:
        return []
    except OSError:
        raise Failure("Could not read local calendar %s." % path) from None
    if len(raw) > ICS_LIMIT:
        raise Failure("A local calendar is larger than Calendar for Omarchy will read.")
    text = raw.decode("utf-8", "replace")
    events = []
    for comp in components(text):
        parsed = parse_component(comp)
        if parsed is not None:
            events.append(parsed)
    return events


def format_dt_prop(prop_name, value, tz_name):
    if not isinstance(value, dt.datetime):
        return "%s;VALUE=DATE:%s" % (prop_name, value.strftime("%Y%m%d"))
    if tz_name == "UTC":
        return "%s:%s" % (prop_name, value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    if tz_name:
        return "%s;TZID=%s:%s" % (prop_name, tz_name, value.strftime("%Y%m%dT%H%M%S"))
    return "%s:%s" % (prop_name, value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))


def serialize_calendar(events):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:" + PRODID]
    for ev in events:
        lines.append("BEGIN:VEVENT")
        lines.append("UID:" + ev["uid"])
        lines.append("DTSTAMP:" + (ev.get("dtstamp") or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")))
        lines.append(format_dt_prop("DTSTART", ev["start"], ev.get("start_tz", "")))
        lines.append(format_dt_prop("DTEND", ev["end"], ev.get("end_tz", "")))
        lines.append("SUMMARY:" + escape_ics(ev["title"]))
        if ev.get("location"):
            lines.append("LOCATION:" + escape_ics(ev["location"]))
        for lead in ev.get("leads") or []:
            lines.append("BEGIN:VALARM")
            lines.append("ACTION:DISPLAY")
            lines.append("DESCRIPTION:Reminder")
            lines.append("TRIGGER:" + format_trigger(int(lead)))
            lines.append("END:VALARM")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_line(line) for line in lines) + "\r\n"


def save_group_events(group_or_id, events):
    atomic_write(group_ics_path(group_or_id), serialize_calendar(events))


# ---------------------------------------------------------------------------
# Reading weeks & calendars
# ---------------------------------------------------------------------------

def week_keys(values):
    keys = []
    for value in values:
        try:
            day = dt.date.fromisoformat(value)
        except ValueError:
            continue
        if day.isoformat() == value and day.weekday() == 0 and value not in keys:
            keys.append(value)
    return sorted(keys)[:MAX_WEEKS]


def event_bounds(ev):
    if ev["all_day"]:
        first = ev["start"]
        after = ev["end"] if ev["end"] > first else first + dt.timedelta(days=1)
        return midnight(first), midnight(after)
    return ev["start"], max(ev["end"], ev["start"])


def project_event(ev, group):
    all_day = ev["all_day"]
    if all_day:
        first = ev["start"]
        after = ev["end"] if ev["end"] > first else first + dt.timedelta(days=1)
        last = max(first, after - dt.timedelta(days=1))
        starts_at = first.isoformat() + "T00:00:00Z"
        ends_at = last.isoformat() + "T00:00:00Z"
        begins = midnight(first)
    else:
        begins = ev["start"]
        ends = max(ev["end"], begins)
        starts_at = begins.isoformat()
        ends_at = ends.isoformat()
    leads = list(ev.get("leads") or [])
    return {
        "id": ev["uid"],
        "occurrence_id": "",
        "parent_id": "",
        "recurring": False,
        "title": ev["title"] or "(untitled)",
        "all_day": all_day,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "calendar_id": group["id"],
        "calendar": group["name"],
        "color": group["color"],
        "location": ev.get("location", ""),
        "url": "",
        "join_url": "",
        "join_title": "",
        "status": "",
        "reminders": [(begins - dt.timedelta(seconds=s)).astimezone(dt.timezone.utc).isoformat() for s in leads],
        "reminder_leads": leads,
        "editable": True,
    }


def read_weeks(groups, keys):
    weeks = {key: [] for key in keys}
    count = 0
    for group in groups:
        for ev in read_group_events(group):
            begins, ends = event_bounds(ev)
            projected = project_event(ev, group)
            for key in keys:
                monday = dt.date.fromisoformat(key)
                lower = midnight(monday)
                upper = midnight(monday + dt.timedelta(days=7))
                if begins < upper and (ends > lower or (ends == begins and begins >= lower)):
                    weeks[key].append(projected)
                    count += 1
            if count > EVENT_LIMIT * 2:
                raise Failure("Local calendars have more events than Calendar for Omarchy will read.")
    return [{"week": key, "events": weeks[key][:EVENT_LIMIT]} for key in keys]


# ---------------------------------------------------------------------------
# Writing events
# ---------------------------------------------------------------------------

def wall(day, clock, tz):
    naive = dt.datetime.combine(dt.date.fromisoformat(day), dt.time.fromisoformat(clock))
    placed = naive.replace(tzinfo=tz)
    if placed.astimezone(dt.timezone.utc).astimezone(tz).replace(tzinfo=None) != naive:
        raise Failure("%s on %s does not exist there: the clocks change. Pick another time." % (clock, day))
    return placed


def checked_day(value):
    day = str(value or "")
    try:
        if dt.date.fromisoformat(day).isoformat() == day:
            return day
    except ValueError:
        pass
    raise Failure("Pick a day.")


def clean_text(value, limit):
    return str(value if value is not None else "").strip()[:limit]


def schedule_values(s, date, end_date):
    if s.get("allDay"):
        first = dt.date.fromisoformat(date)
        last = max(first, dt.date.fromisoformat(end_date))
        return True, first, last + dt.timedelta(days=1), "", ""
    tz_name = str(s.get("timeZone") or "")
    if not tz_name:
        raise Failure("Pick a time zone for the times.")
    tz = zone(tz_name)
    start = wall(date, s["startTime"], tz)
    if not s.get("endTime"):
        end = (start.astimezone(dt.timezone.utc) + dt.timedelta(hours=1)).astimezone(tz)
        return False, start, end, tz_name, tz_name
    end_name = str(s.get("endTimeZone") or tz_name)
    end_tz = zone(end_name)
    end = wall(end_date, s["endTime"], end_tz)
    if end_name != tz_name and end_date == date and end <= start:
        end = wall((dt.date.fromisoformat(date) + dt.timedelta(days=1)).isoformat(), s["endTime"], end_tz)
    if end < start or (end_name != tz_name and end == start):
        raise Failure("It has to end after it starts.")
    return False, start, end, tz_name, end_name


def leads_for(remind):
    lead = REMIND_LEADS.get(str(remind or ""))
    return [] if lead is None else [lead]


def find_group(groups, group_id):
    gid = clean_text(group_id, 64)
    target = next((g for g in groups if g["id"] == gid), None)
    if target is None:
        raise Failure("Pick a valid local group.")
    return target


def create(groups, r):
    title = clean_text(r.get("title"), 256)
    if not title:
        raise Failure("Give the event a title.")
    date = checked_day(r.get("date"))
    end_date = checked_day(r.get("endDate") or date)
    group = find_group(groups, r.get("calendarId"))
    all_day, start, end, start_tz, end_tz = schedule_values({
        "allDay": bool(r.get("allDay")) or not r.get("startTime"),
        "startTime": r.get("startTime"),
        "endTime": r.get("endTime"),
        "timeZone": r.get("timeZone"),
        "endTimeZone": r.get("endTimeZone"),
    }, date, end_date)
    events = read_group_events(group)
    if len(events) >= EVENT_LIMIT:
        raise Failure("That local group has too many events.")
    events.append({
        "uid": uuid.uuid4().hex + "@omacal.local",
        "dtstamp": dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "all_day": all_day,
        "start": start,
        "end": end,
        "start_tz": start_tz,
        "end_tz": end_tz,
        "title": title,
        "location": clean_text(r.get("location"), 256),
        "leads": leads_for(r.get("remind")),
    })
    save_group_events(group, events)
    return "Event created"


def edit(groups, r):
    event = r.get("event") or {}
    changes = r.get("changes") or {}
    group = find_group(groups, event.get("calendarId"))
    uid = clean_text(event.get("seriesId"), 160)
    if not uid:
        raise Failure("Calendar for Omarchy cannot name that local event.")
    source_events = read_group_events(group)
    idx = next((i for i, ev in enumerate(source_events) if ev["uid"] == uid), None)
    if idx is None:
        raise Failure("That local event is no longer there. Refresh and try again.")
    updated = dict(source_events[idx])
    if "title" in changes:
        title = clean_text(changes["title"], 256)
        if not title:
            raise Failure("Give the event a title.")
        updated["title"] = title
    if "location" in changes:
        updated["location"] = clean_text(changes["location"], 256)
    if "remind" in changes:
        updated["leads"] = leads_for(changes["remind"])
    s = changes.get("schedule")
    if s:
        date = checked_day(s.get("date"))
        end_date = checked_day(s.get("endDate") or date)
        all_day, start, end, start_tz, end_tz = schedule_values(s, date, end_date)
        updated["all_day"] = all_day
        updated["start"] = start
        updated["end"] = end
        updated["start_tz"] = start_tz
        updated["end_tz"] = end_tz
    updated["dtstamp"] = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    moving_to = clean_text(changes.get("calendarId"), 64)
    if moving_to and moving_to != group["id"]:
        dest = find_group(groups, moving_to)
        dest_events = read_group_events(dest)
        if len(dest_events) >= EVENT_LIMIT:
            raise Failure("That local group has too many events.")
        dest_events = [ev for ev in dest_events if ev["uid"] != uid]
        dest_events.append(updated)
        save_group_events(dest, dest_events)
        del source_events[idx]
        save_group_events(group, source_events)
    else:
        source_events[idx] = updated
        save_group_events(group, source_events)
    return "Event updated"


def delete(groups, r):
    event = r.get("event") or {}
    group = find_group(groups, event.get("calendarId"))
    uid = clean_text(event.get("seriesId"), 160)
    if not uid:
        raise Failure("Calendar for Omarchy cannot name that local event.")
    events = read_group_events(group)
    kept = [ev for ev in events if ev["uid"] != uid]
    if len(kept) == len(events):
        raise Failure("That local event is no longer there. Refresh and try again.")
    save_group_events(group, kept)
    return "Event deleted"


def write(groups, request):
    if not isinstance(request, dict):
        raise Failure("Calendar for Omarchy could not work out that change.")
    kind = request.get("kind")
    if kind == "create":
        return create(groups, request.get("request") or {})
    if kind == "edit":
        return edit(groups, request.get("request") or {})
    if kind == "delete":
        return delete(groups, request.get("request") or {})
    raise Failure("Calendar for Omarchy does not know that change.")


def read_request():
    raw = sys.stdin.buffer.read(INPUT_LIMIT + 1)
    if len(raw) > INPUT_LIMIT:
        raise Failure("That change is too large.")
    try:
        return json.loads(raw)
    except ValueError:
        raise Failure("Calendar for Omarchy could not work out that change.") from None


def emit(lines):
    output = "\n".join(json.dumps(line, separators=(",", ":"), ensure_ascii=False) for line in lines)
    if len(output.encode("utf-8")) > OUTPUT_LIMIT:
        raise Failure("Local calendars have more there than Calendar for Omarchy will read.")
    sys.stdout.write(output + "\n")


def main(argv):
    action = argv[1] if len(argv) > 1 else ""
    keys = week_keys(argv[2:]) if action == "weeks" else []
    try:
        if action == "add-group":
            emit([{"ok": True, "message": add_group(read_request())}])
            return 0
        if action == "rename-group":
            emit([{"ok": True, "message": rename_group(read_request())}])
            return 0
        if action == "remove-group":
            emit([{"ok": True, "message": remove_group(argv[2] if len(argv) > 2 else "")}])
            return 0
        groups = ensure_store()
        if action == "probe":
            emit([{"ok": True, "groups": len(groups)}])
        elif action == "list":
            emit([[{
                "id": g["id"],
                "name": g["name"],
                "color": g["color"],
                "path": display_path(group_ics_path(g)),
                "customPath": bool(g.get("path")),
            } for g in groups]])
        elif action == "calendars":
            emit([[{"id": g["id"], "name": g["name"], "color": g["color"], "kind": "normal", "owned": True} for g in groups]])
        elif action == "weeks":
            if not keys:
                raise Failure("No weeks to read.")
            emit(read_weeks(groups, keys))
        elif action == "write":
            emit([{"ok": True, "message": write(groups, read_request())}])
        else:
            raise Failure("Calendar for Omarchy does not know that local action.")
        return 0
    except Failure as error:
        if action == "weeks":
            emit([{"week": key, "error": True} for key in keys] + [{"ok": False, "error": str(error)}])
        else:
            emit([{"ok": False, "error": str(error)}])
        return 1
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        if action == "weeks":
            emit([{"week": key, "error": True} for key in keys])
        else:
            emit([{"ok": False, "error": "Local calendar data could not be read."}])
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
