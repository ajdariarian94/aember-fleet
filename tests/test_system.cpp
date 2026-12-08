// System updates through aember-updated (aember's A/B slots): the agent
// downloads the assigned system image, has aember-updated write it,
// reboots, and reports what the device runs; a fake aember-updated stands
// in for the slots (a "broken" version is rolled back at its boot).
#include <filesystem>
#include <format>
#include <fstream>

#include "check.h"
#include "world.h"

using namespace fleet_test;

namespace {

struct FakeUpdated final : SystemControl {
  std::string host;  ///< the agent's view of the device root
  std::string primary = "a";
  std::string booted = "a";
  std::string trial;
  std::map<std::string, std::pair<std::string, std::string>> slots{
      {"a", {"good", "1.0"}}, {"b", {"empty", ""}}};
  std::string install_state = "idle";
  std::string install_error;
  std::vector<std::string> calls;
  bool reachable = true;

  std::expected<nlohmann::json, std::string> Status() override {
    if (!reachable) return std::unexpected("cannot reach the socket");
    nlohmann::json j{{"primary", primary},
                     {"booted", booted},
                     {"running", {{"version", slots[booted].second}}},
                     {"install", {{"state", install_state}}}};
    j["trial"] = trial.empty() ? nlohmann::json(nullptr)
                               : nlohmann::json{{"slot", trial}};
    for (const auto& [n, s] : slots) {
      j["slots"][n] = {{"state", s.first}, {"version", s.second}};
    }
    if (!install_error.empty()) j["install"]["error"] = install_error;
    return j;
  }
  std::expected<void, std::string> Install(const std::string& path) override {
    calls.push_back("install " + path);
    const auto data = Read(host + path);
    if (data.empty()) return std::unexpected("no such file");
    if (data.starts_with("unsigned")) {
      install_state = "failed";
      install_error = "not signed";
      return {};
    }
    const std::string other = booted == "a" ? "b" : "a";
    slots[other] = {"ready", data.substr(data.find(' ') + 1)};
    trial = other;
    install_state = "done";
    return {};
  }
  std::expected<void, std::string> Reboot() override {
    calls.push_back("reboot");
    install_state = "idle";
    if (trial.empty()) return {};
    if (slots[trial].second.starts_with("broken")) {  // tries used up
      slots[trial].first = "bad";
      trial.clear();
      booted = primary;
      return {};
    }
    booted = trial;  // healthy: aember-updated commits it
    primary = trial;
    slots[trial].first = "good";
    trial.clear();
    return {};
  }
};

struct SystemWorld : World {
  FakeUpdated updated;
  SystemWorld() { updated.host = dir + "/host"; }

  /// Assign system @p version, its image holding "image <version>".
  void AssignSystem(const std::string& version, std::string data = "",
                    const std::string& name = std::string{kSystemName},
                    bool sign = true) {
    if (data.empty()) data = "image " + version;
    const auto m = std::format(
        R"({{"arch":"{}","container":"{}","sha256":"{}","size":{},"version":"{}"}})",
        kArch, name, Sha(data), data.size(), version);
    fleet.artifacts["os-" + version] = data;
    fleet.desired.system = DesiredContainer{
        std::string{kSystemName}, version, "os-" + version, m,
        sign ? key.Sign(m) : key.Sign(m + "x")};
  }

  nlohmann::json System() { return fleet.reports.back()["system"]; }
  std::string State() { return System()["state"].get<std::string>(); }
};

}  // namespace

int main() {
  {  // an update: download, install, reboot, then current
    SystemWorld w;
    Updater u{w.config, w.fleet, w.control, NoSleep, &w.updated};
    w.AssignSystem("2.0");
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"rebooting"});
    CHECK_EQ(w.System()["running"].get<std::string>(), std::string{"1.0"});
    CHECK(w.updated.calls ==
          (std::vector<std::string>{"install /var/lib/aember/system/os-2.0.aember-os",
                                    "reboot"}));
    // The download is gone once written.
    CHECK(fs::is_empty(w.dir + "/host/var/lib/aember/system"));
    CHECK_EQ(w.updated.booted, std::string{"b"});
    u.RunOnce();  // after the reboot
    CHECK_EQ(w.State(), std::string{"current"});
    CHECK_EQ(w.System()["running"].get<std::string>(), std::string{"2.0"});
    CHECK_EQ(w.fleet.downloads, 1);
    // Containers are reported as before.
    CHECK_EQ(w.fleet.reports.back()["containers"].size(), std::size_t{0});
  }
  {  // a broken system is rolled back by the device and not tried again
    SystemWorld w;
    Updater u{w.config, w.fleet, w.control, NoSleep, &w.updated};
    w.AssignSystem("broken-3");
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"rebooting"});
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"failed"});
    CHECK_EQ(w.System()["running"].get<std::string>(), std::string{"1.0"});
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"failed"});
    CHECK_EQ(w.fleet.downloads, 1);
    w.AssignSystem("4.0");  // a new version is tried
    u.RunOnce();
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"current"});
    CHECK_EQ(w.System()["running"].get<std::string>(), std::string{"4.0"});
  }
  {  // written, but the reboot never happened (power loss): just reboot
    SystemWorld w;
    w.updated.slots["b"] = {"ready", "2.0"};
    w.updated.trial = "b";
    Updater u{w.config, w.fleet, w.control, NoSleep, &w.updated};
    w.AssignSystem("2.0");
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"rebooting"});
    CHECK_EQ(w.fleet.downloads, 0);
    CHECK(w.updated.calls == (std::vector<std::string>{"reboot"}));
  }
  {  // on trial: wait for aember-updated's commit
    SystemWorld w;
    w.updated.slots["b"] = {"ready", "2.0"};
    w.updated.trial = "b";
    w.updated.booted = "b";
    Updater u{w.config, w.fleet, w.control, NoSleep, &w.updated};
    w.AssignSystem("2.0");
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"trial"});
    CHECK(w.updated.calls.empty());
  }
  {  // what is refused before anything is written
    SystemWorld w;
    Updater u{w.config, w.fleet, w.control, NoSleep, &w.updated};
    w.AssignSystem("2.0", "", std::string{kSystemName}, /*sign=*/false);
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"error"});
    w.AssignSystem("2.0", "", "echo");  // a container's manifest
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"error"});
    CHECK(w.System()["error"].get<std::string>().find("manifest is for echo") !=
          std::string::npos);
    w.AssignSystem("2.0", "unsigned 2.0");  // aember-updated refuses it
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"error"});
    CHECK(w.System()["error"].get<std::string>().find("not signed") !=
          std::string::npos);
    CHECK(std::ranges::count(w.updated.calls, std::string{"reboot"}) == 0);
    CHECK_EQ(w.updated.booted, std::string{"a"});
  }
  {  // a device without aember-updated says so; no system: no line
    SystemWorld w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.AssignSystem("2.0");
    u.RunOnce();
    CHECK_EQ(w.State(), std::string{"error"});
    w.fleet.desired.system.reset();
    u.RunOnce();
    CHECK(!w.fleet.reports.back().contains("system"));
    SystemWorld v;
    v.updated.reachable = false;
    Updater u2{v.config, v.fleet, v.control, NoSleep, &v.updated};
    v.AssignSystem("2.0");
    u2.RunOnce();
    CHECK_EQ(v.State(), std::string{"error"});
  }
  {  // a container entry named like the system is never a container
    SystemWorld w;
    Updater u{w.config, w.fleet, w.control, NoSleep, &w.updated};
    w.fleet.desired.containers = {{std::string{kSystemName}, "2", "x", "{}", ""}};
    u.RunOnce();
    CHECK(w.control.calls.empty());
  }
  return Failures();
}
