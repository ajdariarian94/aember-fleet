// The admin page: everything through the server's API with the session
// token of /api/v1/admin/login (kept in sessionStorage: gone with the tab).
// Text from devices is untrusted: it only ever goes into textContent.
"use strict";

const $ = (id) => document.getElementById(id);
const TOKEN = "aember-fleet-token";
const USER = "aember-fleet-user";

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
  const items = (status && Array.isArray(status.containers)) ? status.containers : [];
  if (status && status.system && status.system.version) {
    items.push({ name: "system", version: status.system.version, state: status.system.state });
  }
  return items.map((c) => `${c.name} ${c.version ?? "?"}${c.state ? ` (${c.state})` : ""}`)
    .join(", ") || "—";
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
    }
    tr.append(state, el("td", d.group || "—"), el("td", d.arch), el("td", ago(d.last_seen)));
    tr.append(el("td", running(d.status)));
    const wanted = Object.entries(d.desired || {}).map(([c, v]) => `${c} ${v}`).join(", ");
    tr.append(el("td", wanted || "—"));
    body.append(tr);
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
    const b = el("button", "Remove", "link");
    b.type = "button";
    b.addEventListener("click", () => act(
      () => api("POST", "/api/v1/admin/unassign",
        { container: a.container, [a.kind]: a.target }),
      `${a.container} no longer assigned to ${a.kind} ${a.target}`));
    td.append(b);
    tr.append(td);
    body.append(tr);
  }
}

async function refresh() {
  const [d, a, s] = await Promise.all([
    api("GET", "/api/v1/admin/devices"),
    api("GET", "/api/v1/admin/artifacts"),
    api("GET", "/api/v1/admin/assignments"),
  ]);
  renderDevices(d.devices);
  renderReleases(a.artifacts);
  renderAssignments(s.assignments);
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

function enter(user) {
  $("login-view").hidden = true;
  $("app-view").hidden = false;
  $("who").hidden = false;
  $("user").textContent = user;
  refresh().catch((e) => { if (e.message !== "logged out") show(e.message, true); });
}

function logout(text = "") {
  sessionStorage.removeItem(TOKEN);
  sessionStorage.removeItem(USER);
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
    f.password.value = "";
    show(r.default_password ? "This is the default password: change it (top right)." : "");
    enter(f.user.value);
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
    await api("PUT", "/api/v1/admin/password", { password: f.password.value });
    f.reset();
    f.hidden = true;
  }, "Password changed");
});

$("show-password").addEventListener("click", () => { $("password").hidden = false; });
$("hide-password").addEventListener("click", () => { $("password").hidden = true; });
$("logout").addEventListener("click", () => logout());
$("refresh").addEventListener("click", () => act(async () => {}, ""));

if (token()) enter(sessionStorage.getItem(USER) || "admin"); else logout();
setInterval(() => { if (token() && document.visibilityState === "visible") refresh().catch(() => {}); }, 10000);
