"""The local writable calendar helper: run by tests/run in several zones.

/usr/bin/python3 -I tests/test_local.py
"""
import importlib.util
import io
import json
import os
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


if __name__ == "__main__":
    report = io.StringIO()
    result = unittest.TextTestRunner(stream=report).run(unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__]))
    if not result.wasSuccessful():
        sys.stderr.write(report.getvalue())
        sys.exit(1)
    print("ok local [%s]: %d cases" % (os.environ.get("TZ", "local"), result.testsRun))
