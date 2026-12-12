# Local patches on `crmne.omacal`

This clone carries local changes **not pushed upstream**. Nothing protects
them if the plugin is reset, cleaned, re-cloned or removed; keep the note
and the backup patch.

Backup patch (outside this repo, survives a reset/wipe):
`~/.config/omacal/0001-feat-read-local-.ics-files-as-calendar-feeds.patch`
(regenerate: `git format-patch -1 <commit> -o ~/.config/omacal`;
re-apply: `git am ~/.config/omacal/0001-*.patch`).

## `341fc2b` feat: read local .ics files as calendar feeds

On top of `f54f08c` (Release Calendar for Omarchy 1.3.1). Accepts
`file://….ics`, absolute `/….ics`, `~/….ics` local calendar files as
read-only, re-read-each-refresh feeds alongside `https`/`webcal`; rejects
non-`.ics`, non-local `file://`, and non-https remotes; validates
`BEGIN:VCALENDAR`. Touches `backends/feeds.py`, `backends/Feeds.js`,
`SettingsView.qml`, `README.md`, `tests/test_feeds.py`.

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
