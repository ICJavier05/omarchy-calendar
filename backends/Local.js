// The local calendar backend: writable calendar groups kept in
// ~/.config/omacal/local.json and one .ics file per group under
// ~/.config/omacal/local/. Read and written through backends/local.py, with
// titles, places and group names sent on stdin rather than on a command line.
//
// Qt-free and self-contained, so it runs under plain node.

var info = {
  id: "local",
  name: "Local",
  capabilities: {
    create: true,
    edit: true,
    delete: true,
    watch: false,
    timeTracking: false,
    dayLink: false,
    clearsReminders: true
  }
}

var helperTimeoutSeconds = 30
var maximumWeeksPerFetch = 8

function isDayKey(value) {
  return /^\d{4}-\d{2}-\d{2}$/.test(String(value || ""))
}

function isGroupId(value) {
  return /^g[0-9a-f]{16}$/.test(String(value || ""))
}

function helper(context, action, args) {
  var dir = String(context && context.dir ? context.dir : "").replace(/\/+$/, "")
  return ["timeout", "-k", "3", String(helperTimeoutSeconds), "/usr/bin/python3", "-I",
    dir + "/backends/local.py", action].concat(args || [])
}

function parseAnswer(output) {
  var line = String(output || "").replace(/^\s+|\s+$/g, "").split("\n")[0]
  try {
    var value = JSON.parse(line)
    return value && typeof value === "object" ? value : null
  } catch (e) {
    return null
  }
}

function probeCommand(context) {
  return helper(context, "probe")
}

function probe(output) {
  var answer = parseAnswer(output)
  if (answer && !Array.isArray(answer) && answer.ok === true)
    return { mode: "local", version: "", account: "", error: "" }
  if (answer && !Array.isArray(answer) && answer.error)
    return { mode: "", version: "", account: "", error: String(answer.error).substr(0, 300) }
  return { mode: "", version: "", account: "", error: "Local calendars could not start. Is /usr/bin/python3 there?" }
}

function modeNote() {
  return ""
}

function fetchCommand(mode, weekKeys, context) {
  var keys = []
  var list = Array.isArray(weekKeys) ? weekKeys : []
  for (var i = 0; i < list.length && keys.length < maximumWeeksPerFetch; i++)
    if (isDayKey(list[i]) && keys.indexOf(list[i]) === -1) keys.push(list[i])
  return helper(context, "weeks", keys)
}

function calendarsCommand(context) {
  return helper(context, "calendars")
}

function listCommand(context) {
  return helper(context, "list")
}

function parseList(output) {
  var answer = parseAnswer(output)
  if (!Array.isArray(answer)) return null
  var out = []
  for (var i = 0; i < answer.length && out.length < 50; i++) {
    var g = answer[i]
    if (!g || !isGroupId(g.id)) continue
    var item = {
      id: String(g.id),
      name: String(g.name || "").substr(0, 128),
      color: String(g.color || "").substr(0, 32)
    }
    if (g.path !== undefined) item.path = String(g.path || "").substr(0, 512)
    if (g.customPath !== undefined) item.customPath = g.customPath === true
    out.push(item)
  }
  return out
}

function addGroupCommand(name, pathOrContext, maybeContext) {
  var hasPath = maybeContext !== undefined
  var customPath = hasPath ? String(pathOrContext || "").replace(/^\s+|\s+$/g, "") : ""
  var context = hasPath ? maybeContext : pathOrContext
  var payload = { name: String(name || "") }
  if (customPath !== "") payload.path = customPath
  return { command: helper(context, "add-group"), input: JSON.stringify(payload) }
}

function renameGroupCommand(id, name, context) {
  if (!isGroupId(id)) return { command: [], input: "" }
  return { command: helper(context, "rename-group"), input: JSON.stringify({ id: String(id), name: String(name || "") }) }
}

function removeGroupCommand(id, context) {
  return { command: isGroupId(id) ? helper(context, "remove-group", [String(id)]) : [], input: "" }
}

function canDelete(event) {
  return !!event && !event.recurring && event.editable !== false
    && String(event.seriesId || "") !== "" && String(event.calendarId || "") !== ""
}

function eventReference(event) {
  var e = event || {}
  return {
    seriesId: String(e.seriesId || ""),
    calendarId: String(e.calendarId || ""),
    allDay: e.allDay === true
  }
}

function writeCommand(kind, payload, context) {
  var p = payload || {}
  var request
  if (kind === "create") request = p
  else if (kind === "edit") request = { event: eventReference(p.event), scope: p.scope, changes: p.changes }
  else if (kind === "delete") request = { event: eventReference(p.event) }
  else return { command: [], input: "" }
  return { command: helper(context, "write"), input: JSON.stringify({ kind: kind, request: request }) }
}

function writeResult(exitCode, output) {
  var answer = parseAnswer(output)
  if (exitCode === 0 && answer && !Array.isArray(answer) && answer.ok === true)
    return { ok: true, message: String(answer.message || "") }
  if (answer && !Array.isArray(answer) && answer.error)
    return { ok: false, message: String(answer.error).substr(0, 300) }
  if (exitCode === 124)
    return { ok: false, message: "Local calendars took too long to answer." }
  return { ok: false, message: "Calendar for Omarchy could not update the local calendars (exit " + exitCode + ")." }
}

function dayUrl() {
  return ""
}

if (typeof module !== "undefined") {
  module.exports = {
    info: info,
    helper: helper,
    isGroupId: isGroupId,
    probeCommand: probeCommand,
    probe: probe,
    modeNote: modeNote,
    fetchCommand: fetchCommand,
    calendarsCommand: calendarsCommand,
    listCommand: listCommand,
    parseList: parseList,
    addGroupCommand: addGroupCommand,
    renameGroupCommand: renameGroupCommand,
    removeGroupCommand: removeGroupCommand,
    canDelete: canDelete,
    writeCommand: writeCommand,
    writeResult: writeResult,
    dayUrl: dayUrl
  }
}
