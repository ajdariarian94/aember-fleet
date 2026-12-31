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

async function api(method, path, body) {
  const headers = {};
  if (token()) headers.Authorization = "Bearer " + token();
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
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
function inventory(status) {
  const fleet = new Map(((status && status.containers) || []).map((c) => [c.name, c]));
  const items = ((status && status.services) || []).map((s) => {
    const f = fleet.get(s.name);
    fleet.delete(s.name);
    return { name: s.name, type: s.type, state: s.state, fleet: f };
  });
  // Assigned, but not running there (e.g. not on this device).
  for (const f of fleet.values()) items.push({ name: f.name, type: "container", state: "", fleet: f });
  return items;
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

function detailsRow(d) {
  const tr = el("tr", null, "details");
  const td = el("td");
  td.colSpan = 8;
  tr.append(td);
  const items = inventory(d.status);
  if (!d.status || !d.status.services) {
    td.append(el("p", d.status
      ? "This device's fleet agent is too old to report its services."
      : "Nothing reported yet: a device reports once it is claimed.", "hint"));
    if (!items.length) return tr;
  }
  const table = el("table");
  const head = el("tr");
  for (const h of ["Name", "Type", "State", "Version", "Last update"]) head.append(el("th", h));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  for (const item of items) {
    const row = el("tr");
    const state = el("td");
    state.append(stateBadge(item.state));
    const f = item.fleet;
    row.append(el("td", item.name), el("td", item.type === "process" ? "service" : "container"),
      state, el("td", versionText(item)),
      el("td", f ? [f.state, f.error].filter(Boolean).join(": ") : "—"));
    body.append(row);
  }
  table.append(thead, body);
  td.append(table);
  return tr;
}

const opened = new Set();  // device ids whose details are open (kept on refresh)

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

function renderReleases(artifacts) {
  const select = document.querySelector("#assign select[name=release]");
  const keep = select.value;
  select.replaceChildren();
  const seen = new Set();
  for (const a of artifacts) {
    const key = `${a.container}\u0000${a.version}`;
    if (seen.has(key)) continue;  // one entry per version (all arches)
    seen.add(key);
    const o = el("option", `${a.container} ${a.version}`);
    o.value = key;
    select.append(o);
  }
  if (!seen.size) select.append(el("option", "none uploaded yet"));
  if (seen.has(keep)) select.value = keep;
}

function renderAssignments(assignments) {
  const body = $("assignments");
  body.replaceChildren();
  for (const a of assignments) {
    const tr = el("tr");
    tr.append(el("td", `${a.kind} ${a.target}`), el("td", a.container), el("td", a.version));
    const td = el("td");
    tr.append(td);
    body.append(tr);
    if (!isAdmin()) continue;
    const b = el("button", "Remove", "link");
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
  const [d, a, s, u] = await Promise.all([
    api("GET", "/api/v1/admin/devices"),
    api("GET", "/api/v1/admin/artifacts"),
    api("GET", "/api/v1/admin/assignments"),
    admin ? api("GET", "/api/v1/admin/users") : Promise.resolve({ users: [] }),
  ]);
  renderDevices(d.devices);
  renderReleases(a.artifacts);
  renderAssignments(s.assignments);
  if (admin) renderUsers(u.users);
}

async function act(fn, done) {
  try {
    await fn();
    show(done);
    await refresh();
  } catch (e) {
    if (e.message !== "logged out") show(e.message, true);
  }
}

function enter(user, mustChange = false) {
  $("login-view").hidden = true;
  $("app-view").hidden = false;
  $("who").hidden = false;
  const role = sessionStorage.getItem(ROLE) || "admin";
  $("user").textContent = `${user} (${role})`;
  // A default or reset password: only the change until it's done.
  for (const e of document.querySelectorAll("#app-view > :not(#password)")) {
    e.hidden = mustChange || (e.classList.contains("admin-only") && role !== "admin");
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

$("assign").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const [container, version] = f.release.value.split("\u0000");
  if (!version) { show("Upload a release first (aember-fleet upload)", true); return; }
  act(() => api("POST", "/api/v1/admin/assign",
    { container, version, [f.kind.value]: f.target.value }),
  `${container} ${version} assigned to ${f.kind.value} ${f.target.value}`);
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
