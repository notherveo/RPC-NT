// RPC-NT Cloud — headless Discord Rich Presence using the official Discord Social SDK.
//
// This is NOT a self-bot: it never touches your Discord password or account token.
// You authorize your own Discord application once via OAuth2 (see cloud/auth.py),
// and this program connects with that scoped OAuth token using Discord's official
// Social SDK, the same way a game with "Discord social experience" does.
//
// Requires: Discord Social SDK (C++), C++20, nlohmann/json (bundled).

#define DISCORDPP_IMPLEMENTATION
#include "discordpp.h"
#include <nlohmann/json.hpp>

#include <atomic>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#ifndef _WIN32
#include <sys/stat.h>
#include <unistd.h>
#endif

namespace fs = std::filesystem;
using json = nlohmann::json;

namespace {

constexpr int64_t MIN_UPDATE_INTERVAL_MS = 15'000;   // Discord rate limit
constexpr int64_t PRESENCE_REFRESH_MS = 60'000;      // re-send same activity to recover stale state
constexpr int64_t CONFIG_CHECK_MS = 2'000;
constexpr int64_t REFRESH_COOLDOWN_MS = 15'000;
constexpr int64_t REFRESH_FAIL_COOLDOWN_MS = 30'000;
constexpr int64_t PROACTIVE_REFRESH_WINDOW_SEC = 300; // refresh 5 min before expiry

const std::vector<std::string> ACTIVITY_KEYS = {
    "activity_type", "status_display_type", "name", "details", "details_url",
    "state", "state_url", "large_image", "large_text", "large_url",
    "small_image", "small_text", "small_url", "buttons", "party_size", "elapsed",
};

struct ConfigError : std::runtime_error {
  using std::runtime_error::runtime_error;
};

struct Config {
  uint64_t client_id = 0;
  bool has_client_id = false;
  std::string activity_type = "playing";
  std::optional<std::string> status_display_type;
  std::optional<std::string> name;
  std::optional<std::string> details;
  std::optional<std::string> details_url;
  std::optional<std::string> state;
  std::optional<std::string> state_url;
  std::optional<std::string> large_image;
  std::optional<std::string> large_text;
  std::optional<std::string> large_url;
  std::optional<std::string> small_image;
  std::optional<std::string> small_text;
  std::optional<std::string> small_url;
  std::vector<std::pair<std::string, std::string>> buttons;
  std::optional<std::pair<int, int>> party_size;
  bool elapsed = true;
};

struct Tokens {
  std::string client_id;
  std::string access_token;
  std::string refresh_token;
  std::string token_type = "Bearer";
  std::string scope;
  int64_t expires_at = 0;  // unix seconds; 0 = unknown
};

std::atomic<bool> g_stop{false};

void signal_handler(int) { g_stop.store(true); }

int64_t now_sec() {
  return std::chrono::duration_cast<std::chrono::seconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

int64_t steady_ms() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::steady_clock::now().time_since_epoch())
      .count();
}

void log(const std::string& message) {
  std::cout << "[rpc-cloud] " << message << std::endl;
}

void log_err(const std::string& message) {
  std::cerr << "[rpc-cloud] " << message << std::endl;
}

std::string trim(std::string s) {
  const char* ws = " \t\r\n";
  auto start = s.find_first_not_of(ws);
  if (start == std::string::npos) return "";
  auto end = s.find_last_not_of(ws);
  return s.substr(start, end - start + 1);
}

std::string lower(std::string s) {
  for (char& c : s) {
    if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
  }
  return s;
}

std::optional<std::string> read_file(const std::string& path) {
  std::ifstream in(path, std::ios::binary);
  if (!in) return std::nullopt;
  std::ostringstream ss;
  ss << in.rdbuf();
  return ss.str();
}

std::string json_type_name(const json& value) {
  if (value.is_null()) return "null";
  if (value.is_boolean()) return "boolean";
  if (value.is_number_integer() || value.is_number_unsigned()) return "integer";
  if (value.is_number_float()) return "float";
  if (value.is_string()) return "string";
  if (value.is_array()) return "array";
  if (value.is_object()) return "object";
  return "value";
}

// ---------------------------------------------------------------------------
// Config validation (mirrors the local rpc_nt.py rules)
// ---------------------------------------------------------------------------

std::optional<std::string> clean_text(const json& raw, const std::string& key,
                                      size_t limit, bool byte_limited,
                                      bool min_two) {
  if (raw.is_null()) return std::nullopt;
  if (!raw.is_string()) {
    throw ConfigError("\"" + key + "\" must be a string, got " +
                      json_type_name(raw));
  }
  std::string value = trim(raw.get<std::string>());
  if (value.empty()) return std::nullopt;
  // Count UTF-8 code points (continuation bytes are 10xxxxxx).
  size_t chars = 0;
  for (unsigned char c : value) {
    if ((c & 0xC0) != 0x80) ++chars;
  }
  if (min_two && chars == 1) {
    throw ConfigError("\"" + key +
                      "\" must be at least 2 characters (Discord rejects 1-character text)");
  }
  // Discord counts these text fields in UTF-8 bytes; names/asset keys in characters.
  const size_t measured = byte_limited ? value.size() : chars;
  if (measured > limit) {
    throw ConfigError("\"" + key + "\" is " + std::to_string(measured) +
                      (byte_limited ? " bytes" : " characters") +
                      "; Discord allows at most " + std::to_string(limit));
  }
  return value;
}

std::optional<std::string> normalize_url(const json& raw,
                                         const std::string& key,
                                         size_t limit) {
  if (raw.is_null()) return std::nullopt;
  if (!raw.is_string()) {
    throw ConfigError("\"" + key + "\" must be a URL string");
  }
  std::string value = trim(raw.get<std::string>());
  if (value.empty()) return std::nullopt;
  for (char c : value) {
    if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
      throw ConfigError("\"" + key + "\" is not a valid URL (contains whitespace): " +
                        value);
    }
  }
  std::string candidate = value.find("://") == std::string::npos
                              ? "https://" + value
                              : value;
  const bool http = candidate.rfind("http://", 0) == 0;
  const bool https = candidate.rfind("https://", 0) == 0;
  if (!http && !https) {
    throw ConfigError("\"" + key +
                      "\" must be an http(s) URL, got \"" + value + "\"");
  }
  const size_t scheme_len = https ? 8 : 7;
  if (candidate.size() <= scheme_len || candidate.find('.', scheme_len) == std::string::npos) {
    throw ConfigError("\"" + key + "\" is not a valid URL: \"" + value + "\"");
  }
  if (candidate.size() > limit) {
    throw ConfigError("\"" + key + "\" is " + std::to_string(candidate.size()) +
                      " characters long; Discord allows at most " +
                      std::to_string(limit));
  }
  return candidate;
}

std::optional<std::string> normalize_image(const json& raw,
                                           const std::string& key) {
  if (raw.is_null()) return std::nullopt;
  if (!raw.is_string()) {
    throw ConfigError("\"" + key + "\" must be an image asset key or URL string");
  }
  std::string value = trim(raw.get<std::string>());
  if (value.empty()) return std::nullopt;
  if (value.find("://") != std::string::npos || value.find('/') != std::string::npos ||
      value.find('.') != std::string::npos) {
    return normalize_url(raw, key, 256);
  }
  for (char c : value) {
    if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
      throw ConfigError("\"" + key +
                        "\" asset keys cannot contain whitespace: \"" + value + "\"");
    }
  }
  if (value.size() > 256) {
    throw ConfigError("\"" + key + "\" is " + std::to_string(value.size()) +
                      " characters long; Discord allows at most 256");
  }
  return value;
}

std::vector<std::pair<std::string, std::string>> normalize_buttons(const json& raw) {
  std::vector<std::pair<std::string, std::string>> out;
  if (raw.is_null()) return out;
  if (!raw.is_array()) {
    throw ConfigError("\"buttons\" must be a list of {\"label\": ..., \"url\": ...} objects");
  }
  if (raw.empty()) return out;
  if (raw.size() > 2) {
    throw ConfigError("\"buttons\" supports at most 2 buttons, got " +
                      std::to_string(raw.size()));
  }
  size_t index = 0;
  for (const auto& item : raw) {
    ++index;
    const std::string where = "buttons[" + std::to_string(index) + "]";
    if (!item.is_object()) {
      throw ConfigError("\"" + where + "\" must be an object with \"label\" and \"url\"");
    }
    for (const auto& [key, _] : item.items()) {
      if (key != "label" && key != "url") {
        throw ConfigError("\"" + where + "\" has unknown field: " + key);
      }
    }
    if (!item.contains("label") || !item.contains("url")) {
      throw ConfigError("\"" + where + "\" needs both \"label\" and \"url\"");
    }
    auto label = clean_text(item["label"], where + ".label", 31, true, true);
    if (!label) throw ConfigError("\"" + where + ".label\" is required");
    auto url = normalize_url(item["url"], where + ".url", 512);
    if (!url) throw ConfigError("\"" + where + ".url\" is required");
    out.emplace_back(*label, *url);
  }
  return out;
}

std::optional<std::pair<int, int>> normalize_party_size(const json& raw) {
  if (raw.is_null()) return std::nullopt;
  if (!raw.is_array() || raw.size() != 2 || !raw[0].is_number_integer() ||
      !raw[1].is_number_integer()) {
    throw ConfigError("\"party_size\" must be [current, max] with whole numbers, e.g. [1, 4]");
  }
  int current = raw[0].get<int>();
  int maximum = raw[1].get<int>();
  if (current < 1 || maximum < 1) {
    throw ConfigError("\"party_size\" values must both be at least 1");
  }
  if (current > maximum) {
    throw ConfigError("\"party_size\" current (" + std::to_string(current) +
                      ") cannot be bigger than max (" + std::to_string(maximum) + ")");
  }
  return std::make_pair(current, maximum);
}

std::string normalize_choice(const json& raw, const std::string& key,
                             const std::vector<std::string>& choices) {
  if (raw.is_null()) return "";
  if (!raw.is_string()) {
    std::string list;
    for (const auto& c : choices) list += (list.empty() ? "" : ", ") + c;
    throw ConfigError("\"" + key + "\" must be one of: " + list);
  }
  std::string chosen = lower(trim(raw.get<std::string>()));
  if (chosen.empty()) return "";
  for (const auto& c : choices) {
    if (chosen == c) return chosen;
  }
  std::string list;
  for (const auto& c : choices) list += (list.empty() ? "" : ", ") + c;
  throw ConfigError("\"" + key + "\" must be one of: " + list + " (got \"" +
                    raw.get<std::string>() + "\")");
}

Config parse_config(const std::string& text) {
  json raw;
  try {
    raw = json::parse(text);
  } catch (const std::exception& e) {
    throw ConfigError(std::string("Invalid JSON: ") + e.what());
  }
  if (!raw.is_object()) throw ConfigError("activity config must be a JSON object");

  Config cfg;

  if (raw.contains("client_id") && !raw["client_id"].is_null()) {
    const auto& cid = raw["client_id"];
    std::string cid_str;
    if (cid.is_string()) {
      cid_str = trim(cid.get<std::string>());
    } else if (cid.is_number_unsigned()) {
      cid_str = std::to_string(cid.get<uint64_t>());
    } else if (cid.is_number_integer()) {
      int64_t v = cid.get<int64_t>();
      if (v > 0) cid_str = std::to_string(v);
    }
    if (cid_str.empty() || cid_str.find_first_not_of("0123456789") != std::string::npos) {
      throw ConfigError("\"client_id\" must be your numeric Discord Application ID "
                        "(General Information -> Application ID), not a secret or token.");
    }
    try {
      cfg.client_id = std::stoull(cid_str);
    } catch (...) {
      throw ConfigError("\"client_id\" is not a valid numeric Discord Application ID.");
    }
    cfg.has_client_id = cfg.client_id != 0;
  }

  for (const auto& [key, _] : raw.items()) {
    if (key == "client_id") continue;
    bool known = false;
    for (const auto& allowed : ACTIVITY_KEYS) {
      if (key == allowed) {
        known = true;
        break;
      }
    }
    if (!known) throw ConfigError("Unknown field: \"" + key + "\"");
  }

  std::string type = normalize_choice(
      raw.contains("activity_type") ? raw["activity_type"] : json(nullptr),
      "activity_type", {"playing", "listening", "watching", "competing"});
  if (!type.empty()) cfg.activity_type = type;

  std::string display = normalize_choice(
      raw.contains("status_display_type") ? raw["status_display_type"] : json(nullptr),
      "status_display_type", {"name", "state", "details"});
  if (!display.empty()) cfg.status_display_type = display;

  auto text_field = [&](const char* key, size_t limit) -> std::optional<std::string> {
    if (!raw.contains(key)) return std::nullopt;
    return clean_text(raw[key], key, limit, true, true);
  };
  cfg.name = raw.contains("name")
                 ? clean_text(raw["name"], "name", 256, false, true)
                 : std::nullopt;
  cfg.details = text_field("details", 128);
  cfg.state = text_field("state", 128);
  cfg.large_text = text_field("large_text", 128);
  cfg.small_text = text_field("small_text", 128);

  auto url = [&](const char* key) -> std::optional<std::string> {
    if (!raw.contains(key)) return std::nullopt;
    return normalize_url(raw[key], key, 256);
  };
  cfg.details_url = url("details_url");
  cfg.state_url = url("state_url");
  cfg.large_url = url("large_url");
  cfg.small_url = url("small_url");

  cfg.large_image = raw.contains("large_image")
                        ? normalize_image(raw["large_image"], "large_image")
                        : std::nullopt;
  cfg.small_image = raw.contains("small_image")
                        ? normalize_image(raw["small_image"], "small_image")
                        : std::nullopt;

  if (raw.contains("buttons")) cfg.buttons = normalize_buttons(raw["buttons"]);

  if (raw.contains("party_size")) {
    cfg.party_size = normalize_party_size(raw["party_size"]);
    if (cfg.party_size && cfg.activity_type != "playing") {
      throw ConfigError("\"party_size\" is only shown on \"playing\" activities");
    }
  }

  if (raw.contains("elapsed") && !raw["elapsed"].is_null()) {
    if (!raw["elapsed"].is_boolean()) {
      throw ConfigError("\"elapsed\" must be true or false");
    }
    cfg.elapsed = raw["elapsed"].get<bool>();
  }

  struct Dependency {
    const char* dependent;
    const std::optional<std::string>* value;
    const char* required;
    const std::optional<std::string>* required_value;
  };
  const Dependency dependencies[] = {
      {"details_url", &cfg.details_url, "details", &cfg.details},
      {"state_url", &cfg.state_url, "state", &cfg.state},
      {"large_text", &cfg.large_text, "large_image", &cfg.large_image},
      {"large_url", &cfg.large_url, "large_image", &cfg.large_image},
      {"small_text", &cfg.small_text, "small_image", &cfg.small_image},
      {"small_url", &cfg.small_url, "small_image", &cfg.small_image},
  };
  for (const auto& dep : dependencies) {
    if (*dep.value && !*dep.required_value) {
      throw ConfigError(std::string("\"") + dep.dependent + "\" needs \"" +
                        dep.required + "\" to be set too");
    }
  }

  const bool has_content = cfg.name || cfg.details || cfg.state || cfg.large_image ||
                           cfg.small_image || !cfg.buttons.empty();
  if (!has_content) {
    throw ConfigError("No activity content set. Add at least one of: details, state, "
                      "large_image, small_image, buttons (or name).");
  }
  return cfg;
}

// ---------------------------------------------------------------------------
// Token storage
// ---------------------------------------------------------------------------

Tokens parse_tokens(const std::string& text) {
  json j;
  try {
    j = json::parse(text);
  } catch (const std::exception& e) {
    throw std::runtime_error(std::string("tokens file is not valid JSON: ") + e.what());
  }
  if (!j.is_object()) throw std::runtime_error("tokens file must be a JSON object");
  Tokens t;
  if (j.contains("client_id")) {
    if (j["client_id"].is_string()) {
      t.client_id = trim(j["client_id"].get<std::string>());
    } else if (j["client_id"].is_number_integer()) {
      t.client_id = std::to_string(j["client_id"].get<int64_t>());
    } else if (j["client_id"].is_number_unsigned()) {
      t.client_id = std::to_string(j["client_id"].get<uint64_t>());
    }
  }
  if (j.contains("access_token") && j["access_token"].is_string()) {
    t.access_token = j["access_token"].get<std::string>();
  }
  if (j.contains("refresh_token") && j["refresh_token"].is_string()) {
    t.refresh_token = j["refresh_token"].get<std::string>();
  }
  if (j.contains("token_type") && j["token_type"].is_string()) {
    t.token_type = j["token_type"].get<std::string>();
  }
  if (j.contains("scope") && j["scope"].is_string()) {
    t.scope = j["scope"].get<std::string>();
  }
  if (j.contains("expires_at") && (j["expires_at"].is_number_integer() ||
                                   j["expires_at"].is_number_unsigned())) {
    t.expires_at = j["expires_at"].get<int64_t>();
  }
  if (t.access_token.empty()) {
    throw std::runtime_error("tokens file has no access_token");
  }
  return t;
}

void save_tokens(const std::string& path, const Tokens& tokens) {
  json j = {
      {"access_token", tokens.access_token},
      {"refresh_token", tokens.refresh_token},
      {"token_type", tokens.token_type.empty() ? "Bearer" : tokens.token_type},
      {"scope", tokens.scope},
      {"expires_at", tokens.expires_at},
  };
  if (!tokens.client_id.empty()) j["client_id"] = tokens.client_id;
  const std::string tmp = path + ".tmp";
  {
    std::ofstream out(tmp, std::ios::binary | std::ios::trunc);
    if (!out) throw std::runtime_error("cannot write " + tmp);
    out << j.dump(2) << "\n";
    out.flush();
    if (!out) throw std::runtime_error("failed while writing " + tmp);
  }
#ifndef _WIN32
  ::chmod(tmp.c_str(), 0600);
#endif
  std::error_code ec;
  fs::rename(tmp, path, ec);
  if (ec) {
    fs::remove(path, ec);
    ec.clear();
    fs::rename(tmp, path, ec);
    if (ec) throw std::runtime_error("cannot replace " + path + ": " + ec.message());
  }
}

// ---------------------------------------------------------------------------
// Activity building
// ---------------------------------------------------------------------------

std::optional<std::string> opt_str(const std::optional<std::string>& v) {
  return v;
}

discordpp::ActivityTypes activity_type_from(const std::string& type) {
  if (type == "listening") return discordpp::ActivityTypes::Listening;
  if (type == "watching") return discordpp::ActivityTypes::Watching;
  if (type == "competing") return discordpp::ActivityTypes::Competing;
  return discordpp::ActivityTypes::Playing;
}

discordpp::StatusDisplayTypes display_type_from(const std::string& value) {
  if (value == "state") return discordpp::StatusDisplayTypes::State;
  if (value == "details") return discordpp::StatusDisplayTypes::Details;
  return discordpp::StatusDisplayTypes::Name;
}

discordpp::Activity build_activity(const Config& cfg, int64_t start_ms) {
  discordpp::Activity activity;
  const auto type = activity_type_from(cfg.activity_type);
  activity.SetType(type);
  if (cfg.status_display_type) {
    activity.SetStatusDisplayType(
        std::optional<discordpp::StatusDisplayTypes>(
            display_type_from(*cfg.status_display_type)));
  }
  if (cfg.name) activity.SetName(*cfg.name);
  if (cfg.details) activity.SetDetails(opt_str(cfg.details));
  if (cfg.details_url) activity.SetDetailsUrl(opt_str(cfg.details_url));
  if (cfg.state) activity.SetState(opt_str(cfg.state));
  if (cfg.state_url) activity.SetStateUrl(opt_str(cfg.state_url));

  if (cfg.large_image || cfg.small_image) {
    discordpp::ActivityAssets assets;
    assets.SetLargeImage(opt_str(cfg.large_image));
    assets.SetLargeText(opt_str(cfg.large_text));
    assets.SetLargeUrl(opt_str(cfg.large_url));
    assets.SetSmallImage(opt_str(cfg.small_image));
    assets.SetSmallText(opt_str(cfg.small_text));
    assets.SetSmallUrl(opt_str(cfg.small_url));
    activity.SetAssets(std::optional<discordpp::ActivityAssets>(assets));
  }

  for (const auto& [label, url] : cfg.buttons) {
    discordpp::ActivityButton button;
    button.SetLabel(label);
    button.SetUrl(url);
    activity.AddButton(button);
  }

  if (cfg.party_size) {
    discordpp::ActivityParty party;
    party.SetId("rpc-nt");
    party.SetCurrentSize(cfg.party_size->first);
    party.SetMaxSize(cfg.party_size->second);
    activity.SetParty(std::optional<discordpp::ActivityParty>(party));
  }

  if (cfg.elapsed && cfg.activity_type != "competing") {
    discordpp::ActivityTimestamps timestamps;
    timestamps.SetStart(static_cast<uint64_t>(start_ms));
    activity.SetTimestamps(std::optional<discordpp::ActivityTimestamps>(timestamps));
  }

  return activity;
}

// ---------------------------------------------------------------------------
// App
// ---------------------------------------------------------------------------

struct App {
  std::shared_ptr<discordpp::Client> client;
  uint64_t app_id = 0;
  std::string config_path;
  std::string tokens_path;
  std::optional<discordpp::StatusType> online_status;
  int64_t start_ms = 0;

  Config cfg;
  Tokens tokens;

  std::atomic<bool> running{true};
  int exit_code = 0;

  bool ready = false;
  bool refresh_in_flight = false;
  bool refresh_requested = false;
  int64_t refresh_not_before_ms = 0;

  bool presence_pending = false;
  int64_t last_presence_send_ms = 0;
  int64_t last_presence_ok_ms = 0;
  bool presence_logged_once = false;

  std::string last_config_text;
  int64_t next_config_check_ms = 0;

  void request_refresh(const std::string& reason, int64_t delay_ms = 0) {
    if (!refresh_requested && !refresh_in_flight) {
      log("Token refresh requested (" + reason + ").");
    }
    refresh_requested = true;
    const int64_t at = steady_ms() + delay_ms;
    if (at > refresh_not_before_ms) refresh_not_before_ms = at;
  }

  void apply_token_and_connect() {
    client->UpdateToken(discordpp::AuthorizationTokenType::Bearer,
                        tokens.access_token,
                        [this](discordpp::ClientResult result) {
      if (!result.Successful()) {
        log_err("UpdateToken failed: " + result.Error());
        request_refresh("UpdateToken failed");
        return;
      }
      const auto status = client->GetStatus();
      const bool already_connected =
          status == discordpp::Client::Status::Connecting ||
          status == discordpp::Client::Status::Connected ||
          status == discordpp::Client::Status::Ready ||
          status == discordpp::Client::Status::Reconnecting;
      if (!already_connected) {
        log("Token accepted, connecting to Discord...");
        client->Connect();
      }
    });
  }

  void begin_refresh() {
    refresh_requested = false;
    if (refresh_in_flight) return;
    if (tokens.refresh_token.empty()) {
      log_err("No refresh_token available. Re-run: python3 cloud/auth.py");
      exit_code = 2;
      running.store(false);
      return;
    }
    refresh_in_flight = true;
    refresh_not_before_ms = steady_ms() + REFRESH_COOLDOWN_MS;
    client->RefreshToken(
        app_id, tokens.refresh_token,
        [this](discordpp::ClientResult result, std::string access_token,
                            std::string refresh_token,
                            discordpp::AuthorizationTokenType token_type,
                            int32_t expires_in, std::string scopes) {
      refresh_in_flight = false;
      if (!result.Successful()) {
        const std::string detail = result.Error() + " " + result.ResponseBody();
        const std::string lowered = lower(detail);
        log_err("Token refresh failed: " + result.Error());
        const bool invalid = lowered.find("invalid_grant") != std::string::npos ||
                             lowered.find("invalid refresh") != std::string::npos ||
                             lowered.find("invalid_token") != std::string::npos;
        if (invalid) {
          log_err("Your authorization is no longer valid (revoked, expired, or account issue).");
          log_err("Re-authorize with: python3 cloud/auth.py");
          exit_code = 2;
          running.store(false);
        } else {
          log("Will retry token refresh in " +
              std::to_string(REFRESH_FAIL_COOLDOWN_MS / 1000) + "s.");
          refresh_requested = true;
          refresh_not_before_ms = steady_ms() + REFRESH_FAIL_COOLDOWN_MS;
        }
        return;
      }
      if (access_token.empty()) {
        log_err("Token refresh returned an empty access token.");
        refresh_requested = true;
        refresh_not_before_ms = steady_ms() + REFRESH_FAIL_COOLDOWN_MS;
        return;
      }
      refresh_requested = false;
      tokens.access_token = access_token;
      if (!refresh_token.empty()) tokens.refresh_token = refresh_token;
      if (token_type == discordpp::AuthorizationTokenType::Bearer) {
        tokens.token_type = "Bearer";
      }
      if (!scopes.empty()) tokens.scope = scopes;
      // If Discord omits expires_in, clear the stored expiry so the proactive
      // timer doesn't keep requesting refreshes in a loop.
      tokens.expires_at = expires_in > 0 ? now_sec() + expires_in : 0;
      try {
        save_tokens(tokens_path, tokens);
      } catch (const std::exception& e) {
        log_err(std::string("Could not save refreshed tokens: ") + e.what());
      }
      log("Access token refreshed" +
          (expires_in > 0 ? " (expires in " + std::to_string(expires_in) + "s)." : "."));
      apply_token_and_connect();
    });
  }

  void on_ready() {
    ready = true;
    log("Connected to Discord as your authorized user. Applying Rich Presence...");
    if (online_status) {
      client->SetOnlineStatus(*online_status, [](discordpp::ClientResult result) {
        if (!result.Successful()) {
          log_err("SetOnlineStatus failed: " + result.Error());
        }
      });
    }
    presence_pending = true;
    presence_logged_once = false;
  }

  void flush_presence_if_due() {
    if (!ready || !presence_pending) return;
    const int64_t now = steady_ms();
    if (last_presence_send_ms != 0 &&
        now - last_presence_send_ms < MIN_UPDATE_INTERVAL_MS) {
      return;
    }
    presence_pending = false;
    last_presence_send_ms = now;
    const bool first_or_changed = !presence_logged_once;
    auto activity = build_activity(cfg, start_ms);
    client->UpdateRichPresence(
        activity, [this, first_or_changed](discordpp::ClientResult result) {
          if (!result.Successful()) {
            log_err("Rich Presence update failed: " + result.Error());
            // Retry on the next allowed tick.
            presence_pending = true;
            return;
          }
          last_presence_ok_ms = steady_ms();
          if (first_or_changed) {
            log("Rich Presence is live. Press Ctrl+C to stop.");
            presence_logged_once = true;
          }
        });
  }

  void reload_config_if_changed() {
    const int64_t now = steady_ms();
    if (now < next_config_check_ms) return;
    next_config_check_ms = now + CONFIG_CHECK_MS;
    auto text = read_file(config_path);
    if (!text) return;  // file temporarily missing; keep last good config
    if (*text == last_config_text) return;
    last_config_text = *text;
    try {
      Config fresh = parse_config(*text);
      if (fresh.has_client_id && fresh.client_id != app_id) {
        throw ConfigError("\"client_id\" cannot be changed while the client is running");
      }
      fresh.client_id = app_id;
      fresh.has_client_id = true;
      cfg = fresh;
      log("Config reloaded from " + config_path + ".");
      if (ready) {
        presence_pending = true;
        presence_logged_once = false;
      }
    } catch (const std::exception& e) {
      log_err(std::string("Config error: ") + e.what() + " (keeping the current presence)");
    }
  }

  void tick() {
    const int64_t now = steady_ms();

    // Proactive refresh a few minutes before the access token expires.
    if (tokens.expires_at > 0 && tokens.refresh_token.size() > 0 &&
        tokens.expires_at <= now_sec() + PROACTIVE_REFRESH_WINDOW_SEC) {
      request_refresh("access token nearing expiry");
    }

    if (refresh_requested && !refresh_in_flight && now >= refresh_not_before_ms) {
      begin_refresh();
    }

    // Periodic re-send to recover if Discord drops the activity.
    if (ready && !presence_pending && last_presence_ok_ms != 0 &&
        now - last_presence_ok_ms >= PRESENCE_REFRESH_MS) {
      presence_pending = true;
      presence_logged_once = true;  // keepalive is silent unless it fails
    }

    flush_presence_if_due();
    reload_config_if_changed();
  }
};

struct Cli {
  std::string config_path = "presence.json";
  std::string tokens_path = "cloud/tokens.json";
  std::string client_id;
  std::optional<discordpp::StatusType> status;
  bool verbose = false;
};

void print_help() {
  std::cout <<
      "RPC-NT Cloud - headless Rich Presence with the Discord Social SDK\n"
      "\n"
      "Usage:\n"
      "  rpc-cloud [--config PATH] [--tokens PATH] [--status online|idle|dnd|invisible]\n"
      "            [--client-id ID] [--verbose]\n"
      "\n"
      "Options:\n"
      "  --config PATH   presence config JSON (default: presence.json)\n"
      "  --tokens PATH   OAuth tokens written by cloud/auth.py (default: cloud/tokens.json)\n"
      "  --client-id ID  override client_id from the config\n"
      "  --status NAME   also set your Discord status: online, idle, dnd, invisible\n"
      "  --verbose       print SDK info logs\n"
      "  -h, --help      show this help\n"
      "\n"
      "First-time setup (on the VPS):\n"
      "  1. Enable Discord Social SDK for your app in the Developer Portal and\n"
      "     download the C++ SDK into cloud/lib/discord_social_sdk.\n"
      "  2. Enable 'Public Client' on the app's OAuth2 page and add the redirect URI.\n"
      "  3. python3 cloud/auth.py     (opens Discord's authorize screen once)\n"
      "  4. Build cloud/ with CMake and run this binary.\n"
      "See cloud/README.md for the full walkthrough.\n";
}

bool parse_cli(int argc, char** argv, Cli& cli, std::string& error) {
  auto need_value = [&](int& i, std::string& out) -> bool {
    if (i + 1 >= argc) {
      error = std::string("missing value for ") + argv[i];
      return false;
    }
    out = argv[++i];
    return true;
  };
  for (int i = 1; i < argc; ++i) {
    std::string arg = argv[i];
    if (arg == "-h" || arg == "--help") {
      print_help();
      std::exit(0);
    } else if (arg == "--config") {
      if (!need_value(i, cli.config_path)) return false;
    } else if (arg == "--tokens") {
      if (!need_value(i, cli.tokens_path)) return false;
    } else if (arg == "--client-id") {
      if (!need_value(i, cli.client_id)) return false;
    } else if (arg == "--status") {
      std::string value;
      if (!need_value(i, value)) return false;
      value = lower(trim(value));
      if (value == "online") cli.status = discordpp::StatusType::Online;
      else if (value == "idle") cli.status = discordpp::StatusType::Idle;
      else if (value == "dnd") cli.status = discordpp::StatusType::Dnd;
      else if (value == "invisible") cli.status = discordpp::StatusType::Invisible;
      else {
        error = "--status must be one of: online, idle, dnd, invisible";
        return false;
      }
    } else if (arg == "--verbose") {
      cli.verbose = true;
    } else {
      error = "unknown option: " + arg;
      return false;
    }
  }
  return true;
}

}  // namespace

int main(int argc, char** argv) {
  Cli cli;
  std::string cli_error;
  if (!parse_cli(argc, argv, cli, cli_error)) {
    log_err(cli_error);
    std::cerr << "Run with --help for usage." << std::endl;
    return 2;
  }

  std::signal(SIGINT, signal_handler);
  std::signal(SIGTERM, signal_handler);

  App app;
  app.config_path = cli.config_path;
  app.tokens_path = cli.tokens_path;
  app.online_status = cli.status;
  app.start_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
                     std::chrono::system_clock::now().time_since_epoch())
                     .count();

  // Load config.
  auto config_text = read_file(app.config_path);
  if (!config_text) {
    log_err("Cannot read config file: " + app.config_path);
    log_err("Copy presence.example.json to presence.json and set your Application ID.");
    return 1;
  }
  try {
    app.cfg = parse_config(*config_text);
  } catch (const std::exception& e) {
    log_err(std::string("Config error: ") + e.what());
    return 1;
  }
  app.last_config_text = *config_text;

  uint64_t app_id = app.cfg.client_id;
  if (!cli.client_id.empty()) {
    try {
      const auto& cid = cli.client_id;
      if (cid.empty() || cid.find_first_not_of("0123456789") != std::string::npos) {
        throw std::invalid_argument("not numeric");
      }
      app_id = std::stoull(cid);
    } catch (...) {
      log_err("--client-id must be a numeric Discord Application ID.");
      return 1;
    }
  } else if (!app.cfg.has_client_id) {
    const char* env_id = std::getenv("DISCORD_CLIENT_ID");
    if (env_id && *env_id) {
      try {
        const std::string cid = trim(env_id);
        if (cid.find_first_not_of("0123456789") != std::string::npos) {
          throw std::invalid_argument("not numeric");
        }
        app_id = std::stoull(cid);
      } catch (...) {
        log_err("DISCORD_CLIENT_ID must be a numeric Discord Application ID.");
        return 1;
      }
    }
  }
  if (app_id == 0) {
    log_err("No client_id found. Set \"client_id\" in " + app.config_path +
            ", or pass --client-id / DISCORD_CLIENT_ID.");
    return 1;
  }
  app.app_id = app_id;
  app.cfg.client_id = app_id;
  app.cfg.has_client_id = true;

  // Load tokens.
  auto tokens_text = read_file(app.tokens_path);
  if (!tokens_text) {
    log_err("Cannot read tokens file: " + app.tokens_path);
    log_err("Authorize once with: python3 cloud/auth.py");
    return 1;
  }
  try {
    app.tokens = parse_tokens(*tokens_text);
  } catch (const std::exception& e) {
    log_err(std::string("Tokens error: ") + e.what());
    log_err("Re-run: python3 cloud/auth.py");
    return 1;
  }

  if (!app.tokens.client_id.empty() && app.tokens.client_id != std::to_string(app_id)) {
    log_err("cloud/tokens.json was issued for application " + app.tokens.client_id +
            ", but the config uses " + std::to_string(app_id) + ".");
    log_err("Use the matching application ID or re-run: python3 cloud/auth.py");
    return 1;
  }

  log("Starting headless Rich Presence (application " + std::to_string(app_id) + ").");

  app.client = std::make_shared<discordpp::Client>();
  if (cli.verbose) {
    app.client->AddLogCallback(
        [](auto message, auto severity) {
          std::cout << "[sdk][" << discordpp::EnumToString(severity) << "] " << message
                    << std::endl;
        },
        discordpp::LoggingSeverity::Info);
  } else {
    app.client->AddLogCallback(
        [](auto message, auto severity) {
          (void)severity;
          std::cerr << "[sdk] " << message << std::endl;
        },
        discordpp::LoggingSeverity::Error);
  }
  app.client->SetApplicationId(app_id);

  App* a = &app;
  app.client->SetStatusChangedCallback(
      [a](discordpp::Client::Status status, discordpp::Client::Error error,
          int32_t error_detail) {
    std::string line = "Connection status: " + discordpp::Client::StatusToString(status);
    if (error != discordpp::Client::Error::None) {
      line += " (error " + discordpp::Client::ErrorToString(error) +
              ", detail " + std::to_string(error_detail) + ")";
    }
    log(line);
    if (status == discordpp::Client::Status::Ready) {
      a->on_ready();
    } else {
      a->ready = false;
      if (error != discordpp::Client::Error::None &&
          status == discordpp::Client::Status::Disconnected) {
        // The SDK reconnects on its own for ordinary network blips
        // (Reconnecting). If the attempt ends in Disconnected, the token may
        // be expired/revoked, so rotate it and Connect again in the callback.
        a->request_refresh("connection error");
      }
    }
  });

  app.client->SetTokenExpirationCallback([a]() {
    a->request_refresh("token expiration callback");
  });

  const bool refresh_first = app.tokens.expires_at > 0 &&
                             app.tokens.expires_at <= now_sec() + PROACTIVE_REFRESH_WINDOW_SEC;
  if (refresh_first) {
    log("Saved access token is expired or about to expire; refreshing first...");
    app.begin_refresh();
  } else {
    app.apply_token_and_connect();
  }

  // Main loop: pump SDK callbacks and run periodic work.
  while (app.running.load() && !g_stop.load()) {
    discordpp::RunCallbacks();
    app.tick();
    std::this_thread::sleep_for(std::chrono::milliseconds(10));
  }

  log("Shutting down...");
  try {
    app.client->Disconnect();
    for (int i = 0; i < 50; ++i) {
      discordpp::RunCallbacks();
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
  } catch (...) {
    // Best-effort shutdown.
  }
  log("Stopped.");
  return app.exit_code;
}
