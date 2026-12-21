"""The local writable calendar helper: run by tests/run in several zones.

/usr/bin/python3 -I tests/test_local.py
"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("local", os.path.join(here, "..", "backends", "local.py"))
local_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(local_mod)


class LocalTestBase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.prev_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self.home.name

    def tearDown(self):
        if self.prev_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.prev_xdg
        self.home.cleanup()


class SeedAndGroups(LocalTestBase):
    def test_seed_creates_three_private_groups_idempotently(self):
        groups = local_mod.ensure_store()
        self.assertEqual([g["name"] for g in groups], ["Universidad", "Trabajo", "Personal"])
        self.assertEqual(os.stat(local_mod.registry_path()).st_mode & 0o777, 0o600)
        ids = [g["id"] for g in groups]
        for g in groups:
            self.assertRegex(g["id"], r"^g[0-9a-f]{16}$")
            ics = local_mod.group_ics_path(g["id"])
            self.assertTrue(os.path.isfile(ics))
            self.assertEqual(os.stat(ics).st_mode & 0o777, 0o600)
        self.assertEqual(local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"], [])

        # Renaming or removing a group does not trigger re-seeding.
        local_mod.rename_group({"id": ids[0], "name": "Facultad"})
        local_mod.remove_group(ids[2])
        again = local_mod.ensure_store()
        self.assertEqual([(g["id"], g["name"]) for g in again], [(ids[0], "Facultad"), (ids[1], "Trabajo")])

    def test_group_crud_constraints_and_event_lifecycle(self):
        groups = local_mod.ensure_store()
        uni, trab, pers = groups
        local_mod.create(groups, {"title": "Clase", "date": "2026-10-19", "startTime": "09:00",
                                  "endTime": "10:00", "timeZone": "Europe/Berlin", "calendarId": uni["id"]})

        # Add group + duplicate/validation checks
        local_mod.add_group({"name": "  Deporte \t"})
        groups = local_mod.ensure_store()
        self.assertEqual(groups[-1]["name"], "Deporte")
        for bad in ("", "   ", "x" * 129, "deporte", "TRABAJO"):
            with self.assertRaises(local_mod.Failure):
                local_mod.add_group({"name": bad})

        # Rename keeps id and events intact
        local_mod.rename_group({"id": uni["id"], "name": "Uni Master"})
        groups = local_mod.ensure_store()
        self.assertEqual(groups[0]["id"], uni["id"])
        self.assertEqual(groups[0]["name"], "Uni Master")
        events = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["calendar"], "Uni Master")
        self.assertEqual(events[0]["calendar_id"], uni["id"])

        with self.assertRaises(local_mod.Failure):
            local_mod.rename_group({"id": uni["id"], "name": "trabajo"})

        # Removing a group removes its registry entry, .ics file and events
        uni_ics = local_mod.group_ics_path(uni["id"])
        local_mod.remove_group(uni["id"])
        self.assertFalse(os.path.exists(uni_ics))
        groups = local_mod.ensure_store()
        self.assertEqual(local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"], [])

        # Cannot delete the last remaining group
        local_mod.remove_group(trab["id"])
        local_mod.remove_group(pers["id"])
        groups = local_mod.ensure_store()
        self.assertEqual(len(groups), 1)
        with self.assertRaises(local_mod.Failure):
            local_mod.remove_group(groups[0]["id"])


class EventsAndIcs(LocalTestBase):
    def test_timed_event_and_all_day_projection_across_weeks(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups

        local_mod.create(groups, {
            "title": "Examen",
            "date": "2026-10-19",
            "startTime": "10:00",
            "endTime": "11:30",
            "endDate": "2026-10-19",
            "timeZone": "Europe/Berlin",
            "calendarId": uni["id"],
            "location": "Aula 4",
            "remind": "30m",
        })
        local_mod.create(groups, {
            "title": "Viaje",
            "date": "2026-10-24",
            "endDate": "2026-10-27",
            "allDay": True,
            "calendarId": trab["id"],
        })

        weeks = local_mod.read_weeks(groups, ["2026-10-19", "2026-10-26", "2026-11-02"])
        self.assertEqual(len(weeks[0]["events"]), 2)
        self.assertEqual(len(weeks[1]["events"]), 1)
        self.assertEqual(len(weeks[2]["events"]), 0)

        timed = next(e for e in weeks[0]["events"] if e["title"] == "Examen")
        self.assertTrue(timed["editable"])
        self.assertFalse(timed["recurring"])
        self.assertEqual(timed["calendar"], "Universidad")
        self.assertEqual(timed["color"], uni["color"])
        self.assertEqual(timed["location"], "Aula 4")
        self.assertEqual(timed["reminder_leads"], [1800])
        self.assertEqual(timed["reminders"], ["2026-10-19T07:30:00+00:00"])
        self.assertTrue(timed["id"].endswith("@omacal.local"))

        trip = weeks[1]["events"][0]
        self.assertTrue(trip["all_day"])
        self.assertEqual(trip["starts_at"], "2026-10-24T00:00:00Z")
        self.assertEqual(trip["ends_at"], "2026-10-27T00:00:00Z")
        self.assertEqual(trip["color"], trab["color"])

        # Verify DTEND exclusive VALUE=DATE stored in the .ics file
        with open(local_mod.group_ics_path(trab["id"]), "r", encoding="utf-8") as handle:
            ics = handle.read()
        self.assertIn("DTSTART;VALUE=DATE:20261024", ics)
        self.assertIn("DTEND;VALUE=DATE:20261028", ics)

    def test_escape_and_folding_roundtrip_with_unicode_and_commas(self):
        groups = local_mod.ensure_store()
        uni = groups[0]
        title = "Reunión, café; repaso \\ final " + ("áéíóúñ" * 15)
        location = "Sala 2, Edificio A; Planta 3 \\ Norte"
        local_mod.create(groups, {
            "title": title,
            "date": "2026-10-19",
            "startTime": "09:00",
            "timeZone": "Europe/Berlin",
            "calendarId": uni["id"],
            "location": location,
        })
        events = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"]
        self.assertEqual(events[0]["title"], title)
        self.assertEqual(events[0]["location"], location)

    def test_multi_day_timed_cross_timezone_and_dst_validation(self):
        groups = local_mod.ensure_store()
        uni = groups[0]
        local_mod.create(groups, {
            "title": "Vuelo nocturno",
            "date": "2026-10-19",
            "startTime": "22:00",
            "endTime": "07:00",
            "endDate": "2026-10-19",
            "timeZone": "America/New_York",
            "endTimeZone": "Europe/Berlin",
            "calendarId": uni["id"],
        })
        ev = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"][0]
        self.assertEqual(ev["starts_at"], "2026-10-19T22:00:00-04:00")
        self.assertEqual(ev["ends_at"], "2026-10-20T07:00:00+02:00")

        with self.assertRaises(local_mod.Failure):
            local_mod.create(groups, {
                "title": "DST gap",
                "date": "2026-03-29",
                "startTime": "02:30",
                "timeZone": "Europe/Berlin",
                "calendarId": uni["id"],
            })

    def test_edit_move_and_delete_event(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups
        local_mod.create(groups, {
            "title": "Borrador",
            "date": "2026-10-19",
            "startTime": "09:00",
            "endTime": "10:00",
            "timeZone": "Europe/Berlin",
            "calendarId": uni["id"],
            "remind": "1h",
        })
        ev = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"][0]
        uid = ev["id"]

        # Edit title, time, reminder and move to Trabajo
        local_mod.edit(groups, {
            "event": {"seriesId": uid, "calendarId": uni["id"]},
            "scope": "all",
            "changes": {
                "title": "Publicado",
                "location": "Oficina",
                "remind": "10m",
                "calendarId": trab["id"],
                "schedule": {
                    "allDay": False,
                    "date": "2026-10-20",
                    "endDate": "2026-10-20",
                    "startTime": "11:00",
                    "endTime": "12:30",
                    "timeZone": "Europe/Berlin",
                    "endTimeZone": "",
                },
            },
        })
        self.assertEqual(local_mod.read_group_events(uni["id"]), [])
        moved = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"]
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["id"], uid)
        self.assertEqual(moved[0]["title"], "Publicado")
        self.assertEqual(moved[0]["location"], "Oficina")
        self.assertEqual(moved[0]["calendar_id"], trab["id"])
        self.assertEqual(moved[0]["reminder_leads"], [600])

        # Clear reminder
        local_mod.edit(groups, {
            "event": {"seriesId": uid, "calendarId": trab["id"]},
            "scope": "all",
            "changes": {"remind": ""},
        })
        cleared = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"][0]
        self.assertEqual(cleared["reminder_leads"], [])
        self.assertEqual(cleared["reminders"], [])

        # Delete
        local_mod.delete(groups, {"event": {"seriesId": uid, "calendarId": trab["id"]}})
        self.assertEqual(local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"], [])
        with self.assertRaises(local_mod.Failure):
            local_mod.delete(groups, {"event": {"seriesId": uid, "calendarId": trab["id"]}})


class CliMain(LocalTestBase):
    def run_cli(self, argv, stdin_text=""):
        out = io.StringIO()
        old_stdout, old_stdin = sys.stdout, sys.stdin
        sys.stdout = out
        sys.stdin = io.TextIOWrapper(io.BytesIO(stdin_text.encode("utf-8")), encoding="utf-8")
        try:
            code = local_mod.main(["local.py"] + argv)
        finally:
            sys.stdout = old_stdout
            sys.stdin = old_stdin
        return code, out.getvalue().strip().splitlines()

    def test_cli_probe_calendars_and_errors(self):
        code, lines = self.run_cli(["probe"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(lines[0]), {"ok": True, "groups": 3})

        code, lines = self.run_cli(["calendars"])
        self.assertEqual(code, 0)
        cals = json.loads(lines[0])
        self.assertEqual(len(cals), 3)
        self.assertTrue(all(c["owned"] is True and c["kind"] == "normal" for c in cals))

        code, lines = self.run_cli(["weeks", "2026-10-19"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(lines[0]), {"week": "2026-10-19", "events": []})

        code, lines = self.run_cli(["add-group"], json.dumps({"name": "Universidad"}))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(lines[0])["ok"])

    def test_custom_ics_path_autocreate_existing_validation_and_safe_remove(self):
        groups = local_mod.ensure_store()

        # 1. Auto-create missing custom .ics in a new subdirectory + CRUD events
        auto_path = os.path.join(self.home.name, "my-cals", "proyectos.ics")
        code, lines = self.run_cli(["add-group"], json.dumps({"name": "Proyectos", "path": auto_path}))
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(auto_path))
        self.assertEqual(os.stat(auto_path).st_mode & 0o777, 0o600)

        code, lines = self.run_cli(["list"])
        self.assertEqual(code, 0)
        listed = json.loads(lines[0])
        proj = next(g for g in listed if g["name"] == "Proyectos")
        self.assertTrue(proj["customPath"])
        self.assertEqual(proj["path"], local_mod.display_path(auto_path))

        groups = local_mod.ensure_store()
        local_mod.create(groups, {
            "title": "Entrega",
            "date": "2026-10-19",
            "startTime": "10:00",
            "endTime": "11:00",
            "timeZone": "Europe/Berlin",
            "calendarId": proj["id"],
        })
        evs = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"]
        self.assertEqual([e["title"] for e in evs], ["Entrega"])
        local_mod.edit(groups, {
            "event": {"seriesId": evs[0]["id"], "calendarId": proj["id"]},
            "scope": "all",
            "changes": {"title": "Entrega final"},
        })
        evs = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"]
        self.assertEqual([e["title"] for e in evs], ["Entrega final"])
        local_mod.delete(groups, {"event": {"seriesId": evs[0]["id"], "calendarId": proj["id"]}})
        self.assertEqual(local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"], [])

        # 2. Existing valid .ics is preserved and new events are added alongside
        existing_path = os.path.join(self.home.name, "existing.ics")
        with open(existing_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(
                "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
                "BEGIN:VEVENT\r\nUID:keep-me@example\r\nDTSTAMP:20261001T000000Z\r\n"
                "DTSTART;VALUE=DATE:20261020\r\nDTEND;VALUE=DATE:20261021\r\nSUMMARY:Previo\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n"
            )
        local_mod.add_group({"name": "Existente", "path": "file://" + existing_path})
        groups = local_mod.ensure_store()
        ex_group = next(g for g in groups if g["name"] == "Existente")
        local_mod.create(groups, {
            "title": "Nuevo",
            "date": "2026-10-21",
            "allDay": True,
            "calendarId": ex_group["id"],
        })
        titles = sorted(e["title"] for e in local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"])
        self.assertEqual(titles, ["Nuevo", "Previo"])

        # 3. Removing a custom-path group keeps the external .ics file intact
        local_mod.remove_group(ex_group["id"])
        self.assertTrue(os.path.isfile(existing_path))
        self.assertFalse(any(g["id"] == ex_group["id"] for g in local_mod.ensure_store()))

        # 4. Reject invalid, relative, non-.ics, symlink, non-VCALENDAR, remote file://, duplicate paths
        bad_text = os.path.join(self.home.name, "notcal.ics")
        with open(bad_text, "w", encoding="utf-8") as handle:
            handle.write("hello world\n")
        sym_path = os.path.join(self.home.name, "link.ics")
        os.symlink(existing_path, sym_path)
        for bad in (
            "relative/cal.ics",
            os.path.join(self.home.name, "cal.txt"),
            os.path.join(self.home.name, ".ics"),
            "file://evil.example/a.ics",
            sym_path,
            bad_text,
            auto_path,
        ):
            with self.assertRaises(local_mod.Failure):
                local_mod.add_group({"name": "Bad-" + str(abs(hash(bad))), "path": bad})

    def test_custom_ics_preserves_unrelated_components_and_event_fields(self):
        groups = local_mod.ensure_store()
        uni = groups[0]
        rich_path = os.path.join(self.home.name, "rich.ics")
        rich_ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//External//Cal//EN\r\n"
            "X-WR-CALNAME:Rich External\r\n"
            "BEGIN:VTIMEZONE\r\n"
            "TZID:Europe/Berlin\r\n"
            "BEGIN:STANDARD\r\n"
            "DTSTART:19701025T030000\r\n"
            "TZOFFSETFROM:+0200\r\n"
            "TZOFFSETTO:+0100\r\n"
            "END:STANDARD\r\n"
            "END:VTIMEZONE\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:rec-1@example.com\r\n"
            "DTSTAMP:20261001T000000Z\r\n"
            "DTSTART;TZID=Europe/Berlin:20261019T180000\r\n"
            "DTEND;TZID=Europe/Berlin:20261019T190000\r\n"
            "RRULE:FREQ=WEEKLY;COUNT=3\r\n"
            "SUMMARY:Standup\r\n"
            "DESCRIPTION:Weekly sync notes\r\n"
            "ATTENDEE;CN=Alex:mailto:alex@example.com\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:plain-1@example.com\r\n"
            "DTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261020\r\n"
            "DTEND;VALUE=DATE:20261021\r\n"
            "SUMMARY:Workshop\r\n"
            "DESCRIPTION:Bring laptop\\, power brick\r\n"
            "ATTENDEE;CN=Sam:mailto:sam@example.com\r\n"
            "URL:https://example.com/workshop\r\n"
            "X-CUSTOM-PROP:keep-me\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VTODO\r\n"
            "UID:todo-1@example.com\r\n"
            "SUMMARY:Prepare slides\r\n"
            "END:VTODO\r\n"
            "END:VCALENDAR\r\n"
        )
        with open(rich_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(rich_ics)

        local_mod.add_group({"name": "External", "path": rich_path})
        groups = local_mod.ensure_store()
        ext = next(g for g in groups if g["name"] == "External")

        weeks = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"]
        rec = next(e for e in weeks if e["id"] == "rec-1@example.com")
        self.assertTrue(rec["recurring"])
        self.assertFalse(rec["editable"])
        plain = next(e for e in weeks if e["id"] == "plain-1@example.com")
        self.assertFalse(plain["recurring"])
        self.assertTrue(plain["editable"])

        # Recurring events cannot be edited or deleted locally
        with self.assertRaises(local_mod.Failure):
            local_mod.edit(groups, {"event": {"seriesId": "rec-1@example.com", "calendarId": ext["id"]}, "changes": {"title": "Changed"}})
        with self.assertRaises(local_mod.Failure):
            local_mod.delete(groups, {"event": {"seriesId": "rec-1@example.com", "calendarId": ext["id"]}})

        # Creating a new event preserves headers, VTIMEZONE, VTODO, RRULE, and extra VEVENT fields
        local_mod.create(groups, {
            "title": "Added",
            "date": "2026-10-22",
            "allDay": True,
            "calendarId": ext["id"],
        })
        with open(rich_path, "r", encoding="utf-8") as handle:
            after_create = handle.read()
        for expected in (
            "X-WR-CALNAME:Rich External",
            "BEGIN:VTIMEZONE",
            "TZID:Europe/Berlin",
            "RRULE:FREQ=WEEKLY;COUNT=3",
            "DESCRIPTION:Weekly sync notes",
            "ATTENDEE;CN=Alex:mailto:alex@example.com",
            "DESCRIPTION:Bring laptop\\, power brick",
            "ATTENDEE;CN=Sam:mailto:sam@example.com",
            "URL:https://example.com/workshop",
            "X-CUSTOM-PROP:keep-me",
            "BEGIN:VTODO",
            "SUMMARY:Prepare slides",
            "SUMMARY:Added",
        ):
            self.assertIn(expected, after_create)

        # Editing and moving plain-1 preserves all unmanaged properties on plain-1
        local_mod.edit(groups, {
            "event": {"seriesId": "plain-1@example.com", "calendarId": ext["id"]},
            "scope": "all",
            "changes": {"title": "Workshop Updated", "calendarId": uni["id"]},
        })
        with open(rich_path, "r", encoding="utf-8") as handle:
            after_move_src = handle.read()
        self.assertNotIn("plain-1@example.com", after_move_src)
        self.assertIn("rec-1@example.com", after_move_src)
        self.assertIn("BEGIN:VTODO", after_move_src)

        with open(local_mod.group_ics_path(uni), "r", encoding="utf-8") as handle:
            after_move_dest = handle.read()
        for expected in (
            "UID:plain-1@example.com",
            "SUMMARY:Workshop Updated",
            "DESCRIPTION:Bring laptop\\, power brick",
            "ATTENDEE;CN=Sam:mailto:sam@example.com",
            "URL:https://example.com/workshop",
            "X-CUSTOM-PROP:keep-me",
        ):
            self.assertIn(expected, after_move_dest)

        # Deleting the created event leaves remaining data untouched
        added = next(e for e in local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"] if e["title"] == "Added")
        local_mod.delete(groups, {"event": {"seriesId": added["id"], "calendarId": ext["id"]}})
        with open(rich_path, "r", encoding="utf-8") as handle:
            after_delete = handle.read()
        self.assertNotIn("SUMMARY:Added", after_delete)
        self.assertIn("RRULE:FREQ=WEEKLY;COUNT=3", after_delete)
        self.assertIn("BEGIN:VTODO", after_delete)

    def test_concurrent_writes_serialized_and_cross_calendar_move_rollback(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups
        script = os.path.join(here, "..", "backends", "local.py")

        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = self.home.name
        procs = []
        for i in range(6):
            payload = json.dumps({
                "kind": "create",
                "request": {
                    "title": "Concurrent %d" % i,
                    "date": "2026-10-19",
                    "allDay": True,
                    "calendarId": uni["id"],
                },
            }).encode("utf-8")
            proc = subprocess.Popen(
                ["/usr/bin/python3", "-I", script, "write"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            procs.append((proc, payload))

        for proc, payload in procs:
            out, err = proc.communicate(payload, timeout=15)
            self.assertEqual(proc.returncode, 0, msg=err.decode("utf-8", "replace"))
            self.assertTrue(json.loads(out.decode("utf-8").splitlines()[0])["ok"])

        titles = sorted(e["title"] for e in local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"])
        self.assertEqual(titles, ["Concurrent %d" % i for i in range(6)])

        # Simulate failure on source write during cross-calendar move
        ev = local_mod.read_weeks(groups, ["2026-10-19"])[0]["events"][0]
        real_atomic_write = local_mod.atomic_write
        uni_path = local_mod.group_ics_path(uni)

        def fail_source_write(path, content):
            if path == uni_path:
                raise local_mod.Failure("simulated source failure")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_source_write
        try:
            with self.assertRaises(local_mod.Failure):
                local_mod.edit(groups, {
                    "event": {"seriesId": ev["id"], "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": trab["id"]},
                })
        finally:
            local_mod.atomic_write = real_atomic_write

        # Destination must be rolled back (empty), source must retain all 6 events, journal removed
        self.assertEqual(local_mod.read_group_events(trab), [])
        self.assertEqual(len(local_mod.read_group_events(uni)), 6)
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))

    def test_move_rejects_uid_collision_and_recovers_from_interrupted_move(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups
        uni_path = local_mod.group_ics_path(uni)
        trab_path = local_mod.group_ics_path(trab)

        src_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:collide-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261019\r\nDTEND;VALUE=DATE:20261020\r\nSUMMARY:Source title\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        dst_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:collide-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261021\r\nDTEND;VALUE=DATE:20261022\r\nSUMMARY:Dest title\r\n"
            "DESCRIPTION:Keep destination\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        local_mod.atomic_write(uni_path, src_ics)
        local_mod.atomic_write(trab_path, dst_ics)

        # 1. Moving into a calendar that already has the same UID must be rejected
        with self.assertRaises(local_mod.Failure):
            local_mod.edit(groups, {
                "event": {"seriesId": "collide-1@example.com", "calendarId": uni["id"]},
                "scope": "all",
                "changes": {"calendarId": trab["id"]},
            })
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Source title"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["Dest title"])
        with open(trab_path, "r", encoding="utf-8") as handle:
            self.assertIn("DESCRIPTION:Keep destination", handle.read())
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))

        # 2. Simulate hard crash between writing destination and updating source
        moved_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:move-crash@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261020\r\nDTEND;VALUE=DATE:20261021\r\nSUMMARY:Crash safe\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        empty = local_mod.empty_ics()
        local_mod.atomic_write(uni_path, moved_ics)
        local_mod.atomic_write(trab_path, moved_ics)
        local_mod.write_move_journal(
            uni_path, trab_path, empty, True,
            local_mod.text_sha256(moved_ics),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(dst_ics),
            local_mod.text_sha256(moved_ics),
        )

        # A fresh process starting up must complete the interrupted move before reading
        script = os.path.join(here, "..", "backends", "local.py")
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = self.home.name
        proc = subprocess.run(
            ["/usr/bin/python3", "-I", script, "weeks", "2026-10-19"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        week = json.loads(proc.stdout.splitlines()[0])
        self.assertEqual(len(week["events"]), 1)
        self.assertEqual(week["events"][0]["title"], "Crash safe")
        self.assertEqual(week["events"][0]["calendar_id"], trab["id"])
        self.assertEqual(local_mod.read_group_events(uni), [])
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertFalse(os.path.exists(local_mod.move_payload_path("source")))

    def test_bom_alarms_schedule_none_symlinks_and_dest_missing_rollback(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups

        # 1. UTF-8 BOM on external .ics must not bypass UID collision or lose unmanaged VALARMs/DURATION
        ext_dir = os.path.join(self.home.name, "ext")
        os.makedirs(ext_dir, exist_ok=True)
        bom_path = os.path.join(ext_dir, "bom.ics")
        bom_ics = (
            "\ufeffBEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:bom-uid@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261020\r\nDURATION:P1D\r\nSUMMARY:BOM Event\r\n"
            "LOCATION:Old Room\r\n"
            "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Rem\r\nTRIGGER:-PT10M\r\nEND:VALARM\r\n"
            "BEGIN:VALARM\r\nACTION:EMAIL\r\nSUMMARY:Mail\r\nDESCRIPTION:Body\r\n"
            "ATTENDEE:mailto:user@example.com\r\nTRIGGER;RELATED=END:-PT5M\r\nEND:VALARM\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\nUID:rdate-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261022\r\nDTEND;VALUE=DATE:20261023\r\n"
            "RDATE;VALUE=DATE:20261024\r\nSUMMARY:RDATE Event\r\nEND:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        with open(bom_path, "w", encoding="utf-8", newline="") as handle:
            handle.write(bom_ics)
        os.chmod(bom_path, 0o640)

        local_mod.add_group({"name": "BOMGroup", "path": bom_path})
        groups = local_mod.ensure_store()
        bom_group = next(g for g in groups if g["name"] == "BOMGroup")

        # Duplicate via symlinked parent directory must be rejected
        sym_dir = os.path.join(self.home.name, "ext-link")
        os.symlink(ext_dir, sym_dir)
        with self.assertRaises(local_mod.Failure):
            local_mod.add_group({"name": "Alias", "path": os.path.join(sym_dir, "bom.ics")})

        # RDATE event must be read-only
        with self.assertRaises(local_mod.Failure):
            local_mod.edit(groups, {"event": {"seriesId": "rdate-1@example.com", "calendarId": bom_group["id"]}, "changes": {"title": "No"}})

        # Edit with schedule=None, clear location, clear managed reminder:
        # DURATION and unmanaged EMAIL VALARM must survive; external file mode 0640 preserved
        local_mod.edit(groups, {
            "event": {"seriesId": "bom-uid@example.com", "calendarId": bom_group["id"]},
            "scope": "all",
            "changes": {"title": "BOM Edited", "location": "", "remind": "", "schedule": None},
        })
        with open(bom_path, "r", encoding="utf-8") as handle:
            edited = handle.read()
        self.assertIn("SUMMARY:BOM Edited", edited)
        self.assertIn("DURATION:P1D", edited)
        self.assertNotIn("LOCATION:Old Room", edited)
        self.assertNotIn("TRIGGER:-PT10M", edited)
        self.assertIn("ACTION:EMAIL", edited)
        self.assertIn("TRIGGER;RELATED=END:-PT5M", edited)
        self.assertEqual(os.stat(bom_path).st_mode & 0o777, 0o640)

        # Moving a colliding UID into BOM-prefixed calendar must still be rejected
        local_mod.atomic_write(local_mod.group_ics_path(uni), (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:bom-uid@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261019\r\nDTEND;VALUE=DATE:20261020\r\nSUMMARY:Source Collide\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        ))
        with self.assertRaises(local_mod.Failure):
            local_mod.edit(groups, {
                "event": {"seriesId": "bom-uid@example.com", "calendarId": uni["id"]},
                "scope": "all",
                "changes": {"calendarId": bom_group["id"]},
            })

        # Rollback when destination file did not exist (destExisted=False) unlinks new dest
        trab_path = local_mod.group_ics_path(trab)
        os.unlink(trab_path)
        uni_path = local_mod.group_ics_path(uni)
        real_atomic_write = local_mod.atomic_write

        def fail_uni(path, content):
            if path == uni_path:
                raise local_mod.Failure("simulated source fail")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_uni
        try:
            with self.assertRaises(local_mod.Failure):
                local_mod.edit(groups, {
                    "event": {"seriesId": "bom-uid@example.com", "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": trab["id"]},
                })
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertFalse(os.path.exists(trab_path))
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))

    def test_recovery_preserves_journal_on_missing_or_unwritable_targets_and_multi_vcalendar_collision(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups
        uni_path = local_mod.group_ics_path(uni)
        trab_path = local_mod.group_ics_path(trab)

        # 1. Multi-VCALENDAR destination UID collision must be rejected
        multi_dest = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//A//EN\r\nEND:VCALENDAR\r\n"
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//B//EN\r\n"
            "BEGIN:VEVENT\r\nUID:multi-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261020\r\nDTEND;VALUE=DATE:20261021\r\nSUMMARY:Second Cal\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        src_ev = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:multi-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261019\r\nDTEND;VALUE=DATE:20261020\r\nSUMMARY:First Cal\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        local_mod.atomic_write(uni_path, src_ev)
        local_mod.atomic_write(trab_path, multi_dest)
        with self.assertRaises(local_mod.Failure):
            local_mod.edit(groups, {
                "event": {"seriesId": "multi-1@example.com", "calendarId": uni["id"]},
                "scope": "all",
                "changes": {"calendarId": trab["id"]},
            })

        # 2. Recovery when destExisted=True but dest is missing (unmounted mountpoint) must NOT create phantom file
        empty = local_mod.empty_ics()
        missing_dest = os.path.join(self.home.name, "unmounted", "cal.ics")
        local_mod.write_move_journal(
            uni_path, missing_dest, empty, True,
            local_mod.text_sha256(src_ev),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(multi_dest),
            local_mod.text_sha256(src_ev),
        )
        with self.assertRaises(local_mod.Failure):
            local_mod.recover_pending_move()
        self.assertFalse(os.path.exists(missing_dest))
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))

        # 3. Recovery when source write fails must NOT roll back dest or delete journal
        local_mod.atomic_write(trab_path, src_ev)
        local_mod.write_move_journal(
            uni_path, trab_path, empty, True,
            local_mod.text_sha256(src_ev),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(multi_dest),
            local_mod.text_sha256(src_ev),
        )
        real_atomic_write = local_mod.atomic_write

        def fail_src(path, content):
            if path == uni_path:
                raise local_mod.Failure("source read-only")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_src
        try:
            with self.assertRaises(local_mod.Failure):
                local_mod.recover_pending_move()
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["First Cal"])

        # Once source is writable again, recovery completes cleanly and removes journal
        local_mod.recover_pending_move()
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual(local_mod.read_group_events(uni), [])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["First Cal"])

        # 4. atomic_write wraps OSError from mkstemp/makedirs on read-only parent dir as Failure
        ro_dir = os.path.join(self.home.name, "readonly")
        os.makedirs(ro_dir, mode=0o500)
        try:
            with self.assertRaises(local_mod.Failure):
                local_mod.atomic_write(os.path.join(ro_dir, "blocked.ics"), local_mod.empty_ics())
        finally:
            os.chmod(ro_dir, 0o700)

    def test_recovery_verifies_file_hashes_and_never_overwrites_external_edits(self):
        groups = local_mod.ensure_store()
        uni, trab, _ = groups
        uni_path = local_mod.group_ics_path(uni)
        trab_path = local_mod.group_ics_path(trab)
        empty = local_mod.empty_ics()

        src_before = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:ext-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261019\r\nDTEND;VALUE=DATE:20261020\r\nSUMMARY:Original\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        dst_before = empty
        dst_after = src_before
        external_dest_edit = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//OtherApp//EN\r\n"
            "BEGIN:VEVENT\r\nUID:other-app@example.com\r\nDTSTAMP:20261002T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261021\r\nDTEND;VALUE=DATE:20261022\r\nSUMMARY:External App Edit\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        external_src_edit = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//OtherApp//EN\r\n"
            "BEGIN:VEVENT\r\nUID:other-src@example.com\r\nDTSTAMP:20261002T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261022\r\nDTEND;VALUE=DATE:20261023\r\nSUMMARY:External Src Edit\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )

        # Case A: external app edited destination while source is still before -> refuse overwrite
        local_mod.atomic_write(uni_path, src_before)
        local_mod.atomic_write(trab_path, external_dest_edit)
        local_mod.write_move_journal(
            uni_path, trab_path, empty, True,
            local_mod.text_sha256(src_before),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(dst_before),
            local_mod.text_sha256(dst_after),
        )
        with self.assertRaises(local_mod.Failure):
            local_mod.recover_pending_move()
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["External App Edit"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Original"])
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))

        # Case B: external app edited source while dest is after -> refuse overwrite
        local_mod.atomic_write(uni_path, external_src_edit)
        local_mod.atomic_write(trab_path, dst_after)
        with self.assertRaises(local_mod.Failure):
            local_mod.recover_pending_move()
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["External Src Edit"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["Original"])
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))

        # Case C: crash happened BEFORE dest write and another app edited source -> clean up journal, touch neither file
        local_mod.atomic_write(uni_path, external_src_edit)
        local_mod.atomic_write(trab_path, dst_before)
        local_mod.recover_pending_move()
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["External Src Edit"])
        self.assertEqual(local_mod.read_group_events(trab), [])

        # Case D: crash happened AFTER both writes and another app later edited dest -> clean up journal, preserve external dest edit
        local_mod.atomic_write(uni_path, empty)
        local_mod.atomic_write(trab_path, external_dest_edit)
        local_mod.write_move_journal(
            uni_path, trab_path, empty, True,
            local_mod.text_sha256(src_before),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(dst_before),
            local_mod.text_sha256(dst_after),
        )
        local_mod.recover_pending_move()
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["External App Edit"])
        self.assertEqual(local_mod.read_group_events(uni), [])

        # Case E: live in-process rollback refuses to overwrite dest if modified externally between writes
        local_mod.atomic_write(uni_path, src_before)
        local_mod.atomic_write(trab_path, dst_before)
        real_atomic_write = local_mod.atomic_write

        def tamper_dest_and_fail_source(path, content):
            if path == uni_path:
                real_atomic_write(trab_path, external_dest_edit)
                raise local_mod.Failure("simulated source failure")
            return real_atomic_write(path, content)

        local_mod.atomic_write = tamper_dest_and_fail_source
        try:
            with self.assertRaises(local_mod.Failure):
                local_mod.edit(groups, {
                    "event": {"seriesId": "ext-1@example.com", "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": trab["id"]},
                })
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["External App Edit"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Original"])
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        local_mod.remove_move_journal()

        # Case F: corrupted .move-source.ics payload hash rejected without modifying source
        local_mod.atomic_write(uni_path, src_before)
        local_mod.atomic_write(trab_path, dst_after)
        local_mod.write_move_journal(
            uni_path, trab_path, empty, True,
            local_mod.text_sha256(src_before),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(dst_before),
            local_mod.text_sha256(dst_after),
        )
        local_mod.atomic_write(local_mod.move_payload_path("source"), "CORRUPTED")
        with self.assertRaises(local_mod.Failure):
            local_mod.recover_pending_move()
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Original"])
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        local_mod.remove_move_journal()

        # Case G: destExisted=False crash recovery after dest write completes source update cleanly
        local_mod.atomic_write(uni_path, src_before)
        local_mod.atomic_write(trab_path, dst_after)
        local_mod.write_move_journal(
            uni_path, trab_path, empty, False,
            local_mod.text_sha256(src_before),
            local_mod.text_sha256(empty),
            None,
            local_mod.text_sha256(dst_after),
        )
        local_mod.recover_pending_move()
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual(local_mod.read_group_events(uni), [])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(trab)], ["Original"])

        # Case H: rollback write failure surfaces explicit dual-failure message and keeps journal
        local_mod.atomic_write(uni_path, src_before)
        local_mod.atomic_write(trab_path, dst_before)
        calls = {"dest_writes": 0}

        def fail_src_and_rollback(path, content):
            if path == trab_path:
                calls["dest_writes"] += 1
                if calls["dest_writes"] == 2:
                    raise local_mod.Failure("rollback write failed")
            if path == uni_path:
                raise local_mod.Failure("source write failed")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_src_and_rollback
        try:
            with self.assertRaises(local_mod.Failure) as ctx:
                local_mod.edit(groups, {
                    "event": {"seriesId": "ext-1@example.com", "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": trab["id"]},
                })
            self.assertIn("rollback also failed", str(ctx.exception))
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        local_mod.remove_move_journal()

    def test_shared_calendar_move_preserves_journal_instead_of_overwriting(self):
        groups = local_mod.ensure_store()
        uni = groups[0]
        uni_path = local_mod.group_ics_path(uni)
        shared_src_path = os.path.join(self.home.name, "shared-src.ics")
        shared_dst_path = os.path.join(self.home.name, "shared-dst.ics")
        local_mod.add_group({"name": "SharedSrc", "path": shared_src_path})
        local_mod.add_group({"name": "SharedDst", "path": shared_dst_path})
        groups = local_mod.ensure_store()
        shared_src = next(g for g in groups if g["name"] == "SharedSrc")
        shared_dst = next(g for g in groups if g["name"] == "SharedDst")
        empty = local_mod.empty_ics()
        ev_ics = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
            "BEGIN:VEVENT\r\nUID:shared-1@example.com\r\nDTSTAMP:20261001T000000Z\r\n"
            "DTSTART;VALUE=DATE:20261019\r\nDTEND;VALUE=DATE:20261020\r\nSUMMARY:Shared Event\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        real_atomic_write = local_mod.atomic_write

        # 1. Interrupted move from shared source -> recovery preserves journal and never rewrites shared source
        local_mod.atomic_write(shared_src_path, ev_ics)
        local_mod.atomic_write(uni_path, ev_ics)
        local_mod.atomic_write(local_mod.move_payload_path("source"), "STALE")
        local_mod.write_move_journal(
            shared_src_path, uni_path, empty, True,
            local_mod.text_sha256(ev_ics),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(empty),
            local_mod.text_sha256(ev_ics),
            source_managed=False,
        )
        self.assertFalse(os.path.exists(local_mod.move_payload_path("source")))
        with self.assertRaises(local_mod.Failure) as ctx:
            local_mod.recover_pending_move()
        self.assertIn("shared calendar file", str(ctx.exception))
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_src)], ["Shared Event"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Shared Event"])

        # Even if a journal falsely claims sourceManaged=True for an external path, is_managed_path blocks writes
        with open(local_mod.move_journal_path(), "r", encoding="utf-8") as handle:
            tampered = json.load(handle)
        tampered["sourceManaged"] = True
        local_mod.atomic_write(local_mod.move_payload_path("source"), empty)
        local_mod.atomic_write(local_mod.move_journal_path(), json.dumps(tampered))
        with self.assertRaises(local_mod.Failure) as ctx:
            local_mod.recover_pending_move()
        self.assertIn("shared calendar file", str(ctx.exception))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_src)], ["Shared Event"])
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))

        # Invalid sourceManaged type is rejected; missing sourceManaged fails closed without rewriting
        tampered["sourceManaged"] = "yes"
        local_mod.atomic_write(local_mod.move_journal_path(), json.dumps(tampered))
        with self.assertRaises(local_mod.Failure) as ctx:
            local_mod.recover_pending_move()
        self.assertIn("invalid", str(ctx.exception))
        del tampered["sourceManaged"]
        tampered["sourcePath"] = uni_path
        tampered["destPath"] = shared_dst_path
        local_mod.atomic_write(shared_dst_path, ev_ics)
        local_mod.atomic_write(uni_path, ev_ics)
        local_mod.atomic_write(local_mod.move_journal_path(), json.dumps(tampered))
        with self.assertRaises(local_mod.Failure) as ctx:
            local_mod.recover_pending_move()
        self.assertIn("shared calendar file", str(ctx.exception))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Shared Event"])
        local_mod.remove_move_journal()

        # 2. Live move to shared dest (existing) when managed source write fails -> skip rollback, keep journal
        local_mod.atomic_write(uni_path, ev_ics)
        local_mod.atomic_write(shared_dst_path, empty)

        def fail_uni(path, content):
            if path == uni_path:
                raise local_mod.Failure("managed source temporarily unwritable")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_uni
        try:
            with self.assertRaises(local_mod.Failure) as ctx:
                local_mod.edit(groups, {
                    "event": {"seriesId": "shared-1@example.com", "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": shared_dst["id"]},
                })
            self.assertIn("automatic rollback was skipped", str(ctx.exception))
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_dst)], ["Shared Event"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(uni)], ["Shared Event"])

        # Next recovery finishes updating managed source without touching shared dest
        shared_dst_mtime_before = os.stat(shared_dst_path).st_mtime_ns
        local_mod.recover_pending_move()
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual(local_mod.read_group_events(uni), [])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_dst)], ["Shared Event"])
        self.assertEqual(os.stat(shared_dst_path).st_mtime_ns, shared_dst_mtime_before)

        # 3. Live move to newly-created shared dest (destExisted=False) when source fails -> do NOT unlink shared dest
        local_mod.atomic_write(uni_path, ev_ics)
        os.unlink(shared_dst_path)
        local_mod.atomic_write = fail_uni
        try:
            with self.assertRaises(local_mod.Failure) as ctx:
                local_mod.edit(groups, {
                    "event": {"seriesId": "shared-1@example.com", "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": shared_dst["id"]},
                })
            self.assertIn("automatic rollback was skipped", str(ctx.exception))
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertTrue(os.path.exists(shared_dst_path))
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        local_mod.remove_move_journal()

        # 4. Live move from shared source to managed dest when shared source write fails -> managed dest rolls back safely
        local_mod.atomic_write(shared_src_path, ev_ics)
        local_mod.atomic_write(uni_path, empty)

        def fail_shared_src(path, content):
            if path == shared_src_path:
                raise local_mod.Failure("shared source write failed")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_shared_src
        try:
            with self.assertRaises(local_mod.Failure) as ctx:
                local_mod.edit(groups, {
                    "event": {"seriesId": "shared-1@example.com", "calendarId": shared_src["id"]},
                    "scope": "all",
                    "changes": {"calendarId": uni["id"]},
                })
            self.assertIn("destination was restored", str(ctx.exception))
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertFalse(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual(local_mod.read_group_events(uni), [])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_src)], ["Shared Event"])

        # 5. Live shared->shared move failure skips rollback and subsequent recovery also preserves journal
        local_mod.atomic_write(shared_src_path, ev_ics)
        local_mod.atomic_write(shared_dst_path, empty)
        local_mod.atomic_write = fail_shared_src
        try:
            with self.assertRaises(local_mod.Failure) as ctx:
                local_mod.edit(groups, {
                    "event": {"seriesId": "shared-1@example.com", "calendarId": shared_src["id"]},
                    "scope": "all",
                    "changes": {"calendarId": shared_dst["id"]},
                })
            self.assertIn("automatic rollback was skipped", str(ctx.exception))
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        with self.assertRaises(local_mod.Failure) as ctx:
            local_mod.recover_pending_move()
        self.assertIn("shared calendar file", str(ctx.exception))
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_src)], ["Shared Event"])
        self.assertEqual([e["title"] for e in local_mod.read_group_events(shared_dst)], ["Shared Event"])
        local_mod.remove_move_journal()

        # 6. Custom-path group placed inside calendars_dir() with a managed-looking filename is still shared
        inside_custom_path = os.path.join(local_mod.calendars_dir(), "g0123456789abcdef.ics")
        self.assertTrue(local_mod.is_managed_path(inside_custom_path))
        local_mod.add_group({"name": "InsideCustom", "path": inside_custom_path})
        groups = local_mod.ensure_store()
        inside_custom = next(g for g in groups if g["name"] == "InsideCustom")
        local_mod.atomic_write(uni_path, ev_ics)
        local_mod.atomic_write(inside_custom_path, empty)
        local_mod.atomic_write = fail_uni
        try:
            with self.assertRaises(local_mod.Failure) as ctx:
                local_mod.edit(groups, {
                    "event": {"seriesId": "shared-1@example.com", "calendarId": uni["id"]},
                    "scope": "all",
                    "changes": {"calendarId": inside_custom["id"]},
                })
            self.assertIn("automatic rollback was skipped", str(ctx.exception))
        finally:
            local_mod.atomic_write = real_atomic_write
        self.assertTrue(os.path.exists(local_mod.move_journal_path()))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(inside_custom)], ["Shared Event"])
        local_mod.remove_move_journal()

        # Also as source: sourceManaged must be recorded False so recovery refuses to rewrite it
        local_mod.atomic_write(inside_custom_path, ev_ics)
        local_mod.atomic_write(shared_dst_path, empty)

        def fail_inside_custom(path, content):
            if path == inside_custom_path:
                raise local_mod.Failure("inside custom source write failed")
            return real_atomic_write(path, content)

        local_mod.atomic_write = fail_inside_custom
        try:
            with self.assertRaises(local_mod.Failure):
                local_mod.edit(groups, {
                    "event": {"seriesId": "shared-1@example.com", "calendarId": inside_custom["id"]},
                    "scope": "all",
                    "changes": {"calendarId": shared_dst["id"]},
                })
        finally:
            local_mod.atomic_write = real_atomic_write
        with open(local_mod.move_journal_path(), "r", encoding="utf-8") as handle:
            self.assertFalse(json.load(handle)["sourceManaged"])
        with self.assertRaises(local_mod.Failure) as ctx:
            local_mod.recover_pending_move()
        self.assertIn("shared calendar file", str(ctx.exception))
        self.assertEqual([e["title"] for e in local_mod.read_group_events(inside_custom)], ["Shared Event"])
        local_mod.remove_move_journal()


if __name__ == "__main__":
    report = io.StringIO()
    result = unittest.TextTestRunner(stream=report).run(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__]))
    if not result.wasSuccessful():
        sys.stderr.write(report.getvalue())
        sys.exit(1)
    print("ok local [%s]: %d cases" % (os.environ.get("TZ", "local"), result.testsRun))
