#!/usr/bin/env python3
"""Calendar for Omarchy's local writable calendar helper (backends/Local.js runs it).

Keeps writable calendar groups in ~/.config/omacal/local.json and one private
.ics file per group under ~/.config/omacal/local/ (mode 600). Adding a group
can optionally import a copy from an existing .ics file without modifying the
original file. Any legacy external-path group in local.json is kept read-only.
Writes preserve unedited .ics components and fields, mark recurring events
(RRULE/RDATE/RECURRENCE-ID) read-only, serialize reads/writes via
~/.config/omacal/.local.lock (flock), and journal cross-calendar moves via
~/.config/omacal/.move-journal.json (+ .move-source.ics) with SHA-256 state
verification. External files outside ~/.config/omacal/ are never written.

  local.py probe                 {"ok": true, "groups": 3}
  local.py list                  [{id, name, color}]
  local.py calendars             [{id, name, color, kind, owned}]
  local.py weeks KEY...          one {"week", "events"} line per week
  local.py write < request       {"ok": true, "message": ...}
  local.py add-group < request   {"ok": true, "message": ...}
  local.py rename-group < req    {"ok": true, "message": ...}
  local.py remove-group ID       {"ok": true, "message": ...}
"""
import contextlib
import datetime as dt
import fcntl
import hashlib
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
        raise Failure("That .ics path cannot be a symlink.")
    if os.path.isdir(path):
        raise Failure("That path is a folder, not a .ics file.")
    if os.path.exists(path) and not os.path.isfile(path):
        raise Failure("That path is not a regular .ics file.")
    return path


def new_group_id():
    return "g" + secrets.token_hex(8)


def canonical_path(path):
    return os.path.realpath(path)


def is_valid_ics_path(path):
    if not isinstance(path, str) or not path or len(path) > 512:
        return False
    if any(c in path for c in ("\r", "\n", "\x00")) or not os.path.isabs(path):
        return False
    base = os.path.basename(path)
    if not base.lower().endswith(".ics") or len(base) <= 4:
        return False
    if os.path.islink(path) or os.path.isdir(path):
        return False
    if os.path.exists(path) and not os.path.isfile(path):
        return False
    return True


def is_managed_path(path):
    if not is_valid_ics_path(path):
        return False
    b_dir = base_dir()
    cal_dir = calendars_dir()
    if os.path.islink(b_dir) or os.path.islink(cal_dir):
        return False
    base_real = canonical_path(b_dir)
    c_dir = canonical_path(cal_dir)
    if c_dir != os.path.join(base_real, "local"):
        return False
    c_path = canonical_path(path)
    if os.path.dirname(c_path) != c_dir:
        return False
    base = os.path.basename(c_path)
    return base.endswith(".ics") and valid_group_id(base[:-4])


def is_writable_group(group):
    return (
        isinstance(group, dict)
        and not group.get("path")
        and valid_group_id(group.get("id"))
        and is_managed_path(group_ics_path(group))
    )


def lock_path():
    return os.path.join(base_dir(), ".local.lock")


_LOCK_STACK = []


@contextlib.contextmanager
def store_lock():
    lp = lock_path()
    if any(item is not None and item[0] == lp for item in _LOCK_STACK):
        _LOCK_STACK.append(None)
        try:
            yield
        finally:
            _LOCK_STACK.pop()
        return
    fd = None
    try:
        if os.path.islink(base_dir()):
            raise OSError("base_dir is a symlink")
        os.makedirs(base_dir(), mode=0o700, exist_ok=True)
        fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise Failure("Calendar for Omarchy could not lock local calendar storage at %s." % lp) from None
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    _LOCK_STACK.append((lp, fd))
    try:
        yield
    finally:
        _LOCK_STACK.pop()
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def fsync_dir(path):
    directory = path if os.path.isdir(path) else os.path.dirname(path)
    if not directory:
        return
    try:
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def bytes_sha256(data):
    return hashlib.sha256(data).hexdigest()


def text_sha256(text):
    return bytes_sha256(text.encode("utf-8"))


def file_sha256(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(ICS_LIMIT + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise Failure("Could not read local calendar %s." % path) from None
    if len(raw) > ICS_LIMIT:
        raise Failure("A local calendar is larger than Calendar for Omarchy will read.")
    return bytes_sha256(raw)


def valid_sha256(value):
    return isinstance(value, str) and bool(SHA256_RE.fullmatch(value))


def atomic_write(path, content):
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    b_dir = base_dir()
    if os.path.islink(b_dir) or os.path.islink(path):
        raise Failure("Calendar for Omarchy only writes inside its managed storage directory.")
    base_real = canonical_path(b_dir)
    target_real = canonical_path(path)
    if not target_real.startswith(base_real + os.sep):
        raise Failure("Calendar for Omarchy only writes inside its managed storage directory.")
    parent = os.path.dirname(target_real)
    mode = 0o600
    temporary = None
    fd = None
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=parent, prefix=".local.")
        os.fchmod(fd, mode)
        handle = os.fdopen(fd, "wb")
        fd = None
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target_real)
        temporary = None
        fsync_dir(parent)
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        raise Failure("Calendar for Omarchy could not save local calendar data to %s." % path) from None


def move_journal_path():
    return os.path.join(base_dir(), ".move-journal.json")


def move_payload_path(name):
    return os.path.join(base_dir(), ".move-%s.ics" % name)


def write_move_journal(source_path, dest_path, new_source, dest_existed,
                       source_before_hash, source_after_hash, dest_before_hash, dest_after_hash,
                       source_managed=None):
    if source_managed is None:
        source_managed = is_managed_path(source_path)
    else:
        source_managed = bool(source_managed) and is_managed_path(source_path)
    source_payload = move_payload_path("source")
    if source_managed:
        atomic_write(source_payload, new_source)
    else:
        try:
            os.unlink(source_payload)
        except (FileNotFoundError, OSError):
            pass
    meta = {
        "sourcePath": source_path,
        "destPath": dest_path,
        "destExisted": bool(dest_existed),
        "sourceManaged": source_managed,
        "sourceBeforeHash": source_before_hash,
        "sourceAfterHash": source_after_hash,
        "destBeforeHash": dest_before_hash if dest_existed else None,
        "destAfterHash": dest_after_hash,
    }
    atomic_write(move_journal_path(), json.dumps(meta, ensure_ascii=False))


def remove_move_journal():
    jp = move_journal_path()
    try:
        os.unlink(jp)
        fsync_dir(base_dir())
    except FileNotFoundError:
        pass
    except OSError:
        raise Failure("Calendar for Omarchy could not finalize the move journal at %s." % jp) from None
    for name in ("dest", "source", "backup"):
        try:
            os.unlink(move_payload_path(name))
        except (FileNotFoundError, OSError):
            pass


def _read_payload_bytes(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(ICS_LIMIT + 1)
    except OSError:
        return None
    if len(raw) > ICS_LIMIT:
        return None
    return raw


def recover_pending_move():
    jp = move_journal_path()
    if not os.path.exists(jp):
        return
    with store_lock():
        if not os.path.exists(jp):
            return
        try:
            with open(jp, "rb") as handle:
                raw = handle.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise ValueError("journal metadata too large")
            data = json.loads(raw)
        except (OSError, ValueError):
            raise Failure("A previous calendar move journal could not be read; check %s." % jp) from None
        if not isinstance(data, dict) or not isinstance(data.get("destExisted"), bool):
            raise Failure("A previous calendar move journal is invalid; check %s." % jp)
        if "sourceManaged" in data and not isinstance(data["sourceManaged"], bool):
            raise Failure("A previous calendar move journal is invalid; check %s." % jp)
        source_path = data.get("sourcePath")
        dest_path = data.get("destPath")
        dest_existed = data["destExisted"]
        source_before_hash = data.get("sourceBeforeHash")
        source_after_hash = data.get("sourceAfterHash")
        dest_before_hash = data.get("destBeforeHash")
        dest_after_hash = data.get("destAfterHash")
        hashes_ok = (
            valid_sha256(source_before_hash)
            and valid_sha256(source_after_hash)
            and source_before_hash != source_after_hash
            and valid_sha256(dest_after_hash)
            and (valid_sha256(dest_before_hash) and dest_before_hash != dest_after_hash if dest_existed else dest_before_hash is None)
        )
        if not hashes_ok or not is_valid_ics_path(source_path) or not is_valid_ics_path(dest_path) \
                or canonical_path(source_path) == canonical_path(dest_path):
            raise Failure("A previous calendar move journal is invalid; check %s." % jp)

        source_managed = (data.get("sourceManaged") is True) and is_managed_path(source_path)

        s_cur = file_sha256(source_path)
        d_cur = file_sha256(dest_path)

        s_state = "before" if s_cur == source_before_hash else ("after" if s_cur == source_after_hash else "other")
        d_before = (d_cur == dest_before_hash) if dest_existed else (d_cur is None)
        d_state = "before" if d_before else ("after" if d_cur == dest_after_hash else "other")

        # Never overwrite a file whose current bytes do not match the expected
        # pre-move state recorded when this transaction began, and never rewrite
        # a shared external .ics file during recovery.
        if d_state == "before" and s_state != "after":
            # Crash happened before destination was written; neither file needs changes.
            remove_move_journal()
            return
        if s_state == "after" and d_state != "before":
            # Both writes had already completed before crash (even if another app edited dest later).
            remove_move_journal()
            return
        if s_state == "before" and d_state == "after":
            if not source_managed:
                raise Failure(
                    "An interrupted calendar move involves a shared calendar file (%s); "
                    "automatic recovery was skipped to avoid overwriting external edits. "
                    "Check both calendars and remove %s once resolved." % (source_path, jp)
                )
            # Crash happened strictly between writing dest and updating a plugin-managed
            # source under store_lock(): complete only the source update.
            new_source_bytes = _read_payload_bytes(move_payload_path("source"))
            if new_source_bytes is None or bytes_sha256(new_source_bytes) != source_after_hash:
                raise Failure("A previous calendar move journal payload is incomplete or corrupted; check %s." % jp)
            try:
                atomic_write(source_path, new_source_bytes)
            except (Failure, OSError):
                raise Failure("A previous calendar move could not finish updating the source calendar; retry when writable.") from None
            remove_move_journal()
            return

        raise Failure(
            "An interrupted calendar move no longer matches the expected file states "
            "(external edits or missing file); refusing to overwrite. Check both calendars "
            "and remove %s once resolved." % jp
        )


def empty_ics():
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:%s\r\nEND:VCALENDAR\r\n" % PRODID


def save_groups(groups):
    payload = json.dumps({"groups": groups}, indent=2, ensure_ascii=False) + "\n"
    atomic_write(registry_path(), payload)


def _load_groups_json(path):
    with open(path, "rb") as handle:
        raw = json.loads(handle.read(1024 * 1024))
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
        raw_custom = item.get("path")
        if raw_custom is not None and str(raw_custom).strip():
            custom = str(raw_custom).strip()
            if not is_valid_ics_path(custom):
                continue
            entry["path"] = custom
        groups.append(entry)
    return groups[:MAX_GROUPS]


def ensure_store():
    recover_pending_move()
    path = registry_path()
    try:
        return _load_groups_json(path)
    except FileNotFoundError:
        with store_lock():
            try:
                return _load_groups_json(path)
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
    except (OSError, ValueError):
        raise Failure("Calendar for Omarchy could not read its local group list, %s." % path) from None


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
    import_path = clean_custom_path(request.get("path"))
    with store_lock():
        groups = ensure_store()
        if len(groups) >= MAX_GROUPS:
            raise Failure("Calendar for Omarchy supports up to %d local groups." % MAX_GROUPS)
        if any(g["name"].casefold() == name.casefold() for g in groups):
            raise Failure("A group named “%s” already exists." % name)
        gid = new_group_id()
        entry = {"id": gid, "name": name, "color": next_color(groups)}
        if import_path:
            if not os.path.exists(import_path):
                raise Failure("That .ics file does not exist. Leave the path blank to create a new local calendar.")
            try:
                with open(import_path, "rb") as handle:
                    raw = handle.read(ICS_LIMIT + 1)
            except OSError:
                raise Failure("Could not read existing .ics file %s." % import_path) from None
            if len(raw) > ICS_LIMIT:
                raise Failure("A local calendar is larger than Calendar for Omarchy will read.")
            text = raw.decode("utf-8", "replace").lstrip("\ufeff")
            if not re.search(r"(?im)^BEGIN:VCALENDAR\s*$", text):
                raise Failure("That existing file is not a valid .ics calendar.")
            atomic_write(group_ics_path(gid), raw)
            groups.append(entry)
            save_groups(groups)
            return "Imported “%s”." % name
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
    with store_lock():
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
    with store_lock():
        groups = ensure_store()
        target = next((g for g in groups if g["id"] == group_id), None)
        if target is None:
            raise Failure("That local group is not there any more.")
        if len(groups) <= 1:
            raise Failure("Keep at least one local group.")
        kept = [g for g in groups if g["id"] != group_id]
        save_groups(kept)
        if not target.get("path"):
            target_path = group_ics_path(target)
            if is_managed_path(target_path):
                try:
                    os.unlink(target_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        return "Removed “%s”." % target["name"]


# ---------------------------------------------------------------------------
# iCalendar (RFC 5545) reading & writing
# ---------------------------------------------------------------------------

def split_ics_lines(text):
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = re.split(r"\r\n|\n|\r", text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def unfold(text):
    return split_ics_lines(re.sub(r"\r?\n[ \t]", "", text.lstrip("\ufeff")))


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
    recurring = bool(first(props, "RRULE") or first(props, "RDATE") or first(props, "RECURRENCE-ID"))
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
        "recurring": recurring,
    }


def read_raw_ics_bytes(group_or_id):
    path = group_ics_path(group_or_id)
    try:
        with open(path, "rb") as handle:
            raw = handle.read(ICS_LIMIT + 1)
    except FileNotFoundError:
        return False, b""
    except OSError:
        raise Failure("Could not read local calendar %s." % path) from None
    if len(raw) > ICS_LIMIT:
        raise Failure("A local calendar is larger than Calendar for Omarchy will read.")
    return True, raw


def read_raw_ics(group_or_id):
    exists, raw = read_raw_ics_bytes(group_or_id)
    return exists, raw.decode("utf-8", "replace") if exists else ""


def read_group_events(group_or_id):
    exists, text = read_raw_ics(group_or_id)
    if not exists:
        return []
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


def folded_entry(line):
    return line, fold_line(line).split("\r\n")


def logical_lines(text):
    entries = []
    for raw_line in split_ics_lines(text):
        if raw_line.startswith((" ", "\t")) and entries:
            unfolded, raw_list = entries[-1]
            entries[-1] = (unfolded + raw_line[1:], raw_list + [raw_line])
        else:
            entries.append((raw_line, [raw_line]))
    return entries


def parse_calendar_doc(text):
    if not text.lstrip("\ufeff").strip():
        return {
            "blocks": [{"kind": "raw", "lines": ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:" + PRODID]}],
            "footer": ["END:VCALENDAR"],
        }
    blocks = []
    footer = []
    stack = []
    cur_raw = []
    cur_vevent = None
    for unfolded, raw_lines in logical_lines(text):
        parsed = parse_line(unfolded)
        if cur_vevent is not None:
            cur_vevent["entries"].append((unfolded, raw_lines))
            if parsed is not None:
                name, _, value = parsed
                if name == "BEGIN":
                    stack.append(value.strip().upper())
                elif name == "END":
                    kind = value.strip().upper()
                    if stack:
                        stack.pop()
                    if kind == "VEVENT" and stack == ["VCALENDAR"]:
                        blocks.append(cur_vevent)
                        cur_vevent = None
                elif stack == ["VCALENDAR", "VEVENT"]:
                    if name == "UID" and not cur_vevent["uid"]:
                        cur_vevent["uid"] = unescape_ics(value).strip()[:160]
                    elif name in ("RRULE", "RDATE", "RECURRENCE-ID"):
                        cur_vevent["recurring"] = True
            continue

        if footer:
            if parsed is not None and parsed[0] == "BEGIN" and parsed[2].strip().upper() == "VCALENDAR":
                blocks.append({"kind": "raw", "lines": footer})
                footer = []
            else:
                footer.extend(raw_lines)
                continue

        if parsed is not None:
            name, _, value = parsed
            if name == "BEGIN":
                kind = value.strip().upper()
                if kind == "VEVENT" and stack == ["VCALENDAR"]:
                    if cur_raw:
                        blocks.append({"kind": "raw", "lines": cur_raw})
                        cur_raw = []
                    stack.append("VEVENT")
                    cur_vevent = {"kind": "vevent", "uid": "", "recurring": False, "entries": [(unfolded, raw_lines)]}
                    continue
                stack.append(kind)
                cur_raw.extend(raw_lines)
                continue
            if name == "END":
                kind = value.strip().upper()
                if kind == "VCALENDAR" and stack == ["VCALENDAR"]:
                    if cur_raw:
                        blocks.append({"kind": "raw", "lines": cur_raw})
                        cur_raw = []
                    stack.pop()
                    footer.extend(raw_lines)
                    continue
                if stack:
                    stack.pop()
                cur_raw.extend(raw_lines)
                continue
        cur_raw.extend(raw_lines)

    if cur_vevent is not None:
        blocks.append(cur_vevent)
    if cur_raw:
        blocks.append({"kind": "raw", "lines": cur_raw})
    if not blocks:
        blocks.append({"kind": "raw", "lines": ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:" + PRODID]})
    if not footer:
        footer = ["END:VCALENDAR"]
    return {"blocks": blocks, "footer": footer}


def serialize_calendar_doc(doc):
    lines = []
    for block in doc["blocks"]:
        if block["kind"] == "raw":
            lines.extend(block["lines"])
        else:
            for _, raw_lines in block["entries"]:
                lines.extend(raw_lines)
    lines.extend(doc["footer"])
    return "\r\n".join(lines) + "\r\n"


def alarm_entries_for(leads):
    out = []
    for lead in leads or []:
        out.append(folded_entry("BEGIN:VALARM"))
        out.append(folded_entry("ACTION:DISPLAY"))
        out.append(folded_entry("DESCRIPTION:Reminder"))
        out.append(folded_entry("TRIGGER:" + format_trigger(int(lead))))
        out.append(folded_entry("END:VALARM"))
    return out


def vevent_entries_from_event(ev):
    entries = [
        folded_entry("BEGIN:VEVENT"),
        folded_entry("UID:" + ev["uid"]),
        folded_entry("DTSTAMP:" + (ev.get("dtstamp") or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))),
        folded_entry(format_dt_prop("DTSTART", ev["start"], ev.get("start_tz", ""))),
        folded_entry(format_dt_prop("DTEND", ev["end"], ev.get("end_tz", ""))),
        folded_entry("SUMMARY:" + escape_ics(ev["title"])),
    ]
    if ev.get("location"):
        entries.append(folded_entry("LOCATION:" + escape_ics(ev["location"])))
    entries.extend(alarm_entries_for(ev.get("leads")))
    entries.append(folded_entry("END:VEVENT"))
    return entries


def is_managed_alarm(alarm_entries):
    props = []
    for unfolded, _ in alarm_entries[1:-1]:
        parsed = parse_line(unfolded)
        if parsed is not None:
            props.append(parsed)
    action = first(props, "ACTION")
    trigger = first(props, "TRIGGER")
    if not trigger or (action and action[2].strip().upper() not in ("DISPLAY", "AUDIO")):
        return False
    if trigger[1].get("RELATED", "START").upper() != "START" or trigger[1].get("VALUE", "").upper() == "DATE-TIME":
        return False
    lead = parse_duration(trigger[2])
    return lead is not None and lead <= dt.timedelta(0)


def patch_vevent_entries(entries, updated_ev, changes):
    replace_alarms = "remind" in changes
    update_title = "title" in changes
    update_location = "location" in changes
    update_schedule = bool(changes.get("schedule"))
    dtstamp_line = "DTSTAMP:" + (updated_ev.get("dtstamp") or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    dtstart_line = format_dt_prop("DTSTART", updated_ev["start"], updated_ev.get("start_tz", ""))
    dtend_line = format_dt_prop("DTEND", updated_ev["end"], updated_ev.get("end_tz", ""))
    summary_line = "SUMMARY:" + escape_ics(updated_ev["title"])
    location_line = ("LOCATION:" + escape_ics(updated_ev["location"])) if updated_ev.get("location") else ""

    out = []
    seen = set()
    alarm_depth = 0
    alarm_buf = []
    end_entry = None

    for unfolded, raw_lines in entries:
        parsed = parse_line(unfolded)
        if alarm_depth > 0:
            alarm_buf.append((unfolded, raw_lines))
            if parsed is not None:
                name, _, _ = parsed
                if name == "BEGIN":
                    alarm_depth += 1
                elif name == "END":
                    alarm_depth -= 1
                    if alarm_depth == 0:
                        if not (replace_alarms and is_managed_alarm(alarm_buf)):
                            out.extend(alarm_buf)
                        alarm_buf = []
            continue

        if parsed is None:
            out.append((unfolded, raw_lines))
            continue
        name, _, value = parsed

        if name == "BEGIN" and value.strip().upper() == "VALARM":
            alarm_depth = 1
            alarm_buf = [(unfolded, raw_lines)]
            continue
        if name == "END" and value.strip().upper() == "VEVENT":
            end_entry = (unfolded, raw_lines)
            continue
        if name == "DTSTAMP":
            if "DTSTAMP" not in seen:
                out.append(folded_entry(dtstamp_line))
                seen.add("DTSTAMP")
            continue
        if name == "SUMMARY" and update_title:
            if "SUMMARY" not in seen:
                out.append(folded_entry(summary_line))
                seen.add("SUMMARY")
            continue
        if name == "LOCATION" and update_location:
            if "LOCATION" not in seen and location_line:
                out.append(folded_entry(location_line))
            seen.add("LOCATION")
            continue
        if name == "DTSTART" and update_schedule:
            if "DTSTART" not in seen:
                out.append(folded_entry(dtstart_line))
                seen.add("DTSTART")
            continue
        if name == "DTEND" and update_schedule:
            if "DTEND" not in seen:
                out.append(folded_entry(dtend_line))
                seen.add("DTEND")
            continue
        if name == "DURATION" and update_schedule:
            continue
        out.append((unfolded, raw_lines))

    if alarm_buf:
        out.extend(alarm_buf)
    if "DTSTAMP" not in seen:
        out.append(folded_entry(dtstamp_line))
    if update_schedule:
        if "DTSTART" not in seen:
            out.append(folded_entry(dtstart_line))
        if "DTEND" not in seen:
            out.append(folded_entry(dtend_line))
    if update_title and "SUMMARY" not in seen:
        out.append(folded_entry(summary_line))
    if update_location and "LOCATION" not in seen and location_line:
        out.append(folded_entry(location_line))
    if replace_alarms:
        out.extend(alarm_entries_for(updated_ev.get("leads")))
    out.append(end_entry if end_entry is not None else folded_entry("END:VEVENT"))
    return out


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
    recurring = bool(ev.get("recurring"))
    return {
        "id": ev["uid"],
        "occurrence_id": "",
        "parent_id": "",
        "recurring": recurring,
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
        "editable": not recurring and is_writable_group(group),
    }


def read_weeks(groups, keys):
    weeks = {key: [] for key in keys}
    count = 0
    with store_lock():
        current_groups = _locked_groups(groups)
        for group in current_groups:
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


def _locked_groups(fallback):
    if os.path.exists(registry_path()):
        return ensure_store()
    recover_pending_move()
    return fallback


def create(groups, r):
    title = clean_text(r.get("title"), 256)
    if not title:
        raise Failure("Give the event a title.")
    date = checked_day(r.get("date"))
    end_date = checked_day(r.get("endDate") or date)
    all_day, start, end, start_tz, end_tz = schedule_values({
        "allDay": bool(r.get("allDay")) or not r.get("startTime"),
        "startTime": r.get("startTime"),
        "endTime": r.get("endTime"),
        "timeZone": r.get("timeZone"),
        "endTimeZone": r.get("endTimeZone"),
    }, date, end_date)
    new_ev = {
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
    }
    with store_lock():
        current_groups = _locked_groups(groups)
        group = find_group(current_groups, r.get("calendarId"))
        if not is_writable_group(group):
            raise Failure("External .ics calendars are read-only. Import a local copy under Local groups to edit.")
        _, raw_text = read_raw_ics(group)
        doc = parse_calendar_doc(raw_text)
        if sum(1 for b in doc["blocks"] if b["kind"] == "vevent") >= EVENT_LIMIT:
            raise Failure("That local group has too many events.")
        doc["blocks"].append({
            "kind": "vevent",
            "uid": new_ev["uid"],
            "recurring": False,
            "entries": vevent_entries_from_event(new_ev),
        })
        serialized = serialize_calendar_doc(doc)
        if len(serialized.encode("utf-8")) > ICS_LIMIT:
            raise Failure("Local calendar would exceed the size limit.")
        atomic_write(group_ics_path(group), serialized)
    return "Event created"


def edit(groups, r):
    event = r.get("event") or {}
    changes = r.get("changes") or {}
    uid = clean_text(event.get("seriesId"), 160)
    if not uid:
        raise Failure("Calendar for Omarchy cannot name that local event.")
    with store_lock():
        current_groups = _locked_groups(groups)
        group = find_group(current_groups, event.get("calendarId"))
        if not is_writable_group(group):
            raise Failure("External .ics calendars are read-only. Import a local copy under Local groups to edit.")
        source_path = group_ics_path(group)
        _, source_raw_bytes = read_raw_ics_bytes(group)
        source_raw = source_raw_bytes.decode("utf-8", "replace")
        source_doc = parse_calendar_doc(source_raw)
        matches = [(i, b) for i, b in enumerate(source_doc["blocks"]) if b["kind"] == "vevent" and b["uid"] == uid]
        if not matches:
            raise Failure("That local event is no longer there. Refresh and try again.")
        if len(matches) > 1 or matches[0][1].get("recurring"):
            raise Failure("Recurring events in imported .ics calendars cannot be edited here.")
        block_idx, block = matches[0]

        parsed_events = [parse_component(c) for c in components("\r\n".join(line for _, lines in block["entries"] for line in lines))]
        parsed_ev = next((ev for ev in parsed_events if ev is not None and ev["uid"] == uid), None)
        if parsed_ev is None:
            raise Failure("That local event is no longer there. Refresh and try again.")
        if parsed_ev.get("recurring"):
            raise Failure("Recurring events in imported .ics calendars cannot be edited here.")

        updated = dict(parsed_ev)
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
        patched_entries = patch_vevent_entries(block["entries"], updated, changes)

        moving_to = clean_text(changes.get("calendarId"), 64)
        if moving_to and moving_to != group["id"]:
            dest = find_group(current_groups, moving_to)
            if not is_writable_group(dest):
                raise Failure("External .ics calendars are read-only. Import a local copy under Local groups to edit.")
            dest_path = group_ics_path(dest)
            if canonical_path(dest_path) == canonical_path(source_path):
                raise Failure("Source and destination calendars use the same .ics file.")
            dest_existed, dest_raw_bytes = read_raw_ics_bytes(dest)
            dest_raw = dest_raw_bytes.decode("utf-8", "replace") if dest_existed else ""
            dest_doc = parse_calendar_doc(dest_raw)
            if any(b["kind"] == "vevent" and b["uid"] == uid for b in dest_doc["blocks"]):
                raise Failure("The destination calendar already contains an event with that ID.")
            if sum(1 for b in dest_doc["blocks"] if b["kind"] == "vevent") >= EVENT_LIMIT:
                raise Failure("That local group has too many events.")
            dest_doc["blocks"].append({
                "kind": "vevent",
                "uid": uid,
                "recurring": False,
                "entries": patched_entries,
            })
            new_dest_text = serialize_calendar_doc(dest_doc)
            if len(new_dest_text.encode("utf-8")) > ICS_LIMIT:
                raise Failure("Destination calendar would exceed the size limit.")
            del source_doc["blocks"][block_idx]
            new_source_text = serialize_calendar_doc(source_doc)
            if len(new_source_text.encode("utf-8")) > ICS_LIMIT:
                raise Failure("Source calendar would exceed the size limit.")

            source_before_hash = bytes_sha256(source_raw_bytes)
            source_after_hash = text_sha256(new_source_text)
            dest_before_hash = bytes_sha256(dest_raw_bytes) if dest_existed else None
            dest_after_hash = text_sha256(new_dest_text)

            write_move_journal(
                source_path, dest_path, new_source_text, dest_existed,
                source_before_hash, source_after_hash, dest_before_hash, dest_after_hash,
                source_managed=True,
            )
            try:
                atomic_write(dest_path, new_dest_text)
            except (Failure, OSError):
                remove_move_journal()
                raise
            try:
                atomic_write(source_path, new_source_text)
            except (Failure, OSError):
                # Destination is plugin-managed under store_lock(); verify its hash before restoring.
                if file_sha256(dest_path) != dest_after_hash:
                    raise Failure("Could not move event: source failed and destination was modified externally; refusing to overwrite destination.") from None
                try:
                    if dest_existed:
                        atomic_write(dest_path, dest_raw_bytes)
                    else:
                        try:
                            os.unlink(dest_path)
                            fsync_dir(dest_path)
                        except FileNotFoundError:
                            pass
                except (Failure, OSError):
                    raise Failure("Could not move event and destination rollback also failed; check both local calendars.") from None
                remove_move_journal()
                raise Failure("Could not move event: source calendar could not be updated; destination was restored.") from None
            remove_move_journal()
        else:
            block["entries"] = patched_entries
            serialized = serialize_calendar_doc(source_doc)
            if len(serialized.encode("utf-8")) > ICS_LIMIT:
                raise Failure("Local calendar would exceed the size limit.")
            atomic_write(source_path, serialized)
    return "Event updated"


def delete(groups, r):
    event = r.get("event") or {}
    uid = clean_text(event.get("seriesId"), 160)
    if not uid:
        raise Failure("Calendar for Omarchy cannot name that local event.")
    with store_lock():
        current_groups = _locked_groups(groups)
        group = find_group(current_groups, event.get("calendarId"))
        if not is_writable_group(group):
            raise Failure("External .ics calendars are read-only. Import a local copy under Local groups to edit.")
        _, raw_text = read_raw_ics(group)
        doc = parse_calendar_doc(raw_text)
        matches = [(i, b) for i, b in enumerate(doc["blocks"]) if b["kind"] == "vevent" and b["uid"] == uid]
        if not matches:
            raise Failure("That local event is no longer there. Refresh and try again.")
        if len(matches) > 1 or matches[0][1].get("recurring"):
            raise Failure("Recurring events in imported .ics calendars cannot be deleted here.")
        del doc["blocks"][matches[0][0]]
        serialized = serialize_calendar_doc(doc)
        if len(serialized.encode("utf-8")) > ICS_LIMIT:
            raise Failure("Local calendar would exceed the size limit.")
        atomic_write(group_ics_path(group), serialized)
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
            emit([[{"id": g["id"], "name": g["name"], "color": g["color"], "kind": "normal", "owned": is_writable_group(g)} for g in groups]])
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
