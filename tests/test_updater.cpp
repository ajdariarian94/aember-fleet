#include <algorithm>
#include <filesystem>
#include <format>
#include <fstream>
#include <sstream>

#include "check.h"
#include "world.h"

using namespace fleet_test;

int main() {
  {  // update, then nothing to do
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("2", "v2 image");
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v2 image"});
    CHECK_EQ(Read(w.prev), std::string{"v1 image"});
    CHECK(fs::is_empty(w.inbox));  // installed, nothing left waiting
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"updated"});
    CHECK_EQ(w.Echo()["version"].get<std::string>(), std::string{"2"});
    CHECK(w.control.calls == (std::vector<std::string>{"install echo"}));
    u.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"current"});
    CHECK_EQ(w.fleet.downloads, 1);
    // A restarted agent remembers the version.
    Updater again{w.config, w.fleet, w.control, NoSleep};
    again.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"current"});
    CHECK_EQ(w.fleet.downloads, 1);
  }
  {  // a crashing version is rolled back and not tried again
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("3", "crash image");
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v1 image"});
    CHECK_EQ(w.control.state["echo"], std::string{"running"});
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"rolled-back"});
    CHECK(w.Echo()["failed_versions"] == nlohmann::json::array({"3"}));
    CHECK(w.control.calls ==
          (std::vector<std::string>{"install echo", "rollback echo"}));
    u.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"failed"});
    CHECK_EQ(w.fleet.downloads, 1);
    w.Assign("4", "v4 image");  // a new version is tried
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v4 image"});
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"updated"});
  }
  {  // what is refused before anything is touched
    struct Case {
      const char* what;
      std::function<void(World&)> assign;
    };
    const Case cases[] = {
        {"bad signature", [](World& w) { w.Assign("2", "v2", kArch, false); }},
        {"other arch",
         [](World& w) { w.Assign("2", "v2", "aarch64-poky-linux"); }},
        {"corrupt download",
         [](World& w) { w.Assign("2", "v2 image", kArch, true, "v2 imagE"); }},
    };
    for (const auto& c : cases) {
      World w;
      Updater u{w.config, w.fleet, w.control, NoSleep};
      c.assign(w);
      u.RunOnce();
      CHECK_EQ(Read(w.image), std::string{"v1 image"});
      CHECK(w.control.calls.empty());
      CHECK(!fs::exists(w.inbox) || fs::is_empty(w.inbox));
      if (w.Echo()["state"] != "error") std::cerr << c.what << '\n';
      CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"error"});
    }
  }
  {  // everything that runs is reported, also what the fleet never assigned
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    u.RunOnce();
    CHECK(!w.fleet.reports.back().contains("services"));  // no status file
    std::ofstream{w.config.status_file} << R"({"pid1":{},"services":[
      {"name":"aember-netd","state":"running","type":"process","since_ms":5},
      {"name":"echo","state":"failed","type":"container"}]})";
    u.RunOnce();
    CHECK(w.fleet.reports.back()["services"] == nlohmann::json::parse(R"([
      {"name":"aember-netd","state":"running","type":"process"},
      {"name":"echo","state":"failed","type":"container"}])"));
    CHECK_EQ(w.fleet.reports.back()["containers"].size(), std::size_t{0});
    std::ofstream{w.config.status_file} << R"({"services":[{"na)";
    u.RunOnce();  // read while PID 1 rewrites it: the last good one
    CHECK_EQ(w.fleet.reports.back()["services"].size(), std::size_t{2});
  }
  {  // a status file that isn't what aember writes
    using nlohmann::json;
    CHECK(RunningServices(json{}) == json::array());
    CHECK(RunningServices({{"services", 3}}) == json::array());
    CHECK(RunningServices(json::parse(
              R"({"services":[1,{},{"name":7},{"name":"a","state":[]}]})")) ==
          json::parse(R"([{"name":"a","state":"","type":"process"}])"));
    auto many = json::array();
    for (int i = 0; i < 1000; ++i)
      many.push_back({{"name", std::to_string(i)}});
    many.push_back({{"name", std::string(kMaxText + 1, 'x')}});
    CHECK_EQ(RunningServices({{"services", many}}).size(), kMaxServices);
    const auto longest = RunningServices(
        {{"services", {{{"name", "a"}, {"state", std::string(500, 'x')}}}}});
    CHECK_EQ(longest[0]["state"].get<std::string>(), std::string{});
  }
  {  // a container the device doesn't have
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("2", "v2");
    w.fleet.desired.containers[0].name = "nope";
    u.RunOnce();
    bool found = false;
    for (const auto& c : w.fleet.reports.back()["containers"]) {
      if (c["name"] == "nope") {
        found = true;
        CHECK_EQ(c["state"].get<std::string>(), std::string{"error"});
      }
    }
    CHECK(found);
  }
  {  // a container the device didn't have: added, updated like any other,
     // removed; a second agent knows it
    World w{false};
    std::ofstream{w.config.status_file} << R"({"services":[
      {"name":"echo","state":"running","type":"container"}]})";
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("2", "v2 image");
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v2 image"});
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"updated"});
    CHECK(w.fleet.reports.back()["services"][0]["added"] == true);
    w.Assign("3", "v3 image");
    Updater again{w.config, w.fleet, w.control, NoSleep};
    again.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v3 image"});
    CHECK(w.control.calls ==
          (std::vector<std::string>{"add echo", "install echo"}));
    w.fleet.desired.containers.clear();
    w.fleet.desired.remove = {"echo"};
    again.RunOnce();
    CHECK(!fs::exists(w.control.lib + "/echo"));
    CHECK(!fs::exists(w.control.lib + "/echo.prev"));
    CHECK(w.fleet.reports.back()["containers"].empty());
    const auto calls = w.control.calls.size();
    again.RunOnce();  // gone already: containerd isn't asked again
    CHECK_EQ(w.control.calls.size(), calls);
    w.fleet.desired.remove.clear();
    w.Assign("2", "v2 image");
    again.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v2 image"});
  }
  {  // a new container that crashes is gone again, and isn't tried again
    World w{false};
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("3", "crash image");
    w.control.busy = 3;  // containerd is starting it again just then
    u.RunOnce();
    CHECK(!fs::exists(w.control.lib + "/echo"));
    CHECK(w.control.Added().empty());
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"rolled-back"});
    CHECK_EQ(w.Echo()["version"].get<std::string>(), std::string{});
    u.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"failed"});
    CHECK_EQ(w.fleet.downloads, 1);
    w.Assign("4", "v4 image");
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v4 image"});
  }
  {  // containerd can't remove it for a whole round: kept pending, undone in
     // the next one, never recorded as installed
    World w{false};
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("3", "crash image");
    w.control.busy = 10;
    u.RunOnce();
    CHECK(fs::exists(w.control.lib + "/echo"));
    u.RunOnce();
    CHECK(!fs::exists(w.control.lib + "/echo"));
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"failed"});
  }
  {  // the image's own container is never removed
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.fleet.desired.remove = {"echo", "nope", "../x"};
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v1 image"});
    CHECK(w.control.calls.empty());
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"error"});
  }
  {  // fleet.json may limit what can be added, not what is there
    World w{false};
    w.config.allowed = std::set<std::string>{"other"};
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("2", "v2 image");
    u.RunOnce();
    CHECK(w.control.calls.empty());
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"error"});
    World there;
    there.config.allowed = std::set<std::string>{};
    Updater v{there.config, there.fleet, there.control, NoSleep};
    there.Assign("2", "v2 image");
    v.RunOnce();
    CHECK_EQ(there.Echo()["state"].get<std::string>(), std::string{"updated"});
  }
  {  // commands: each once, also when the server still lists it, a new agent
     // starts, or the report got lost
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.control.busy = 3;  // containerd is starting it just then
    w.fleet.desired.commands = {{"1", "stop", "echo"}, {"2", "restart", "echo"}};
    u.RunOnce();
    u.RunOnce();
    CHECK(w.control.calls ==
          (std::vector<std::string>{"disable echo", "restart echo"}));
    const auto done = w.fleet.reports.back()["commands"];
    CHECK_EQ(done.size(), std::size_t{2});
    CHECK_EQ(done[0]["error"].get<std::string>(), std::string{});
    CHECK_EQ(done[1]["error"].get<std::string>(), std::string{"it is disabled"});
    // A stopped container isn't updated, and nothing is marked failed.
    w.Assign("2", "v2 image");
    u.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"waiting"});
    CHECK_EQ(Read(w.image), std::string{"v1 image"});
    w.fleet.desired.commands = {{"3", "start", "echo"}};
    u.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"updated"});

    w.control.calls.clear();
    w.fleet.desired.commands = {{"4", "reboot", ""}};
    u.RunOnce();
    CHECK(w.fleet.reports.back()["commands"][0]["id"] == "4");  // told first
    Updater after{w.config, w.fleet, w.control, NoSleep};
    after.RunOnce();
    CHECK(w.control.calls == (std::vector<std::string>{"reboot"}));
    CHECK(w.fleet.reports.back()["commands"][0]["id"] == "4");
    w.fleet.desired.commands.clear();
    after.RunOnce();
    CHECK(!w.fleet.reports.back().contains("commands"));

    w.control.shutdown_error = "too old";
    w.fleet.desired.commands = {{"5", "poweroff", ""}, {"6", "reboot", ""}};
    after.RunOnce();
    CHECK_EQ(w.control.calls.back(), std::string{"poweroff"});
    CHECK(w.fleet.reports.back()["commands"][0]["error"] == "too old");
  }
  {  // cut off in the middle of a command: said so, not done again
    World w;
    w.fleet.desired.commands = {{"1", "stop", "echo"}};
    w.control.on_call = [](std::string_view c) {
      if (c == "disable") throw 1;
    };
    try {
      Updater u{w.config, w.fleet, w.control, NoSleep};
      u.RunOnce();
    } catch (int) {}
    w.control.on_call = nullptr;
    Updater again{w.config, w.fleet, w.control, NoSleep};
    again.RunOnce();
    CHECK(w.control.calls.empty());
    CHECK(w.fleet.reports.back()["commands"][0]["error"]
              .get<std::string>()
              .contains("interrupted"));
  }
  {  // refused on the device too, whatever the server says
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.fleet.desired.commands = {{"1", "stop", "aember-auth"},
                                {"2", "stop", "nope"},
                                {"3", "explode", "echo"}};
    u.RunOnce();
    CHECK(w.control.calls.empty());
    for (const auto& c : w.fleet.reports.back()["commands"])
      CHECK(!c["error"].get<std::string>().empty());
  }
  for (const char* bad : {"", "../x", "a/b", ".x", "Up", "x.prev", "packages"})
    CHECK(!ValidContainerName(bad));
  CHECK(ValidContainerName("aember-clock"));
  {  // the package is in the inbox, complete, and the update saved as
     // pending, before containerd is asked to install it
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("2", "v2 image");
    bool checked = false;
    w.control.on_install = [&] {
      if (checked) return;
      checked = true;
      CHECK_EQ(Read(w.image), std::string{"v1 image"});
      CHECK_EQ(Read(w.inbox + "/echo.aember"), std::string{"v2 image"});
      CHECK(!fs::exists(w.inbox + "/echo.aember.part"));
      const auto state = nlohmann::json::parse(Read(w.config.state_file));
      CHECK_EQ(state["containers"]["echo"]["pending"].get<std::string>(),
               std::string{"2"});
    };
    u.RunOnce();
    CHECK(checked);
    CHECK_EQ(Read(w.image), std::string{"v2 image"});
    const auto state = nlohmann::json::parse(Read(w.config.state_file));
    CHECK(!state["containers"]["echo"].contains("pending"));
  }
  {  // Regression (spec/tla/FleetUpdate.tla, GoodKept): an agent stopped in
     // the health check of a crashing version; the next one used to move the
     // crashing image to .prev and lose the good one for good.
    World w;
    {
      Updater u{w.config, w.fleet, w.control, Stopping};
      w.Assign("3", "crash image");
      u.RunOnce();
      CHECK_EQ(w.Echo()["state"].get<std::string>(),
               std::string{"interrupted"});
    }
    Updater again{w.config, w.fleet, w.control, NoSleep};
    again.RunOnce();  // rolled back first, tried again, rolled back
    CHECK_EQ(Read(w.image), std::string{"v1 image"});
    CHECK_EQ(w.control.state["echo"], std::string{"running"});
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"rolled-back"});
    CHECK(w.Echo()["failed_versions"] == nlohmann::json::array({"3"}));
  }
  {  // interrupted kMaxInterrupts times: failed, not tried again
    World w;
    w.Assign("2", "v2 image");
    for (int i = 0; i < kMaxInterrupts; ++i) {
      Updater u{w.config, w.fleet, w.control, Stopping};
      u.RunOnce();
    }
    Updater last{w.config, w.fleet, w.control, NoSleep};
    last.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v1 image"});
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"failed"});
    CHECK_EQ(w.fleet.downloads, kMaxInterrupts);
  }
  {  // containerd refuses the package (its own signature): the old version
     // keeps running, the package doesn't stay in the inbox
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("2", "v2 image");
    w.control.on_install = [&] { fs::remove(w.inbox + "/echo.aember"); };
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v1 image"});
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"error"});
    CHECK(w.Echo()["error"].get<std::string>().starts_with("install:"));
  }
  {  // Regression: a broken entry in containers.json or the agent's own
     // state.json (a power cut, a hand edit) threw out of RunOnce and the
     // agent crash-looped (found by fuzz_agent_files). Now it is skipped.
    World w;
    std::ofstream{w.config.containers_json}
        << R"({"containers":[{"name":1},{"name":"../x"},"text",)"
           R"({"name":"echo"}]})";
    fs::create_directories(fs::path{w.config.state_file}.parent_path());
    std::ofstream{w.config.state_file}
        << R"({"containers":{"echo":{"version":"1","failed":[3,"4"],)"
           R"("pending":5,"interrupted":["2"]},"x":7}})";
    Updater u{w.config, w.fleet, w.control, NoSleep};
    w.Assign("4", "v4 image");
    u.RunOnce();
    CHECK_EQ(w.Echo()["state"].get<std::string>(), std::string{"failed"});
    w.Assign("2", "v2 image");
    u.RunOnce();
    CHECK_EQ(Read(w.image), std::string{"v2 image"});
  }
  // Regression: a poll_interval too big for an int was undefined behaviour
  // (found by fuzz_desired); it is clamped, and a non-number is the default.
  CHECK_EQ(ParseDesired(nlohmann::json::parse(
                            R"({"poll_interval":1e300,"containers":[]})"))
               ->poll_interval,
           86400);
  CHECK_EQ(ParseDesired(nlohmann::json::parse(
                            R"({"poll_interval":"5","containers":[]})"))
               ->poll_interval,
           60);
  {  // fleet.json
    ReleaseKey key;
    const auto pub = Base64Encode(key.pub);
    auto c = ParseAgentConfig(
        {{"release_public_key", pub}, {"arch", kArch}, {"health_seconds", 5}});
    CHECK(c.has_value() && c->health_seconds == 5 && c->arch == kArch);
    CHECK(!ParseAgentConfig(nlohmann::json::array()).has_value());
    CHECK(!ParseAgentConfig({{"release_public_key", pub}}).has_value());
    CHECK(!ParseAgentConfig({{"release_public_key", 1}, {"arch", kArch}})
               .has_value());
    // Regression: a health_seconds that wasn't a number threw out of main()
    // (found by fuzz_agent_config); now it is the default, and clamped.
    c = ParseAgentConfig({{"release_public_key", pub},
                          {"arch", kArch},
                          {"health_seconds", "20"}});
    CHECK(c.has_value() && c->health_seconds == 20);
    c = ParseAgentConfig(
        {{"release_public_key", pub}, {"arch", kArch}, {"health_seconds", -4}});
    CHECK(c.has_value() && c->health_seconds == 1);
    CHECK(c.has_value() && !c->allowed);
    nlohmann::json limited{{"release_public_key", pub}, {"arch", kArch}};
    limited["allowed_containers"] = nlohmann::json::array({"a"});
    c = ParseAgentConfig(limited);
    CHECK(c.has_value() && c->allowed == std::set<std::string>{"a"});
    limited["allowed_containers"] = "a";  // not a list: refused, not ignored
    CHECK(!ParseAgentConfig(limited).has_value());
  }
  {
    // Regression: the state file's rename wasn't synced (only the file
    // was), so after a power cut during an update the "pending" mark was
    // gone and the interrupted update wasn't counted (found by the
    // fleet-power-loss end-to-end test). Every rename that must survive a
    // power loss syncs its directory, the pending state before the stop.
    World w;
    Updater u{w.config, w.fleet, w.control, NoSleep};
    std::vector<std::string> synced;
    u.sync_dir = [&](const std::string& d) { synced.push_back(d); };
    const auto state_dir = fs::path{w.config.state_file}.parent_path().string();
    bool pending_synced = false;
    w.control.on_install = [&] {
      pending_synced =
          Read(w.config.state_file).contains(R"("pending": "2")") &&
          !synced.empty() && synced.back() == state_dir;
    };
    w.Assign("2", "v2 image");
    u.RunOnce();
    CHECK(pending_synced);
    CHECK(std::ranges::count(synced, w.inbox) == 1);  // the package's rename
    CHECK_EQ(Read(w.image), std::string{"v2 image"});
  }
  CHECK(!ParseDesired(nlohmann::json{{"containers", {{{"name", "x"}}}}})
             .has_value());
  CHECK(ParseDesired(nlohmann::json{{"containers", nlohmann::json::array()}})
            .has_value());
  return Failures();
}
