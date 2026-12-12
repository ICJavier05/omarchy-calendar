# Local patches on `crmne.omacal`

This clone carries local changes **not pushed upstream**. Nothing protects
them if the plugin is reset, cleaned, re-cloned or removed; keep the note
and the backup patch.

Backup patches (outside this repo, survive a reset/wipe):
`~/.config/omacal/0001-*.patch` .. `0003-*.patch`
(regenerate: `git format-patch origin/main..HEAD -o ~/.config/omacal`;
re-apply: `git am ~/.config/omacal/000*.patch`).

## `341fc2b` feat: read local .ics files as calendar feeds

On top of `f54f08c` (Release Calendar for Omarchy 1.3.1). Accepts
`file://….ics`, absolute `/….ics`, `~/….ics` local calendar files as
read-only, re-read-each-refresh feeds alongside `https`/`webcal`; rejects
non-`.ics`, non-local `file://`, and non-https remotes; validates
`BEGIN:VCALENDAR`. Touches `backends/feeds.py`, `backends/Feeds.js`,
`SettingsView.qml`, `README.md`, `tests/test_feeds.py`.

## Local writable calendars and groups

On top of `2d4cf24`. Adds a writable `Local` backend (`backends/Local.js`,
`backends/local.py`) storing groups in `~/.config/omacal/local.json` and one
`.ics` file per group in `~/.config/omacal/local/` (mode `600`, atomic writes),
seeded on first run with empty `Universidad`, `Trabajo`, and `Personal` groups.
Events can be created, edited, moved between groups, and deleted from `Panel.qml`
and `QuickAdd.qml`; `SettingsView.qml` provides group CRUD (add, inline rename
preserving id/events, and two-step delete removing the group and its events,
while blocking removal of the last group). The read-only feed list in
`~/.config/omacal/feeds.json` is never touched. Touches `backends/Local.js`,
`backends/local.py`, `BarWidget.qml`, `QuickAdd.qml`, `SettingsView.qml`,
`Calendar.js`, `manifest.json`, `README.md`, `LOCAL-PATCHES.md`, `tests/run`,
`tests/test_local.py`, `tests/backends.test.js`, `tests/calendar.test.js`.

## Does `omarchy plugin update` wipe it?

**Verified on this Omarchy version: no.** `omarchy-plugin-update` runs
`git fetch` + `git merge --ff-only` and `git reset --hard ORIG_HEAD` only
to roll back an update that fails `omarchy-plugin-validate`. With a local
commit on top it:

- prints `Updated crmne.omacal.` and does nothing, or
- prints `cannot fast-forward …; you have local changes`, does nothing.

Either way **the local commit is not deleted**. `omarchy update` (full
system update) does not touch plugins at all.

But it also means **upstream improvements don't come in** while your
commit is on top; pull them in yourself (`git pull` + merge/rebase).

**A manual `git reset --hard`, `git clean`, `git checkout`, `git restore`,
`omarchy plugin remove` + re-add, or a fresh re-clone WOULD lose the
patch.** Re-apply it from the backup above.
