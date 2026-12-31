// The admin page: everything through the server's API with the session
// token of /api/v1/admin/login (kept in sessionStorage: gone with the tab).
// Text from devices is untrusted: it only ever goes into textContent.
"use strict";

const $ = (id) => document.getElementById(id);
const TOKEN = "aember-fleet-token";
const USER = "aember-fleet-user";
const ROLE = "aember-fleet-role";

function token() { return sessionStorage.getItem(TOKEN); }

function show(text, error = false) {
  const m = $("message");
  m.textContent = text;
  m.className = error ? "error" : "";
  m.hidden = !text;
}

async function api(method, path, body, extra = {}) {
  const headers = { ...extra };
  if (token()) headers.Authorization = "Bearer " + token();
  const raw = body instanceof Blob;
  if (body !== undefined && !raw) headers["Content-Type"] = "application/json";
  const r = await fetch(path, {
    method, headers, body: body === undefined || raw ? body : JSON.stringify(body),
  });
  let data = {};
  try { data = await r.json(); } catch { /* empty body */ }
  if (r.status === 401 && path !== "/api/v1/admin/login") {
    logout("Your session ended: log in again.");
    throw new Error("logged out");
  }
  if (r.status === 403 && String(data.detail).includes("change the default password")) {
    enter(sessionStorage.getItem(USER) || "admin", true);  // e.g. after a reload
    throw new Error("logged out");
  }
  if (!r.ok) {
    const detail = typeof data.detail === "string" ? data.detail
      : JSON.stringify(data.detail ?? r.statusText);
    throw new Error(detail);
  }
  return data;
}

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}

function ago(seconds) {
  if (!seconds) return "never";
  const s = Math.max(0, Date.now() / 1000 - seconds);
  if (s < 90) return `${Math.round(s)} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 172800) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

function running(status) {
  const items = (status && Array.isArray(status.containers)) ? [...status.containers] : [];
  if (status && status.system && status.system.version) {
    items.push({ name: "system", version: status.system.version, state: status.system.state });
  }
  return items.map((c) => `${c.name} ${c.version ?? "?"}${c.state ? ` (${c.state})` : ""}`)
    .join(", ") || "—";
}

// Everything on a device, one line each: what PID 1 reports (services),
// joined with what the fleet did (containers: version, result, error).
function inventory(status, desired) {
  const fleet = new Map(((status && status.containers) || []).map((c) => [c.name, c]));
  const items = ((status && status.services) || []).map((s) => {
    const f = fleet.get(s.name);
    fleet.delete(s.name);
    return { name: s.name, type: s.type, state: s.state, added: s.added, fleet: f };
  });
  // On its way there: assigned, the device hasn't reported on it yet.
  for (const name of Object.keys(desired || {})) {
    if (name !== "aember-os" && !fleet.has(name) && !items.some((i) => i.name === name)) {
      items.push({ name, type: "container", state: "" });
    }
  }
  // Assigned, but not running there (e.g. it failed and is gone again).
  for (const f of fleet.values()) items.push({ name: f.name, type: "container", state: "", fleet: f });
  return items;
}

function kind(item) {
  if (item.type === "process") return "service";
  return CONNECTION.has(item.name) ? "fleet connection" : "container";
}

function versionText(item) {
  if (item.type === "process") return "part of the system";
  return (item.fleet && item.fleet.version) || (item.state ? "from the image" : "—");
}

function stateBadge(state) {
  if (!state) return el("span", "not reported", "badge warn");
  const s = state.toLowerCase();
  const cls = s === "running" ? "good" : (s === "failed" || s === "crashed" ? "bad" : "warn");
  return el("span", s, `badge ${cls}`);
}

let releases = [];        // what the server has, oldest first
const chosen = new Map();  // "device container" -> version picked, not sent yet

// The agent can't replace itself (stopping it would cut the update off).
const FIXED = new Set(["aember-fleet-agent"]);
// Claiming and updates go through these two: not apps, never removed.
const CONNECTION = new Set(["aember-auth", "aember-fleet-agent"]);

// The result of the last update, or that one is on its way.
function updateText(d, item) {
  const f = item.fleet;
  if ((d.remove || []).includes(item.name)) {
    return f && f.state === "error" ? `not removed: ${f.error}` : "waiting for the device: remove";
  }
  const wanted = (d.desired || {})[item.name];
  const last = f ? [f.state, f.error].filter(Boolean).join(": ") : "";
  const settled = f && (f.version === wanted || f.state === "error"
    || (f.failed_versions || []).includes(wanted));
  if (wanted && !settled) return `waiting for the device: ${wanted}`;
  return last || "—";
}

function updateControl(d, item) {
  const td = el("td");
  if (!isAdmin() || !d.claimed || item.type !== "container" || !item.state
    || FIXED.has(item.name)) return td;
  const row = el("div", null, "update");
  td.append(row);
  if (!CONNECTION.has(item.name)) {
    if (item.state === "disabled") {
      row.append(commandButton(d, "start", item.name));
    } else {
      row.append(commandButton(d, "restart", item.name), commandButton(d, "stop", item.name));
    }
  }
  if (item.added && !CONNECTION.has(item.name)) row.append(removeButton(d, item));
  const now = item.fleet && item.fleet.version;
  const failed = (item.fleet && item.fleet.failed_versions) || [];
  const versions = releases
    .filter((a) => a.container === item.name && a.arch === d.arch && a.version !== now)
    .map((a) => a.version).reverse();  // newest first
  if (!versions.length) return td;
  const key = `${d.id} ${item.name}`;
  const select = el("select");
  select.setAttribute("aria-label", `Version of ${item.name}`);
  for (const v of versions) {
    const o = el("option", failed.includes(v) ? `${v} (failed here)` : v);
    o.value = v;
    o.disabled = failed.includes(v);  // the device won't try it again
    select.append(o);
  }
  const usable = versions.filter((v) => !failed.includes(v));
  if (usable.length) select.value = usable.includes(chosen.get(key)) ? chosen.get(key) : usable[0];
  select.addEventListener("change", () => chosen.set(key, select.value));
  const b = el("button", "Update", "primary small");
  b.type = "button";
  b.disabled = !usable.length;
  b.addEventListener("click", () => {
    const version = select.value;
    if (!window.confirm(`Update ${item.name} on ${d.name} to ${version}?\n\n`
      + "It restarts, and goes back to the old version by itself if the new one doesn't stay up. "
      + `From now on this device follows its own version of ${item.name}, not its group's.`)) return;
    chosen.delete(key);
    act(() => api("POST", "/api/v1/admin/assign", { container: item.name, version, device: d.id }),
      `${item.name} ${version} is on its way to ${d.name}`);
  });
  row.prepend(select, b);
  return td;
}

const WHAT = {
  reboot: "Restart device", poweroff: "Turn off device",
  start: "Start", stop: "Stop", restart: "Restart",
};
const NOTE = {
  reboot: "Everything on it stops for a moment.",
  poweroff: "Nobody can switch it on again from here: someone has to do it at the device.",
  start: "",
  stop: "It stays stopped, also after a restart of the device, until you start it here.",
  restart: "",
};

// Asks the device to do something once, at its next check-in.
function commandButton(d, action, container = "") {
  const b = el("button", WHAT[action], container ? "link" : "small");
  b.type = "button";
  b.disabled = (d.commands || []).some((c) => c.state === "waiting"
    && c.action === action && c.container === container);
  b.addEventListener("click", () => {
    const what = container ? `${WHAT[action]} ${container} on ${d.name}?`
      : `${WHAT[action]} ${d.name}?`;
    if (!window.confirm(`${what}\n\n${NOTE[action]}`.trim())) return;
    act(() => api("POST", "/api/v1/admin/command", { device: d.id, action, container }),
      `Asked ${d.name}: ${WHAT[action].toLowerCase()}${container ? ` ${container}` : ""}`);
  });
  return b;
}

function commandResult(c) {
  if (c.state === "failed") return `failed: ${c.error}`;
  if (c.state === "waiting") return "waiting for the device";
  if (c.state === "expired") return "expired: the device was away";
  return "done";
}

function deviceControl(d) {
  if (!d.claimed) return null;
  const row = el("div", null, "install");
  if (isAdmin()) row.append(commandButton(d, "reboot"), commandButton(d, "poweroff"));
  const last = (d.commands || [])[0];
  if (last) {
    row.append(el("span", `Last: ${WHAT[last.action].toLowerCase()} ${last.container}`.trim()
      + `, ${ago(last.created)}: ${commandResult(last)}`, "dim"));
  }
  return row.childElementCount ? row : null;
}

function removeButton(d, item) {
  const b = el("button", "Remove", "link");
  b.type = "button";
  b.disabled = (d.remove || []).includes(item.name);
  b.addEventListener("click", () => {
    if (!window.confirm(`Remove ${item.name} from ${d.name}?\n\n`
      + "It stops and is deleted from the device. Data it saved in its own folders stays there. "
      + "It also stays off this device if its group has it, until you install it here again.")) return;
    act(() => api("POST", "/api/v1/admin/remove", { container: item.name, device: d.id }),
      `${item.name} will be removed from ${d.name}`);
  });
  return b;
}

// Uploaded containers this device doesn't have, newest version of each first.
function installRow(d, items) {
  if (!isAdmin() || !d.claimed || !d.status || !d.status.services) return null;
  const here = new Set(items.filter((i) => i.state).map((i) => i.name));
  const failed = new Map(items.map((i) => [i.name, (i.fleet && i.fleet.failed_versions) || []]));
  const fit = releases.filter((a) => a.arch === d.arch && !here.has(a.container)
    && a.container !== "aember-os" && !CONNECTION.has(a.container)).reverse();
  const row = el("div", null, "install");
  if (!fit.length) {
    row.append(el("p", "To install another container, upload its signed release under Rollout.", "hint"));
    return row;
  }
  const key = `${d.id} +install`;
  const select = el("select");
  select.setAttribute("aria-label", "Container to install");
  for (const a of fit) {
    const bad = (failed.get(a.container) || []).includes(a.version);
    const o = el("option", `${a.container} ${a.version}${bad ? " (failed here)" : ""}`);
    o.value = `${a.container}\u0000${a.version}`;
    o.disabled = bad;
    select.append(o);
  }
  const usable = [...select.options].filter((o) => !o.disabled).map((o) => o.value);
  if (usable.length) select.value = usable.includes(chosen.get(key)) ? chosen.get(key) : usable[0];
  select.addEventListener("change", () => chosen.set(key, select.value));
  const b = el("button", "Install container", "primary small");
  b.type = "button";
  b.disabled = !usable.length;
  b.addEventListener("click", () => {
    const [container, version] = select.value.split("\u0000");
    if (!window.confirm(`Install ${container} ${version} on ${d.name}?\n\n`
      + "The device removes it again by itself if it doesn't stay up.")) return;
    chosen.delete(key);
    act(() => api("POST", "/api/v1/admin/assign", { container, version, device: d.id }),
      `${container} ${version} is on its way to ${d.name}`);
  });
  row.append(select, b);
  return row;
}

// A release file (aember-build-helper's `aember sign`): one line of JSON with
// the signed manifest, then the package. The server checks the signature.
async function readRelease(file) {
  const bad = new Error(`${file.name} is not a signed release: make one with "aember sign"`);
  const start = new Uint8Array(await file.slice(0, 4096).arrayBuffer());
  const end = start.indexOf(10);
  if (end < 0) throw bad;
  let header, fields;
  try {
    header = JSON.parse(new TextDecoder().decode(start.slice(0, end)));
    fields = JSON.parse(atob(header.manifest));
  } catch { throw bad; }
  if (header.format !== "aember-release-v1" || typeof header.signature !== "string") throw bad;
  return { header, fields, body: file.slice(end + 1, file.size, "application/octet-stream") };
}

function detailsRow(d) {
  const tr = el("tr", null, "details");
  const td = el("td");
  td.colSpan = 8;
  tr.append(td);
  const items = inventory(d.status, d.desired);
  if (!d.status || !d.status.services) {
    td.append(el("p", d.status
      ? "This device's fleet agent is too old to report its services."
      : "Nothing reported yet: a device reports once it is claimed.", "hint"));
    if (!items.length) return tr;
  }
  const table = el("table");
  const head = el("tr");
  for (const h of ["Name", "Type", "State", "Version", "Last update", ""]) head.append(el("th", h));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  for (const item of items) {
    const row = el("tr");
    const state = el("td");
    state.append(stateBadge(item.state));
    row.append(el("td", item.name), el("td", kind(item)),
      state, el("td", versionText(item)),
      el("td", updateText(d, item)), updateControl(d, item));
    body.append(row);
  }
  table.append(thead, body);
  td.append(table);
  const install = installRow(d, items);
  if (install) td.append(install);
  const control = deviceControl(d);
  if (control) td.append(control);
  return tr;
}

const opened = new Set();  // device ids whose details are open (kept on refresh)

// A waiting device, claimed from the list: for one without a screen.
function claimButton(d) {
  const b = el("button", "Claim", "primary small");
  b.type = "button";
  b.addEventListener("click", () => {
    const group = window.prompt(`Claim ${d.name} (${d.claim_code}) into which group?\n\n`
      + "Anyone who can reach this server can put a device in this list. Claim it only "
      + "if it's yours: compare the code with the device's when it shows one.", "default");
    if (!group || !group.trim()) return;
    act(() => api("POST", "/api/v1/admin/claim", { code: d.claim_code, group: group.trim() }),
      `${d.name} claimed into group ${group.trim()}`);
  });
  return b;
}

function renderDevices(devices) {
  const body = $("devices");
  body.replaceChildren();
  for (const d of devices) {
    const tr = el("tr");
    tr.append(el("td", d.name));
    const state = el("td");
    if (d.claimed) {
      state.append(el("span", "claimed", "badge good"));
    } else {
      state.append(el("span", "waiting", "badge warn"), " ", el("span", d.claim_code, "code"));
      if (isAdmin()) state.append(" ", claimButton(d));
    }
    tr.append(state, el("td", d.group || "—"), el("td", d.arch), el("td", ago(d.last_seen)));
    tr.append(el("td", running(d.status)));
    const wanted = Object.entries(d.desired || {}).map(([c, v]) => `${c} ${v}`).join(", ");
    tr.append(el("td", wanted || "—"));
    const more = el("td");
    const b = el("button", opened.has(d.id) ? "Hide" : "Details", "link");
    b.type = "button";
    b.setAttribute("aria-expanded", String(opened.has(d.id)));
    b.addEventListener("click", () => {
      if (!opened.delete(d.id)) opened.add(d.id);
      renderDevices(devices);
    });
    more.append(b);
    tr.append(more);
    body.append(tr);
    if (opened.has(d.id)) body.append(detailsRow(d));
  }
  $("no-devices").hidden = devices.length > 0;
}

// --- the Rollout page -------------------------------------------------------

let fleet = { devices: [], assignments: [] };  // the last refresh
const ticked = new Set();  // device ids
const rollout = $("rollout");

function options(select, entries) {
  const keep = select.value;
  select.replaceChildren(...entries.map(([value, text]) => {
    const o = el("option", text);
    o.value = value;
    return o;
  }));
  if (entries.some(([value]) => value === keep)) select.value = keep;
}

function picked() {
  const [container, version] = rollout.release.value.split("\u0000");
  return { container, version };
}

function shown() {
  const group = rollout.group.value;
  return fleet.devices.filter((d) => d.claimed && (!group || d.group === group));
}

// How far this device is with the picked release.
function progress(d, container, version) {
  const item = inventory(d.status, d.desired).find((i) => i.name === container);
  const f = item && item.fleet;
  if (f && f.version === version) {
    return item.state === "disabled" ? ["installed, but stopped", "warn"] : ["runs it", "good"];
  }
  if (!releases.some((a) => a.container === container && a.version === version && a.arch === d.arch)) {
    return [`no build for ${d.arch}`, "warn"];
  }
  if (f && (f.failed_versions || []).includes(version)) {
    return [f.version ? `failed, went back to ${f.version}` : "failed, undone", "bad"];
  }
  if ((d.desired || {})[container] !== version) return ["not asked for", ""];
  if (f && f.error && (f.state === "error" || f.state === "waiting")) return [f.error, "warn"];
  return ["waiting for the device", "warn"];
}

function renderRollout() {
  const seen = new Set(releases.map((a) => `${a.container}\u0000${a.version}`));
  options(rollout.release, seen.size
    ? [...seen].reverse().map((k) => [k, k.replace("\u0000", " ")]) : [["", "none uploaded yet"]]);
  const groups = [...new Set(fleet.devices.filter((d) => d.claimed).map((d) => d.group))].sort();
  options(rollout.group, [["", "all devices"], ...groups.map((g) => [g, `group ${g}`])]);
  $("groups").replaceChildren(...groups.map((g) => { const o = el("option"); o.value = g; return o; }));

  const { container, version } = picked();
  const devices = shown();
  for (const id of ticked) if (!devices.some((d) => d.id === id)) ticked.delete(id);
  const body = $("rollout-devices");
  body.replaceChildren();
  for (const d of devices) {
    const tick = el("input");
    tick.type = "checkbox";
    tick.checked = ticked.has(d.id);
    tick.disabled = !isAdmin();
    tick.setAttribute("aria-label", `Tick ${d.name}`);
    tick.addEventListener("change", () => {
      if (tick.checked) ticked.add(d.id); else ticked.delete(d.id);
      renderRollout();
    });
    const first = el("td");
    first.append(tick);
    const tr = el("tr");
    tr.append(first, el("td", d.name), el("td", d.group), el("td", d.arch));
    const item = container && inventory(d.status, d.desired).find((i) => i.name === container);
    const [text, cls] = version ? progress(d, container, version) : ["—", ""];
    const how = el("td");
    how.append(cls ? el("span", text, `badge ${cls}`) : text);
    tr.append(el("td", item && (item.state || item.fleet) ? versionText(item) : "—"), how);
    const last = el("td");
    const own = (kind, target) => fleet.assignments.some(
      (a) => a.kind === kind && a.target === target && a.container === container);
    if (version && own("device", d.id) && own("group", d.group)) {
      last.append(el("span", "own version ", "dim"));
      if (isAdmin()) {
        const b = el("button", "Follow the group", "link");
        b.type = "button";
        b.addEventListener("click", () => act(
          () => api("POST", "/api/v1/admin/unassign", { container, device: d.id }),
          `${d.name} follows its group's ${container} again`));
        last.append(b);
      }
    }
    tr.append(last);
    body.append(tr);
  }
  $("no-rollout").hidden = devices.length > 0;
  $("tick-all").checked = devices.length > 0 && devices.every((d) => ticked.has(d.id));
  $("tick-all").disabled = !isAdmin();
  const group = rollout.group.value;
  $("to-group").disabled = !version || !group;
  $("to-group").textContent = group ? `Roll out to group ${group}` : "Roll out to the group";
  $("to-ticked").disabled = !version || !ticked.size;
  $("to-ticked").textContent = `Roll out to ${ticked.size} ticked`;
  $("move").disabled = !ticked.size;
}

rollout.addEventListener("submit", (ev) => ev.preventDefault());
rollout.release.addEventListener("change", renderRollout);
rollout.group.addEventListener("change", renderRollout);
$("tick-all").addEventListener("change", (ev) => {
  for (const d of shown()) if (ev.target.checked) ticked.add(d.id); else ticked.delete(d.id);
  renderRollout();
});
$("to-group").addEventListener("click", () => {
  const { container, version } = picked();
  const group = rollout.group.value;
  if (!window.confirm(`Roll out ${container} ${version} to group ${group}?\n\n`
    + "Every device in it gets it, also ones that join later; one without the container "
    + "installs it. Devices with their own version keep that.")) return;
  act(() => api("POST", "/api/v1/admin/assign", { container, version, group }),
    `${container} ${version} is on its way to group ${group}`);
});
$("to-ticked").addEventListener("click", () => {
  const { container, version } = picked();
  const devices = [...ticked];
  const names = fleet.devices.filter((d) => ticked.has(d.id)).map((d) => d.name).join(", ");
  if (!window.confirm(`Roll out ${container} ${version} to ${names}?\n\n`
    + `From then on they follow their own version of ${container}, not their group's.`)) return;
  act(() => api("POST", "/api/v1/admin/assign", { container, version, devices }),
    `${container} ${version} is on its way to ${names}`);
});
$("move").addEventListener("click", () => {
  const group = rollout.target.value.trim();
  if (!group) { show("Type the group's name first", true); return; }
  if (!window.confirm(`Move ${ticked.size} device(s) to group ${group}?\n\n`
    + "They get the versions assigned to that group.")) return;
  act(async () => {
    for (const id of [...ticked]) {
      await api("PUT", `/api/v1/admin/devices/${encodeURIComponent(id)}/group`, { group });
      ticked.delete(id);
    }
    rollout.target.value = "";
  }, `Moved to group ${group}`);
});

function renderCommands(commands) {
  const body = $("commands");
  body.replaceChildren();
  const names = new Map(fleet.devices.map((d) => [d.id, d.name]));
  for (const c of commands) {
    const tr = el("tr");
    tr.append(el("td", new Date(c.created * 1000).toLocaleString()), el("td", c.created_by),
      el("td", names.get(c.device_id) || c.device_id),
      el("td", `${WHAT[c.action]} ${c.container}`.trim()), el("td", commandResult(c)));
    body.append(tr);
  }
  $("no-commands").hidden = commands.length > 0;
}

function renderAssignments(assignments) {
  const body = $("assignments");
  body.replaceChildren();
  for (const a of assignments) {
    const tr = el("tr");
    const device = a.kind === "device" && fleet.devices.find((d) => d.id === a.target);
    tr.append(el("td", `${a.kind} ${device ? device.name : a.target}`), el("td", a.container),
      el("td", a.version || "removed"));
    const td = el("td");
    tr.append(td);
    body.append(tr);
    if (!isAdmin()) continue;
    const b = el("button", "Unassign", "link");
    b.type = "button";
    b.addEventListener("click", () => act(
      () => api("POST", "/api/v1/admin/unassign",
        { container: a.container, [a.kind]: a.target }),
      `${a.container} no longer assigned to ${a.kind} ${a.target}`));
    td.append(b);
  }
}

function isAdmin() { return sessionStorage.getItem(ROLE) === "admin"; }

function renderUsers(users) {
  const body = $("users");
  body.replaceChildren();
  const me = sessionStorage.getItem(USER);
  for (const u of users) {
    const tr = el("tr");
    const role = el("td", u.role);
    if (u.must_change) role.append(" ", el("span", "new password due", "badge warn"));
    tr.append(el("td", u.name), role);
    const td = el("td");
    const reset = el("button", "Reset password", "link");
    reset.type = "button";
    reset.addEventListener("click", () => {
      const pw = window.prompt(`A temporary password for ${u.name} (8+ characters); they choose their own at the next login:`);
      if (!pw) return;
      act(() => api("PUT", `/api/v1/admin/users/${encodeURIComponent(u.name)}/password`, { password: pw }),
        `${u.name}'s password reset`);
    });
    td.append(reset);
    if (u.name !== me) {
      const rm = el("button", "Remove", "link");
      rm.type = "button";
      rm.addEventListener("click", () => {
        if (!window.confirm(`Remove ${u.name}?`)) return;
        act(() => api("DELETE", `/api/v1/admin/users/${encodeURIComponent(u.name)}`), `${u.name} removed`);
      });
      td.append(rm);
    }
    tr.append(td);
    body.append(tr);
  }
}

async function refresh() {
  const admin = isAdmin();
  const [d, a, s, c, u] = await Promise.all([
    api("GET", "/api/v1/admin/devices"),
    api("GET", "/api/v1/admin/artifacts"),
    api("GET", "/api/v1/admin/assignments"),
    api("GET", "/api/v1/admin/commands"),
    admin ? api("GET", "/api/v1/admin/users") : Promise.resolve({ users: [] }),
  ]);
  releases = a.artifacts;
  fleet = { devices: d.devices, assignments: s.assignments };
  // Not under someone's open version list: the next round draws it.
  if (!document.activeElement || !document.activeElement.closest(".details select")) {
    renderDevices(d.devices);
  }
  if (!document.activeElement || !document.activeElement.closest("#rollout select")) {
    renderRollout();
  }
  renderCommands(c.commands);
  renderAssignments(s.assignments);
  if (admin) renderUsers(u.users);
}

async function act(fn, done) {
  try {
    await fn();
    show(typeof done === "function" ? done() : done);
    await refresh();
  } catch (e) {
    if (e.message !== "logged out") show(e.message, true);
  }
}

const TABS = ["devices", "rollout", "activity", "users"];
let tab = TABS.includes(location.hash.slice(1)) ? location.hash.slice(1) : "devices";
for (const b of document.querySelectorAll("#tabs button")) {
  b.addEventListener("click", () => {
    tab = b.dataset.tab;
    history.replaceState(null, "", `#${tab}`);
    show("");
    enter(sessionStorage.getItem(USER) || "admin");
  });
}

function enter(user, mustChange = false) {
  $("login-view").hidden = true;
  $("app-view").hidden = false;
  $("who").hidden = false;
  const role = sessionStorage.getItem(ROLE) || "admin";
  $("user").textContent = `${user} (${role})`;
  if (tab === "users" && role !== "admin") tab = "devices";
  // A default or reset password: only the change until it's done.
  for (const e of document.querySelectorAll("#app-view > :not(#password), #app-view .admin-only")) {
    e.hidden = mustChange || (e.classList.contains("admin-only") && role !== "admin")
      || (!!e.dataset.view && e.dataset.view !== tab);
  }
  for (const b of document.querySelectorAll("#tabs button")) {
    b.setAttribute("aria-current", String(b.dataset.tab === tab));
  }
  $("password").hidden = !mustChange;
  $("must-change").hidden = !mustChange;
  $("hide-password").hidden = mustChange;
  $("show-password").hidden = mustChange;
  if (!mustChange) {
    refresh().catch((e) => { if (e.message !== "logged out") show(e.message, true); });
  }
}

function logout(text = "") {
  sessionStorage.removeItem(TOKEN);
  sessionStorage.removeItem(USER);
  sessionStorage.removeItem(ROLE);
  $("app-view").hidden = true;
  $("who").hidden = true;
  $("login-view").hidden = false;
  show(text, !!text);
}

$("login").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  try {
    const r = await api("POST", "/api/v1/admin/login",
      { user: f.user.value, password: f.password.value });
    sessionStorage.setItem(TOKEN, r.token);
    sessionStorage.setItem(USER, f.user.value);
    sessionStorage.setItem(ROLE, r.role || "admin");
    f.password.value = "";
    show("");
    enter(f.user.value, !!r.must_change);
  } catch (e) {
    show(e.message, true);
  }
});

$("claim").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const f = ev.target;
  act(async () => {
    const d = await api("POST", "/api/v1/admin/claim",
      { code: f.code.value, group: f.group.value });
    f.code.value = "";
    return d;
  }, `Claimed into group ${f.group.value}`);
});

$("upload").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const button = f.querySelector("button");
  const file = f.file.files[0];
  let name = file.name;
  button.disabled = true;
  show(`Uploading ${name} …`);
  act(async () => {
    try {
      const r = await readRelease(file);
      name = `${r.fields.container} ${r.fields.version} (${r.fields.arch})`;
      await api("PUT", "/api/v1/admin/artifacts", r.body, {
        "X-Aember-Manifest": r.header.manifest, "X-Aember-Signature": r.header.signature,
      });
      f.reset();
    } finally { button.disabled = false; }
  }, () => `${name} uploaded: pick the devices below`);
});

$("password").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const f = ev.target;
  if (f.password.value !== f.again.value) { show("The passwords differ", true); return; }
  act(async () => {
    const r = await api("PUT", "/api/v1/admin/password", { password: f.password.value });
    if (r.token) sessionStorage.setItem(TOKEN, r.token);  // the old one ended
    f.reset();
    enter(sessionStorage.getItem(USER) || "admin", false);
  }, "Password changed");
});

$("show-password").addEventListener("click", () => { $("password").hidden = false; });
$("hide-password").addEventListener("click", () => { $("password").hidden = true; });
$("logout").addEventListener("click", () => logout());
$("refresh").addEventListener("click", () => act(async () => {}, ""));

$("add-user").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const name = f.name.value;
  act(async () => {
    await api("POST", "/api/v1/admin/users",
      { name, role: f.role.value, password: f.password.value });
    f.reset();
  }, `${name} added: they choose their own password at the first login`);
});

if (token()) enter(sessionStorage.getItem(USER) || "admin"); else logout();
setInterval(() => { if (token() && document.visibilityState === "visible") refresh().catch(() => {}); }, 10000);
