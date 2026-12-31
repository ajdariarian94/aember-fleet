/**
 * @file updater.h
 * @brief The agent's work: bring the device's containers to the versions the
 *        fleet server assigns, one container at a time, and roll back what
 *        doesn't stay up.
 *
 * A release is a container's .aember package (aember's
 * doc/aember-format.md). For each assigned container whose version differs
 * from the one on the device: check the release signature and the
 * manifest, download the package into aember-containerd's inbox
 * (/var/lib/aember/packages/<name>.aember; size and SHA-256 checked, synced,
 * then renamed into place), save the update as pending, and ask
 * containerd to install it ("install": stop, check the package's own
 * signature, unpack with the old version kept as <name>.prev, start). Then
 * watch it for health_seconds. A container that isn't running at any
 * moment of that window is rolled back ("rollback": back to <name>.prev)
 * and the version is marked failed (not tried again until the server
 * assigns another one). Every round ends with a status report.
 *
 * Power loss (or the agent stopped) at any step: the next agent finds the
 * pending update in its state file and rolls it back before anything else
 * (the new image never proved itself); an update interrupted
 * kMaxInterrupts times counts as failed. Model: spec/tla/FleetUpdate.tla.
 */
#pragma once

#include <nlohmann/json.hpp>

#include <chrono>
#include <expected>
#include <functional>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <vector>

#include <aember-fleet/manifest.h>

namespace aember::fleet {

struct DesiredContainer {
  std::string name;
  std::string version;
  std::string artifact;
  std::string manifest;
  std::string signature;
};

/// One request of an admin: "reboot" or "poweroff" the device, or "start",
/// "stop" (for good, until a start) or "restart" @p container.
struct Command {
  std::string id;
  std::string action;
  std::string container;
};

/// The name a system image (aember's A/B update, .aember-os) is released
/// and assigned under, like a container.
inline constexpr std::string_view kSystemName = "aember-os";

struct Desired {
  int poll_interval = 60;
  std::vector<DesiredContainer> containers;
  /// The system version to run (absent: the server assigns none).
  std::optional<DesiredContainer> system;
  /// Added containers that must go.
  std::vector<std::string> remove;
  /// What an admin asked for, oldest first; each is done once.
  std::vector<Command> commands;
};

/// aember's rule for package names (its utils/package ValidName): the name
/// becomes a path on the device.
bool ValidContainerName(std::string_view name);

/// Parse GET /api/v1/device/desired.
std::expected<Desired, std::string> ParseDesired(const nlohmann::json& j);

using Sink = std::function<bool(std::string_view chunk)>;

/// The fleet server (through aember-auth's socket on a device).
class FleetApi {
 public:
  virtual ~FleetApi() = default;
  virtual std::expected<Desired, std::string> GetDesired() = 0;
  virtual std::expected<void, std::string> Download(const std::string& artifact,
                                                    const Sink& sink) = 0;
  virtual std::expected<void, std::string> Report(
      const nlohmann::json& status) = 0;
};

/// aember-containerd (its control socket on a device).
class ContainerControl {
 public:
  virtual ~ContainerControl() = default;
  /// "running", "stopped", "failed", ...
  virtual std::expected<std::string, std::string> State(
      const std::string& name) = 0;
  virtual std::expected<void, std::string> Stop(const std::string& name) = 0;
  virtual std::expected<void, std::string> Start(const std::string& name) = 0;
  /// Install the package waiting in the inbox (stop, unpack, start).
  virtual std::expected<void, std::string> Install(const std::string& name) = 0;
  /// Back to the version before the last install.
  virtual std::expected<void, std::string> Rollback(
      const std::string& name) = 0;
  /// Install the package waiting in the inbox as a container this device
  /// doesn't have yet; it is there after a reboot too.
  virtual std::expected<void, std::string> Add(const std::string& name) = 0;
  /// Stop and delete an added container, or what an interrupted Add left.
  virtual std::expected<void, std::string> Remove(const std::string& name) = 0;
  /// Stop it and keep it stopped, also after a reboot (state "disabled"), or
  /// start it again.
  virtual std::expected<void, std::string> SetDisabled(const std::string& name,
                                                       bool disabled) = 0;
  virtual std::expected<void, std::string> Restart(const std::string& name) = 0;
  /// Reboot or power off the device.
  virtual std::expected<void, std::string> Shutdown(bool power_off) = 0;
};

/// aember-updated (its control socket on a device): the A/B system update
/// (aember's doc/system-updates.md).
class SystemControl {
 public:
  virtual ~SystemControl() = default;
  /// aember-updated's status: running.version, booted, primary, trial,
  /// slots, last_event, install.{state, error}.
  virtual std::expected<nlohmann::json, std::string> Status() = 0;
  /// Start writing the system image at @p path (a path on the device) to
  /// the other slot; Status() shows when it's done.
  virtual std::expected<void, std::string> Install(const std::string& path) = 0;
  /// Reboot into the trial.
  virtual std::expected<void, std::string> Reboot() = 0;
};

struct AgentConfig {
  PublicKey release_key{};
  std::string arch;
  /// The device's containers.json (which containers there are) and the
  /// prefix its paths have here (the device's root is bound at /host).
  std::string containers_json = "/host/etc/aember/containers.json";
  std::string host_root = "/host";
  std::string state_file = "/var/lib/aember-fleet/state.json";
  int health_seconds = 20;
  /// fleet.json "allowed_containers": the only ones the fleet may add to
  /// this device (unset: any that is signed with the release key).
  std::optional<std::set<std::string>> allowed;
  /// PID 1's status file (every service and container with its state);
  /// aember-containerd binds the device's /var/log at /host-logs.
  std::string status_file = "/host-logs/aember-status.json";
  /// Where system images are downloaded to, on the device (the agent sees
  /// it below host_root): the data partition, which has room.
  std::string system_inbox = "/var/lib/aember/system";
  /// How long writing a system image may take.
  int system_install_seconds = 1800;
};

/// Updates of one version interrupted this often count as failed.
inline constexpr int kMaxInterrupts = 2;

/// fleet.json: release_public_key (base64), arch, health_seconds (1..3600,
/// default 20), allowed_containers (names, optional); errors name the bad
/// field.
std::expected<AgentConfig, std::string> ParseAgentConfig(
    const nlohmann::json& j);

/// What runs on the device, from PID 1's status (aember-status.json):
/// [{"name", "type": "process" | "container", "state"}], sorted by name;
/// entries that aren't what aember writes are left out. At most
/// kMaxServices, no text over kMaxText bytes: it goes into every report.
nlohmann::json RunningServices(const nlohmann::json& status);
inline constexpr std::size_t kMaxServices = 256;
inline constexpr std::size_t kMaxText = 128;

/// fsync of a directory: makes a rename in it survive a power loss (the
/// file's own fsync doesn't cover its directory entry).
void SyncDir(const std::string& dir);

class Updater {
 public:
  /// Waits; returns false when the agent is being stopped (SIGTERM): a
  /// health check cut short decides nothing.
  using Sleep = std::function<bool(std::chrono::seconds)>;

  /// @p system: aember-updated, or nullptr (a device without A/B slots).
  Updater(AgentConfig config, FleetApi& fleet, ContainerControl& control,
          Sleep sleep, SystemControl* system = nullptr);

  /// One round: desired state, updates, status report. Returns the poll
  /// interval to wait before the next round.
  int RunOnce();

  /// The status report: what the last round did, per container the fleet
  /// assigns ("containers"), the system update ("system"), and everything
  /// that runs on the device ("services", if PID 1's status is readable).
  [[nodiscard]] nlohmann::json Status() const;

  /// Called with a directory after each rename in it that must survive a
  /// power loss (state file, image swap); SyncDir. Tests record the calls.
  std::function<void(const std::string&)> sync_dir = SyncDir;

 private:
  struct Entry {
    std::string version;           ///< installed through the fleet, or ""
    std::set<std::string> failed;  ///< versions that were rolled back
    std::string pending;  ///< version being installed (saved before the swap)
    bool adding = false;  ///< the pending one wasn't on the device before
    std::map<std::string, int> interrupted;  ///< version -> interruptions
    std::string state;                       ///< "current", "updated", ...
    std::string error;
  };
  enum class Health { kHealthy, kUnhealthy, kInterrupted };

  void LoadContainers();
  void LoadServices();
  void LoadState();
  void SaveState() const;
  /// False if an interrupted install couldn't be undone yet.
  bool Recover();
  void RemoveContainer(const std::string& name);
  /// Do the commands not done yet. Each id is on disk before its command
  /// runs: a power loss or a reboot never makes it run twice. Returns the
  /// device's shutdown to do after the report ("", "reboot", "poweroff").
  std::string RunCommands(const std::vector<Command>& commands);
  std::expected<void, std::string> RunCommand(const Command& command);
  void Update(const DesiredContainer& want);
  std::expected<void, std::string> Install(const DesiredContainer& want,
                                           const Manifest& m, Entry& e);
  void RollBack(const std::string& name);
  /// Remove a container whose Add failed or was cut off. containerd may be
  /// starting it just now: asks again for a while.
  bool Undo(const std::string& name);
  /// The system update; true if the device must reboot now (after the
  /// round's report).
  bool UpdateSystem(const DesiredContainer& want);
  std::expected<void, std::string> DownloadVerified(const DesiredContainer& want,
                                                    const Manifest& m,
                                                    const std::string& path);
  /// <host_root>/var/lib/aember/<name> (installed) and the inbox.
  [[nodiscard]] std::string InstalledDir(const std::string& name) const;
  [[nodiscard]] std::string InboxPackage(const std::string& name) const;
  /// fs::rename, then sync_dir of the target's directory.
  void DurableRename(const std::string& from, const std::string& to,
                     std::error_code& ec) const;
  Health Check(const std::string& name);

  AgentConfig config_;
  FleetApi& fleet_;
  ContainerControl& control_;
  Sleep sleep_;
  std::set<std::string> board_;  ///< the image's (/etc/aember/containers.json)
  std::set<std::string> added_;  ///< added since (containerd's own list)
  std::map<std::string, Entry> entries_;
  /// Commands started, id -> error ("" = done), while the server lists them.
  std::map<std::string, std::string> commands_;
  bool recovered_ = false;
  bool counted_ = false;  ///< interruptions count once per agent start
  SystemControl* system_ = nullptr;
  /// The system's line in the status report: state, version, error.
  nlohmann::json system_status_;
  /// RunningServices at the last readable status (null: never one).
  nlohmann::json services_;
};

}  // namespace aember::fleet
