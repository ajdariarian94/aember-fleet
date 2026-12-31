#include <algorithm>
#include <cstdio>
#include <filesystem>
#include <format>
#include <fstream>
#include <iostream>

#include <fcntl.h>
#include <unistd.h>

#include <aember-fleet/updater.h>

namespace aember::fleet {

namespace fs = std::filesystem;

namespace {

/// @p j[@p key] as a whole number in [@p lo, @p hi] (clamped), @p fallback
/// when it is missing or not a number. Doubles are clamped before the
/// conversion: an out-of-range one doesn't fit an int.
int Number(const nlohmann::json& j, const char* key, int fallback, int lo,
           int hi) {
  if (!j.is_object() || !j.contains(key) || !j[key].is_number())
    return fallback;
  const auto v = j[key].get<double>();
  if (v != v) return fallback;  // NaN can't come from JSON, but still
  return static_cast<int>(std::clamp(v, double(lo), double(hi)));
}

/// @p j[@p key] if it is a string, else "".
std::string Text(const nlohmann::json& j, const char* key) {
  if (!j.is_object() || !j.contains(key) || !j[key].is_string()) return {};
  return j[key].get<std::string>();
}

/// The names in a containers.json. Entries that aren't what aember writes
/// are skipped, not fatal.
std::set<std::string> ReadNames(const std::string& path) {
  std::set<std::string> names;
  std::ifstream in{path};
  const auto j = nlohmann::json::parse(in, nullptr, false);
  if (!j.is_object() || !j.contains("containers") ||
      !j["containers"].is_array()) {
    return names;
  }
  for (const auto& c : j["containers"]) {
    const auto name = Text(c, "name");
    if (!name.empty() && name.find('/') == std::string::npos &&
        name.front() != '.') {
      names.insert(name);
    }
  }
  return names;
}

}  // namespace

bool ValidContainerName(std::string_view name) {
  const auto lower_or_digit = [](char c) {
    return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9');
  };
  return !name.empty() && name.size() <= 64 && lower_or_digit(name.front()) &&
         std::ranges::all_of(name,
                             [&](char c) {
                               return lower_or_digit(c) || c == '.' ||
                                      c == '_' || c == '-';
                             }) &&
         !name.ends_with(".prev") && !name.ends_with(".new") &&
         name != "containers" && name != "packages" && name != "system";
}

std::expected<AgentConfig, std::string> ParseAgentConfig(
    const nlohmann::json& j) {
  if (!j.is_object()) return std::unexpected("not a JSON object");
  AgentConfig config;
  const auto key = ParsePublicKey(Text(j, "release_public_key"));
  if (!key) return std::unexpected(key.error());
  config.release_key = *key;
  config.arch = Text(j, "arch");
  if (config.arch.empty()) return std::unexpected("'arch' is missing");
  config.health_seconds = Number(j, "health_seconds", 20, 1, 3600);
  if (const auto it = j.find("allowed_containers"); it != j.end()) {
    // Not what it should be: an error, not "anything goes".
    if (!it->is_array() || !std::ranges::all_of(*it, [](const auto& n) {
          return n.is_string();
        })) {
      return std::unexpected("'allowed_containers' must be a list of names");
    }
    config.allowed = it->get<std::set<std::string>>();
  }
  return config;
}

std::expected<Desired, std::string> ParseDesired(const nlohmann::json& j) {
  Desired d;
  try {
    d.poll_interval = Number(j, "poll_interval", 60, 5, 86400);
    const auto entry = [](const nlohmann::json& c) {
      return DesiredContainer{c.at("name").get<std::string>(),
                              c.at("version").get<std::string>(),
                              c.at("artifact").get<std::string>(),
                              c.at("manifest").get<std::string>(),
                              c.at("signature").get<std::string>()};
    };
    for (const auto& c : j.at("containers")) d.containers.push_back(entry(c));
    if (const auto it = j.find("system"); it != j.end() && !it->is_null()) {
      d.system = entry(*it);
    }
    if (const auto it = j.find("remove"); it != j.end()) {
      d.remove = it->get<std::vector<std::string>>();
    }
    if (const auto it = j.find("commands"); it != j.end()) {
      for (const auto& c : *it) {
        d.commands.push_back({c.at("id").get<std::string>(),
                              c.at("action").get<std::string>(),
                              c.value("container", "")});
      }
    }
  } catch (const nlohmann::json::exception& e) {
    return std::unexpected(std::format("desired state: {}", e.what()));
  }
  return d;
}

Updater::Updater(AgentConfig config, FleetApi& fleet, ContainerControl& control,
                 Sleep sleep, SystemControl* system)
    : config_(std::move(config)),
      fleet_(fleet),
      control_(control),
      sleep_(std::move(sleep)),
      system_(system) {
  LoadState();
}

void Updater::LoadContainers() {
  board_ = ReadNames(config_.containers_json);
  added_ =
      ReadNames(config_.host_root + "/var/lib/aember/containers.json");
  // In both: the image brings it now, and containerd counts it there.
  std::erase_if(added_, [&](const auto& n) { return board_.contains(n); });
}

std::string Updater::InstalledDir(const std::string& name) const {
  return config_.host_root + "/var/lib/aember/" + name;
}

std::string Updater::InboxPackage(const std::string& name) const {
  return config_.host_root + "/var/lib/aember/packages/" + name + ".aember";
}

void Updater::LoadState() {
  std::ifstream in{config_.state_file};
  const auto j = nlohmann::json::parse(in, nullptr, false);
  if (!j.is_object() || !j.contains("containers")) return;
  for (const auto& [name, e] : j["containers"].items()) {
    // A broken entry (a power cut, a hand edit) is skipped, not fatal.
    if (!e.is_object()) continue;
    Entry entry;
    entry.version = Text(e, "version");
    if (e.contains("failed") && e["failed"].is_array()) {
      for (const auto& f : e["failed"]) {
        if (f.is_string()) entry.failed.insert(f.get<std::string>());
      }
    }
    entry.pending = Text(e, "pending");
    entry.adding = e.contains("adding") && e["adding"] == true;
    if (e.contains("interrupted") && e["interrupted"].is_object()) {
      for (const auto& [v, n] : e["interrupted"].items()) {
        if (n.is_number_integer())
          entry.interrupted[v] =
              Number(e["interrupted"], v.c_str(), 0, 0, 1000);
      }
    }
    entries_[name] = entry;
  }
  if (j.contains("commands") && j["commands"].is_object()) {
    for (const auto& [id, error] : j["commands"].items()) {
      commands_[id] = error.is_string() ? error.get<std::string>() : "";
    }
  }
}

std::string Updater::RunCommands(const std::vector<Command>& commands) {
  // The server lists a command until it has our report about it.
  std::erase_if(commands_, [&](const auto& done) {
    return std::ranges::none_of(
        commands, [&](const Command& c) { return c.id == done.first; });
  });
  std::string shutdown;
  for (const auto& c : commands) {
    if (commands_.contains(c.id)) continue;
    commands_[c.id] = "interrupted: the device stopped while doing it";
    SaveState();
    std::cerr << "aember-fleet-agent: command " << c.action << " "
              << c.container << '\n';
    if (c.action == "reboot" || c.action == "poweroff") {
      if (shutdown != "poweroff") shutdown = c.action;
      commands_[c.id].clear();
    } else {
      const auto r = RunCommand(c);
      commands_[c.id] = r ? std::string{} : r.error();
    }
    SaveState();
  }
  return shutdown;
}

std::expected<void, std::string> Updater::RunCommand(const Command& c) {
  if (c.action != "start" && c.action != "stop" && c.action != "restart") {
    return std::unexpected("this device's agent doesn't know '" + c.action +
                           "'");
  }
  if (c.container == "aember-auth" || c.container == "aember-fleet-agent") {
    return std::unexpected("the device would be lost to the fleet");
  }
  if (!board_.contains(c.container) && !added_.contains(c.container)) {
    return std::unexpected("no such container on this device");
  }
  std::expected<void, std::string> r;
  for (int i = 0; i < 10; ++i) {  // containerd may be starting it just now
    if (i > 0 && !sleep_(std::chrono::seconds{1})) break;
    r = c.action == "restart"
            ? control_.Restart(c.container)
            : control_.SetDisabled(c.container, c.action == "stop");
    if (r || r.error().find("starting") == std::string::npos) break;
  }
  return r;
}

nlohmann::json RunningServices(const nlohmann::json& status) {
  std::map<std::string, nlohmann::json> by_name;
  if (status.is_object() && status.contains("services") &&
      status["services"].is_array()) {
    for (const auto& s : status["services"]) {
      const auto name = Text(s, "name");
      if (name.empty() || name.size() > kMaxText) continue;
      if (by_name.size() >= kMaxServices) break;
      const bool container = Text(s, "type") == "container";
      const auto state = Text(s, "state");
      by_name[name] = {{"name", name},
                       {"type", container ? "container" : "process"},
                       {"state", state.size() > kMaxText ? "" : state}};
    }
  }
  auto list = nlohmann::json::array();
  for (auto& [name, s] : by_name) list.push_back(std::move(s));
  return list;
}

void SyncDir(const std::string& dir) {
  const int fd = ::open(dir.empty() ? "." : dir.c_str(),
                        O_RDONLY | O_DIRECTORY | O_CLOEXEC);
  if (fd < 0) return;
  ::fsync(fd);
  ::close(fd);
}

void Updater::DurableRename(const std::string& from, const std::string& to,
                            std::error_code& ec) const {
  fs::rename(from, to, ec);
  if (!ec && sync_dir) sync_dir(fs::path{to}.parent_path().string());
}

void Updater::SaveState() const {
  nlohmann::json j{{"containers", nlohmann::json::object()}};
  for (const auto& [name, e] : entries_) {
    auto& c = j["containers"][name];
    c = {{"version", e.version}, {"failed", e.failed}};
    if (!e.pending.empty()) c["pending"] = e.pending;
    if (e.adding) c["adding"] = true;
    if (!e.interrupted.empty()) c["interrupted"] = e.interrupted;
  }
  if (!commands_.empty()) j["commands"] = commands_;
  std::error_code ec;
  fs::create_directories(fs::path{config_.state_file}.parent_path(), ec);
  const std::string tmp = config_.state_file + ".tmp";
  {
    std::ofstream out{tmp};
    out << j.dump(2) << '\n';
    out.flush();
  }
  // The pending update must be on disk before the container is stopped:
  // the file's contents, then (DurableRename) its new name.
  if (FILE* f = std::fopen(tmp.c_str(), "r+")) {
    ::fsync(::fileno(f));
    std::fclose(f);
  }
  DurableRename(tmp, config_.state_file, ec);
}

bool Updater::Recover() {
  // (A swap cut off by a power loss is containerd's to repair: it recovers
  // its package directories at its start.)
  // An update cut short (power loss, agent stopped): its image never proved
  // itself. Counted first (and saved), so a recovery cut short counts too.
  bool all = true;
  for (auto& [name, e] : entries_) {
    if (e.pending.empty()) continue;
    const std::string version = e.pending;
    if (!counted_) {
      const int n = ++e.interrupted[version];
      if (n >= kMaxInterrupts) e.failed.insert(version);
      SaveState();
      std::cerr << "aember-fleet-agent: " << name << " " << version
                << ": update was interrupted (" << n << "), rolling back\n";
    }
    std::error_code ec;
    // The package may still wait in the inbox (cut off before the
    // install): it must not be installed by containerd's next start.
    fs::remove(InboxPackage(name), ec);
    if (e.adding && !board_.contains(name)) {
      if (!Undo(name)) {
        all = false;  // still pending: the next round tries again
        continue;
      }
    } else if ((board_.contains(name) || added_.contains(name)) &&
               fs::exists(InstalledDir(name) + ".prev", ec)) {
      RollBack(name);
    }
    e.pending.clear();
    e.adding = false;
    SaveState();
  }
  counted_ = true;
  return all;
}

bool Updater::Undo(const std::string& name) {
  std::string error;
  for (int i = 0; i < 10; ++i) {
    if (i > 0 && !sleep_(std::chrono::seconds{1})) return false;
    if (auto r = control_.Remove(name); r) {
      added_.erase(name);
      return true;
    } else {
      error = r.error();
    }
  }
  std::cerr << "aember-fleet-agent: " << name << ": remove: " << error << '\n';
  return false;
}

void Updater::RemoveContainer(const std::string& name) {
  // Nothing of it here (removed before), and nothing to say about it.
  if (!board_.contains(name) && !added_.contains(name) &&
      !entries_.contains(name)) {
    return;
  }
  auto& e = entries_[name];
  if (!ValidContainerName(name)) {
    e.state = "error";
    e.error = "not a container name";
    return;
  }
  if (board_.contains(name)) {
    e.state = "error";
    e.error = "it is part of the system image: it can't be removed";
    return;
  }
  if (auto r = control_.Remove(name); !r) {
    e.state = "error";
    e.error = "remove: " + r.error();
    return;
  }
  std::cerr << "aember-fleet-agent: " << name << " removed\n";
  added_.erase(name);
  entries_.erase(name);  // also its failed versions: a new start
  SaveState();
}

nlohmann::json Updater::Status() const {
  auto list = nlohmann::json::array();
  for (const auto& [name, e] : entries_) {
    nlohmann::json c{
        {"name", name}, {"version", e.version}, {"state", e.state}};
    if (!e.error.empty()) c["error"] = e.error;
    if (!e.failed.empty()) c["failed_versions"] = e.failed;
    list.push_back(std::move(c));
  }
  nlohmann::json out{{"containers", std::move(list)}};
  if (!system_status_.is_null()) out["system"] = system_status_;
  if (!services_.is_null()) out["services"] = services_;
  for (const auto& [id, error] : commands_) {
    out["commands"].push_back({{"id", id}, {"error", error}});
  }
  return out;
}

void Updater::LoadServices() {
  // PID 1 rewrites the file in place: a read may find it half-written, then
  // the last good one stands.
  std::ifstream in{config_.status_file};
  const auto status = nlohmann::json::parse(in, nullptr, false);
  if (status.is_object() && status.contains("services")) {
    services_ = RunningServices(status);
    for (auto& s : services_) {
      if (s["type"] == "container" &&
          added_.contains(s["name"].get<std::string>())) {
        s["added"] = true;  // it can be removed
      }
    }
  }
}

int Updater::RunOnce() {
  LoadContainers();
  if (!recovered_) recovered_ = Recover();
  auto desired = fleet_.GetDesired();
  if (!desired) {
    std::cerr << "aember-fleet-agent: " << desired.error() << '\n';
    return 15;  // aember-auth may still be enrolling: ask again soon
  }
  // First: an update may take minutes.
  const std::string shutdown = RunCommands(desired->commands);
  for (const auto& name : desired->remove) RemoveContainer(name);
  for (const auto& want : desired->containers) Update(want);
  bool reboot = false;
  if (desired->system) {
    if (system_ == nullptr) {
      system_status_ = {{"state", "error"},
                        {"error",
                         "this device has no aember-updated (no A/B slots)"}};
    } else {
      reboot = UpdateSystem(*desired->system);
    }
  } else {
    system_status_ = nullptr;
  }
  SaveState();
  LoadServices();  // after the updates: what runs now
  if (auto r = fleet_.Report(Status()); !r) {
    std::cerr << "aember-fleet-agent: report: " << r.error() << '\n';
  }
  if (!shutdown.empty()) {
    std::cerr << "aember-fleet-agent: " << shutdown << '\n';
    if (auto r = control_.Shutdown(shutdown == "poweroff"); !r) {
      std::cerr << "aember-fleet-agent: " << shutdown << ": " << r.error()
                << '\n';
      for (const auto& c : desired->commands) {
        if (c.action == shutdown) commands_[c.id] = r.error();
      }
      SaveState();
      std::ignore = fleet_.Report(Status());
    }
  } else if (reboot) {
    std::cerr << "aember-fleet-agent: rebooting into the new system\n";
    if (auto r = system_->Reboot(); !r) {
      std::cerr << "aember-fleet-agent: reboot: " << r.error() << '\n';
    }
  }
  return desired->poll_interval;
}

void Updater::Update(const DesiredContainer& want) {
  auto& e = entries_[want.name];
  e.error.clear();
  const auto fail = [&e](std::string state, std::string error) {
    e.state = std::move(state);
    e.error = std::move(error);
  };
  const bool adding =
      !board_.contains(want.name) && !added_.contains(want.name);
  if (adding) e.version.clear();  // gone since (e.g. another system image)
  if (!e.pending.empty()) {
    fail("error", "an interrupted install could not be undone yet");
    return;
  }
  if (e.version == want.version) {
    e.state = "current";
    return;
  }
  if (const auto state = adding ? std::string{}
                                : control_.State(want.name).value_or("");
      state == "disabled") {
    // Whether the new version stays up only shows while it runs.
    fail("waiting", "it is stopped: start it to update it");
    return;
  }
  if (e.failed.contains(want.version)) {
    fail("failed",
         std::format("version {} was rolled back before", want.version));
    return;
  }
  if (want.name == kSystemName) {
    fail("error", "the system is updated through aember-updated");
    return;
  }
  if (want.name == "aember-fleet-agent") {
    fail("error",
         "the agent doesn't update itself (stopping it would cut the update "
         "off)");
    return;
  }
  if (!ValidContainerName(want.name)) {
    fail("error", "not a container name");
    return;
  }
  if (adding && config_.allowed && !config_.allowed->contains(want.name)) {
    fail("error", "this device's fleet.json doesn't allow this container");
    return;
  }
  auto m = VerifyManifest(config_.release_key, want.manifest, want.signature);
  if (!m) {
    fail("error", m.error());
    return;
  }
  if (m->container != want.name || m->version != want.version ||
      m->arch != config_.arch) {
    fail("error",
         std::format(
             "manifest is for {} {} {}", m->container, m->version, m->arch));
    return;
  }
  std::cerr << "aember-fleet-agent: " << want.name << ": "
            << (adding              ? "new"
                : e.version.empty() ? "image"
                                    : e.version)
            << " -> "
            << want.version << '\n';
  e.adding = adding;
  if (auto r = Install(want, *m, e); !r) {
    fail("error", r.error());
    return;
  }
  switch (Check(want.name)) {
    case Health::kHealthy:
      e.version = want.version;
      e.pending.clear();
      e.adding = false;
      e.state = "updated";
      std::cerr << "aember-fleet-agent: " << want.name << " " << want.version
                << " runs\n";
      break;
    case Health::kUnhealthy:
      std::cerr << "aember-fleet-agent: " << want.name << " " << want.version
                << " didn't stay up: "
                << (adding ? "removing it again" : "rolling back") << "\n";
      e.failed.insert(want.version);
      e.state = "rolled-back";
      e.error = std::format("version {} didn't stay running{}",
                            want.version,
                            adding ? ": removed again" : "");
      if (adding && !Undo(want.name)) {
        recovered_ = false;  // still pending: the next round tries again
        break;
      }
      if (!adding) RollBack(want.name);
      e.pending.clear();
      e.adding = false;
      break;
    case Health::kInterrupted:
      // Stopping: the next agent rolls it back (still pending).
      fail("interrupted", "the agent was stopped during the health check");
      return;
  }
  SaveState();
}

void Updater::RollBack(const std::string& name) {
  if (auto r = control_.Rollback(name); !r) {
    std::cerr << "aember-fleet-agent: " << name << ": rollback: " << r.error()
              << '\n';
  }
}

bool Updater::UpdateSystem(const DesiredContainer& want) {
  std::string running;  // the version the device runs, once known
  const auto set = [&](std::string state, std::string error = {}) {
    system_status_ = {{"state", std::move(state)}, {"version", want.version}};
    if (!running.empty()) system_status_["running"] = running;
    if (!error.empty()) system_status_["error"] = std::move(error);
  };
  auto status = system_->Status();
  if (!status) {
    set("error", "aember-updated: " + status.error());
    return false;
  }
  const auto& st = *status;
  const auto text = [](const nlohmann::json& j, const char* key) {
    const auto it = j.find(key);
    return it != j.end() && it->is_string() ? it->get<std::string>()
                                            : std::string{};
  };
  if (st.contains("error")) {
    set("error", "aember-updated: " + text(st, "error"));
    return false;
  }
  running = st.contains("running") ? text(st["running"], "version") : "";
  const std::string booted = text(st, "booted");
  const auto trial = st.contains("trial") && st["trial"].is_object()
                         ? text(st["trial"], "slot")
                         : std::string{};
  const auto slot = [&](const std::string& name) -> nlohmann::json {
    if (st.contains("slots") && st["slots"].is_object() &&
        st["slots"].contains(name) && st["slots"][name].is_object()) {
      return st["slots"][name];
    }
    return nlohmann::json::object();
  };
  const std::string other = booted == "a" ? "b" : "a";

  if (running == want.version) {
    // aember-updated commits a healthy trial by itself.
    set(!trial.empty() && trial == booted ? "trial" : "current");
    return false;
  }
  if (text(slot(other), "version") == want.version &&
      text(slot(other), "state") == "bad") {
    set("failed",
        std::format("version {} was rolled back before", want.version));
    return false;
  }
  // Written already (the reboot didn't happen, e.g. a power loss): boot it.
  if (!trial.empty() && trial != booted &&
      text(slot(trial), "version") == want.version) {
    set("rebooting");
    return true;
  }
  const auto install = st.contains("install") ? st["install"] : nlohmann::json{};
  if (install.is_object() && text(install, "state") == "running") {
    set("installing");
    return false;
  }
  if (!trial.empty()) {
    set("error", "another system is on trial; waiting for it");
    return false;
  }

  auto m = VerifyManifest(config_.release_key, want.manifest, want.signature);
  if (!m) {
    set("error", m.error());
    return false;
  }
  if (m->container != kSystemName || m->version != want.version ||
      m->arch != config_.arch) {
    set("error",
        std::format(
            "manifest is for {} {} {}", m->container, m->version, m->arch));
    return false;
  }
  std::cerr << "aember-fleet-agent: system " << running << " -> "
            << want.version << '\n';
  const std::string device_path =
      config_.system_inbox + "/" + want.artifact + ".aember-os";
  const std::string path = config_.host_root + device_path;
  std::error_code ec;
  const auto cleanup = [&] { fs::remove(path, ec); };
  if (auto r = DownloadVerified(want, *m, path); !r) {
    set("error", r.error());
    return false;
  }
  if (auto r = system_->Install(device_path); !r) {
    cleanup();
    set("error", "install: " + r.error());
    return false;
  }
  // aember-updated checks the image's own signature and writes the slot.
  for (int i = 0; i < std::max(1, config_.system_install_seconds); ++i) {
    if (!sleep_(std::chrono::seconds{1})) {
      set("interrupted", "the agent was stopped while the slot was written");
      return false;  // the file stays; the next round sees the result
    }
    auto now = system_->Status();
    if (!now || !now->contains("install")) continue;
    const auto state = text((*now)["install"], "state");
    if (state == "running") continue;
    cleanup();
    if (state != "done") {
      set("error", "install: " + text((*now)["install"], "error"));
      return false;
    }
    set("rebooting");
    return true;
  }
  set("error", "writing the system image takes too long");
  return false;
}

std::expected<void, std::string> Updater::DownloadVerified(
    const DesiredContainer& want, const Manifest& m, const std::string& path) {
  const std::string part = path + ".part";
  std::error_code ec;
  fs::create_directories(fs::path{path}.parent_path(), ec);
  {
    std::ofstream out{part, std::ios::binary | std::ios::trunc};
    if (!out) return std::unexpected("cannot write " + part);
    Sha256Hasher sha;
    std::uint64_t got = 0;
    auto r = fleet_.Download(want.artifact, [&](std::string_view chunk) {
      got += chunk.size();
      if (got > m.size) return false;
      sha.Update(chunk);
      out.write(chunk.data(), static_cast<std::streamsize>(chunk.size()));
      return static_cast<bool>(out);
    });
    out.close();
    if (!r || got != m.size || sha.HexDigest() != m.sha256) {
      fs::remove(part, ec);
      return std::unexpected(
          !r ? "download: " + r.error()
             : std::string{"download doesn't match the manifest"});
    }
  }
  // The bytes on disk, then the name: nobody finds a half-written file.
  if (FILE* f = std::fopen(part.c_str(), "r+")) {
    ::fsync(::fileno(f));
    std::fclose(f);
  }
  DurableRename(part, path, ec);
  if (ec) {
    fs::remove(part, ec);
    return std::unexpected("cannot put the download into place");
  }
  return {};
}

std::expected<void, std::string> Updater::Install(const DesiredContainer& want,
                                                  const Manifest& m, Entry& e) {
  // containerd never finds a half-written package in its inbox.
  const std::string package = InboxPackage(want.name);
  if (auto r = DownloadVerified(want, m, package); !r) return r;
  std::error_code ec;
  // From here on a power loss leaves a pending update for Recover().
  e.pending = want.version;
  SaveState();
  // containerd stops the container, checks the package (its own signature
  // too), keeps the installed version as <name>.prev, starts the new one.
  // A failed install leaves the old version running.
  // One the device doesn't have is added (and gone again if that fails).
  if (auto r = e.adding ? control_.Add(want.name) : control_.Install(want.name);
      !r) {
    fs::remove(package, ec);
    e.pending.clear();
    e.adding = false;
    SaveState();
    return std::unexpected("install: " + r.error());
  }
  if (e.adding) added_.insert(want.name);
  return {};
}

Updater::Health Updater::Check(const std::string& name) {
  for (int i = 0; i < std::max(1, config_.health_seconds); ++i) {
    if (!sleep_(std::chrono::seconds{1})) return Health::kInterrupted;
    const auto state = control_.State(name);
    if (!state || *state != "running") return Health::kUnhealthy;
  }
  return Health::kHealthy;
}

}  // namespace aember::fleet
