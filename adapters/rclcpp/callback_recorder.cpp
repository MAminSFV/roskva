// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Callback threads enqueue fixed-size completion records. A worker owns the socket.
#include "callback_recorder.hpp"

#include <array>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <map>
#include <filesystem>
#include <fstream>
#include <utility>
#include <stdexcept>
#include <string>
#include <thread>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <process.h>
#include <windows.h>
#else
#include <arpa/inet.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

namespace roskva_native {
namespace {
using namespace std::chrono_literals;

#ifdef _WIN32
using Socket = SOCKET;
constexpr Socket invalid = INVALID_SOCKET;
void close_socket(Socket fd) { closesocket(fd); }
#else
using Socket = int;
constexpr Socket invalid = -1;
void close_socket(Socket fd) { close(fd); }
#endif

struct Record {
  const char *kind;
  const char *delivery;
  char entity[256];
  std::int64_t wall_ns;
  std::int64_t duration_ns;
  std::int64_t delay_ns;
  bool error;
  std::weak_ptr<const void> owner;
};

struct Shutdown {
  std::atomic<bool> requested{false};
  std::chrono::steady_clock::time_point until{};

  void begin() noexcept {
    until = std::chrono::steady_clock::now() + 500ms;
    requested.store(true);
  }

  bool expired() const noexcept {
    return requested.load() && std::chrono::steady_clock::now() >= until;
  }
};

// Send/receive timeouts alone do not portably bound a blocking connect.
bool connect_loopback(Socket fd, sockaddr_in &addr) {
#ifdef _WIN32
  u_long mode = 1;
  if (ioctlsocket(fd, FIONBIO, &mode)) return false;
#else
  const int flags = fcntl(fd, F_GETFL);
  if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK)) return false;
#endif
  if (connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr))) {
    int error = 0;
#ifdef _WIN32
    if (WSAGetLastError() != WSAEWOULDBLOCK) return false;
    fd_set writable, failed;
    FD_ZERO(&writable);
    FD_ZERO(&failed);
    FD_SET(fd, &writable);
    FD_SET(fd, &failed);
    timeval timeout{0, 250000};
    int length = sizeof(error);
    if (select(0, nullptr, &writable, &failed, &timeout) <= 0 ||
        getsockopt(fd, SOL_SOCKET, SO_ERROR, reinterpret_cast<char *>(&error), &length) || error)
      return false;
#else
    if (errno != EINPROGRESS) return false;
    pollfd event{fd, POLLOUT, 0};
    socklen_t length = sizeof(error);
    if (poll(&event, 1, 250) <= 0 || getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) || error)
      return false;
#endif
  }
#ifdef _WIN32
  mode = 0;
  return !ioctlsocket(fd, FIONBIO, &mode);
#else
  return !fcntl(fd, F_SETFL, flags);
#endif
}

class Connection {
public:
  explicit Connection(const Shutdown &shutdown) : shutdown_(shutdown) {}
  ~Connection() { reset(); }

  void reset() {
    if (fd != invalid) {
      close_socket(fd);
      fd = invalid;
    }
  }

  bool open(std::uint16_t port, const std::string &token) {
    if (fd != invalid) return true;
    fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (fd == invalid) return false;
#ifdef _WIN32
    DWORD timeout = 250;
#else
    timeval timeout{0, 250000};
#endif
    const auto *option = reinterpret_cast<const char *>(&timeout);
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, option, sizeof(timeout)) ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, option, sizeof(timeout))) {
      reset();
      return false;
    }
#ifdef SO_NOSIGPIPE
    int one = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one))) {
      reset();
      return false;
    }
#endif
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(port);
    if (!connect_loopback(fd, addr) || !send_all(token)) {
      reset();
      return false;
    }
    for (const char expected : std::string("OK\n")) {
      char c;
      if (shutdown_.expired() || recv(fd, &c, 1, 0) != 1 || c != expected) {
        reset();
        return false;
      }
    }
    if (!send_all("{\"type\":\"health\",\"reason\":\"rclcpp_provider_ready\",\"count\":1}\n")) return false;
    // Frames on the previous connection had no end-to-end acknowledgement.
    if (had_session && !send_all("{\"type\":\"health\",\"reason\":\"producer_connection_gap\",\"count\":1}\n")) {
      return false;
    }
    had_session = true;
    return true;
  }

  bool send_all(const std::string &line) {
    std::size_t sent = 0;
    while (sent < line.size()) {
      if (shutdown_.expired()) {
        reset();
        return false;
      }
#ifdef MSG_NOSIGNAL
      constexpr int flags = MSG_NOSIGNAL;
#else
      constexpr int flags = 0;
#endif
      const auto n = send(fd, line.data() + sent, static_cast<int>(line.size() - sent), flags);
      if (n <= 0) {
        reset();
        return false;
      }
      sent += static_cast<std::size_t>(n);
    }
    return true;
  }

private:
  const Shutdown &shutdown_;
  Socket fd = invalid;
  bool had_session = false;
};

std::string json_name(const char *name) {
  // ROS resource names are ASCII. Preserve quotes/backslashes defensively.
  std::string result;
  for (; *name; ++name) {
    const unsigned char c = static_cast<unsigned char>(*name);
    if (c == '"' || c == '\\') result.push_back('\\');
    result.push_back(c >= 32 && c < 127 ? static_cast<char>(c) : '?');
  }
  return result;
}

// Qualification requests a report only inside a private runner-created directory.
void report_loaded_module(int pid) {
  const char *report = std::getenv("ROSKVA_NATIVE_REPORT");
  if (!report || !*report) return;
#ifdef _WIN32
  HMODULE module;
  wchar_t path[32768];
  if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                        reinterpret_cast<LPCWSTR>(&report_loaded_module), &module)) return;
  const auto n = GetModuleFileNameW(module, path, 32768);
  if (!n || n == 32768) return;
  std::filesystem::path loaded(path);
#else
  Dl_info info{};
  if (!dladdr(reinterpret_cast<const void *>(&report_loaded_module), &info) || !info.dli_fname) return;
  std::filesystem::path loaded(info.dli_fname);
#endif
  const auto utf8 = std::filesystem::canonical(loaded).u8string();
  std::ofstream out(std::filesystem::path(report), std::ios::binary);
  out << pid << '\n';
  out.write(reinterpret_cast<const char *>(utf8.data()), static_cast<std::streamsize>(utf8.size()));
}

struct Recorder {
  static constexpr std::uint32_t capacity = 512;
  // Low bits count slots reserved but not yet released by the single consumer.
  // The upper bits form a wrapping ticket. Capacity divides its modulus exactly.
  static constexpr std::uint32_t ticket_step = 1024;
  static constexpr std::uint32_t count_mask = ticket_step - 1;
  static_assert(std::atomic<std::uint32_t>::is_always_lock_free);
  static_assert(capacity < ticket_step && (capacity & (capacity - 1)) == 0);
  struct Slot {
    std::atomic<std::uint32_t> published{0};
    Record value{};
  };
  std::array<Slot, capacity> slots{};
  std::atomic<std::uint32_t> admission{0};
  std::uint32_t first = 0;  // Consumer-owned, always in [0, capacity).
  std::atomic<unsigned> dropped{0};
  Shutdown shutdown;
  std::atomic<bool> active{false};
  std::thread worker;
  std::int64_t deadline_ns = 0;

  ~Recorder() {
    if (!worker.joinable()) return;
    active.store(false);
    shutdown.begin();
    worker.join();
    const auto pending = admission.load() & count_mask;
    const auto lost = dropped.load();
    if (pending || lost) {
      std::fprintf(stderr, "roskva: native shutdown gap: queued=%u unreported_losses=%u "
                   "in_flight=unknown\n", static_cast<unsigned>(pending), lost);
    }
  }

  bool reserve(std::uint32_t &index) noexcept {
    // CAS compares capacity and tail together. Even if preempted across a full
    // ticket wrap, a matching state still guarantees room at this exact tail.
    auto state = admission.load(std::memory_order_relaxed);
    for (std::uint32_t attempt = 0; attempt < capacity; ++attempt) {
      if ((state & count_mask) == capacity) return false;
      const auto next = state + ticket_step + 1U;
      // Acquire reuses storage released by the worker's RMW on this same word.
      if (admission.compare_exchange_strong(
          state, next, std::memory_order_acquire, std::memory_order_relaxed)) {
        index = (state / ticket_step) % capacity;
        return true;
      }
    }
    // Bound the caller's work even if other threads continually change the queue.
    return false;
  }

  void publish(std::uint32_t index, const Record &record) noexcept {
    slots[index].value = record;
    slots[index].published.store(1, std::memory_order_release);
  }

  void append(const Record &record) noexcept {
    std::uint32_t index;
    if (!reserve(index)) {
      dropped.fetch_add(1, std::memory_order_relaxed);
      return;
    }
    publish(index, record);
  }

  bool pop(Record &record) {
    auto &slot = slots[first];
    // A delayed producer can hold the first ticket. Preserve FIFO until it publishes.
    if (!slot.published.load(std::memory_order_acquire)) return false;
    record = std::move(slot.value);
    slot.published.store(0, std::memory_order_relaxed);
    first = (first + 1) % capacity;
    admission.fetch_sub(1, std::memory_order_release);
    return true;
  }

  void run(std::uint16_t port, const std::string &token) {
#ifdef _WIN32
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa)) throw std::runtime_error("WSAStartup failed");
    struct Cleanup { ~Cleanup() { WSACleanup(); } } cleanup;
    const int pid = _getpid();
#else
    const int pid = getpid();
#endif
    try { report_loaded_module(pid); }
    catch (...) { std::fputs("roskva: loaded module evidence unavailable\n", stderr); }
    std::map<std::weak_ptr<const void>, std::uint64_t, std::owner_less<>> identities;
    std::uint64_t next_entity = 0;
    const auto now = std::chrono::system_clock::now().time_since_epoch();
    const std::string process = std::to_string(pid) + "-" +
      std::to_string(std::chrono::duration_cast<std::chrono::nanoseconds>(now).count());
    std::uint64_t invocation = 0;
    Connection connection(shutdown);
    for (;;) {
      if (shutdown.requested.load() &&
          (shutdown.expired() || (!(admission.load() & count_mask) && !dropped.load()))) break;
      if (!connection.open(port, token)) {
        if (!shutdown.expired()) std::this_thread::sleep_for(shutdown.requested.load() ? 10ms : 250ms);
        continue;
      }
      const auto lost = dropped.exchange(0);
      if (lost && !connection.send_all("{\"type\":\"health\",\"reason\":\"native_capture_loss\",\"count\":" +
                                       std::to_string(lost) + "}\n")) {
        dropped.fetch_add(lost);
        continue;
      }
      Record r{};
      if (!pop(r)) {
        std::this_thread::sleep_for(5ms);
        continue;
      }
      std::string line = "{\"type\":\"callback\",\"runtime\":\"rclcpp\",\"boundary\":\"dispatch\",\"kind\":\"";
      line += r.kind;
      line += "\",\"delivery\":\"" + std::string(r.delivery) + "\",\"entity\":\"" + json_name(r.entity);
      line += "\",\"process\":\"" + process + "\",\"invocation\":\"" + std::to_string(++invocation);
      line += "\",\"outcome\":\"" + std::string(r.error ? "error" : "unknown");
      line += "\",\"duration_ns\":" + std::to_string(r.duration_ns);
      if (r.delay_ns >= 0) {
        line += ",\"timer\":{\"start_delay_ns\":" + std::to_string(r.delay_ns);
        if (deadline_ns > 0) line += ",\"deadline_ns\":" + std::to_string(deadline_ns);
        line += "}";
      }
      std::weak_ptr<const void> empty;
      if (r.owner.owner_before(empty) || empty.owner_before(r.owner)) {
        auto found = identities.find(r.owner);
        if (found == identities.end()) {
          if (identities.size() >= 1024) {
            for (auto it = identities.begin(); it != identities.end();) {
              if (it->first.expired()) it = identities.erase(it);
              else ++it;
            }
          }
          if (identities.size() < 1024) {
            found = identities.emplace(r.owner, ++next_entity).first;
          }
        }
        if (found != identities.end()) {
          line += ",\"entity_instance\":\"" + std::to_string(found->second) + "\"";
        }
      }
      line += ",\"start_unix_ns\":" + (r.wall_ns > 0 ? std::to_string(r.wall_ns) : "null") + "}\n";
      if (!connection.send_all(line)) dropped.fetch_add(1);
    }
  }
};

Recorder &recorder() {
  static Recorder instance;
  return instance;
}
}  // namespace

void prepare() noexcept {
  static std::once_flag once;
  try {
    std::call_once(once, [] {
      const char *token = std::getenv("ROSKVA_TOKEN");
      if (!token || !*token || std::strlen(token) > 256 || std::strpbrk(token, "\r\n")) return;
      std::uint16_t port = 43190;
      if (const char *value = std::getenv("ROSKVA_PORT")) {
        const auto end = value + std::strlen(value);
        const auto parsed = std::from_chars(value, end, port);
        if (parsed.ec != std::errc() || parsed.ptr != end || !port) return;
      }
      auto &sink = recorder();
      if (const char *value = std::getenv("ROSKVA_TIMER_DEADLINE_NS")) {
        const auto end = value + std::strlen(value);
        const auto parsed = std::from_chars(value, end, sink.deadline_ns);
        if (parsed.ec != std::errc() || parsed.ptr != end || sink.deadline_ns <= 0) {
          sink.deadline_ns = 0;
          std::fputs("roskva: invalid timer deadline, checks disabled\n", stderr);
        }
      }
      sink.active.store(true);
      sink.worker = std::thread([&sink, port, line = std::string(token) + "\n"] {
        try { sink.run(port, line); }
        catch (...) {
          sink.active.store(false);
          std::fputs("roskva: native export worker stopped\n", stderr);
        }
      });
    });
  } catch (...) {
    recorder().active.store(false);
    std::fputs("roskva: native capture unavailable\n", stderr);
  }
}

bool enabled() noexcept { return recorder().active.load(std::memory_order_relaxed); }

Dispatch::Dispatch(const char *kind, const char *entity, const char *delivery,
                   std::weak_ptr<const void> owner, std::int64_t release_ns) noexcept
: kind_(kind), entity_(entity), delivery_(delivery), owner_(std::move(owner)),
  recording_(enabled()), release_ns_(release_ns) {
  if (recording_) {
    exceptions_ = std::uncaught_exceptions();
    wall_ns_ = std::chrono::duration_cast<std::chrono::nanoseconds>(
      std::chrono::system_clock::now().time_since_epoch()).count();
    // Keep schedule arithmetic off the path from this stamp to the handler.
    start_ = std::chrono::steady_clock::now();
  }
}

Dispatch::~Dispatch() noexcept {
  if (!recording_) return;
  const auto stop = std::chrono::steady_clock::now();
  const auto wall_end = std::chrono::duration_cast<std::chrono::nanoseconds>(
    std::chrono::system_clock::now().time_since_epoch()).count();
  // Sample both clocks before touching the queue record. The same entry
  // sample ends delay and starts duration, even across a preemption.
  Record r{};
  r.duration_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(stop - start_).count();
  const auto entry = std::chrono::duration_cast<std::chrono::nanoseconds>(
    start_.time_since_epoch()).count();
  r.delay_ns = release_ns_ > 0 && release_ns_ <= entry ? entry - release_ns_ : -1;
  // A 5 ms anchor tolerance bounds placement; retain the monotonic duration on a step.
  if (wall_ns_ > 0 && wall_end >= wall_ns_ &&
      std::abs((wall_end - wall_ns_) - r.duration_ns) <= 5'000'000) r.wall_ns = wall_ns_;
  r.owner = owner_;
  r.kind = kind_;
  r.delivery = delivery_;
  r.error = std::uncaught_exceptions() > exceptions_;
  const char *name = entity_ ? entity_ : "";
  std::size_t n = 0;
  while (n < sizeof(r.entity) && name[n]) ++n;
  if (n == sizeof(r.entity)) {
    recorder().dropped.fetch_add(1, std::memory_order_relaxed);
    return;
  }
  std::memcpy(r.entity, name, n);
  recorder().append(r);
}

}  // namespace roskva_native
