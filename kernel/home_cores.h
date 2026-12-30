// SPDX-License-Identifier: GPL-3.0-or-later

// --home-cores: an opt-in experiment for the work SpringBoard does before the
// compositor has a frame to report. Only the deadline crosses process boundaries.
#pragma once

#include <fcntl.h>
#include <sched.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>

#include "cpu_topo.h"
#include "shm.h"

namespace idroid::home_cores {

inline std::atomic<uint32_t>* until;  // in the shared arena, null unless requested
constexpr uint32_t kLimitMs = 80;

inline uint32_t now_ms() {
  using namespace std::chrono;
  return duration_cast<milliseconds>(steady_clock::now().time_since_epoch()).count();
}

inline uint32_t remaining(uint32_t end, uint32_t now) {
  const uint32_t left = end - now;  // monotonic milliseconds wrap
  return end && left <= kLimitMs ? left : 0;
}

inline void begin() {
  if (!until) return;
  until->store(now_ms() + kLimitMs);
  shm::futex_wake_all(until);
}

inline void end() {
  if (until && until->load() && until->exchange(0)) shm::futex_wake_all(until);
}

inline bool choose(const cpu_topo::Info& info, const cpu_set_t& allowed, cpu_set_t* fast) {
  if (!info.heterogeneous) return false;
  CPU_AND(fast, &allowed, &info.p_mask);
  return CPU_COUNT(fast) >= 2 && !CPU_EQUAL(fast, &allowed);
}

// The leader's stored mask can still contain a temporarily inactive CPU
// which sched_getaffinity hides. /proc/self/status names the leader even
// when opened by the watcher. Never accept a partial line as a mask.
inline bool leader_mask(cpu_set_t* mask) {
  FILE* f = fopen("/proc/self/status", "re");
  if (!f) return false;
  constexpr char key[] = "Cpus_allowed_list:";
  char line[1024];
  int count = 0;
  CPU_ZERO(mask);
  while (fgets(line, sizeof line, f)) {
    if (strncmp(line, key, sizeof key - 1)) continue;
    if (strchr(line, '\n')) cpu_topo::parse_cpu_list(line + sizeof key - 1, mask, &count);
    break;
  }
  fclose(f);
  return count > 0;
}

inline long sys_read_cpu_scaling_max_khz(int cpu) {
  char path[96];
  snprintf(path, sizeof path, "/sys/devices/system/cpu/cpu%d/cpufreq/scaling_max_freq", cpu);
  const int fd = open(path, O_RDONLY | O_CLOEXEC);
  if (fd < 0) return 0;
  char buf[32];
  size_t len = 0;
  while (len < sizeof buf - 1) {
    const ssize_t n = read(fd, buf + len, sizeof buf - 1 - len);
    if (n > 0) {
      len += static_cast<size_t>(n);
    } else if (n == 0) {
      break;
    } else if (errno != EINTR) {
      close(fd);
      return 0;
    }
  }
  close(fd);
  if (len == 0) return 0;
  buf[len] = '\0';
  char* end = nullptr;
  const long khz = strtol(buf, &end, 10);
  return (end != buf && khz > 0) ? khz : 0;
}

// Guard against vendor thermal/power caps that throttle the prime/P cluster at or below the
// remaining allowed cores (e.g., 2668 MHz on prime vs 2745 MHz on performance cores): when both
// sets report live scaling_max_freq and `fast` is not faster than `other`, keep the full mask
// instead of pinning work onto fewer, slower cores. Unreadable sysfs stays permissive.
inline bool sys_p_faster_now(const cpu_set_t& fast, const cpu_set_t& other) {
  long fast_max = 0, other_max = 0;
  for (int c = 0; c < CPU_SETSIZE; ++c) {
    const bool in_fast = CPU_ISSET(c, &fast);
    const bool in_other = CPU_ISSET(c, &other);
    if (!in_fast && !in_other) continue;
    const long khz = sys_read_cpu_scaling_max_khz(c);
    if (khz <= 0) continue;
    if (in_fast && khz > fast_max) fast_max = khz;
    if (in_other && khz > other_max) other_max = khz;
  }
  return !(fast_max > 0 && other_max > 0 && fast_max <= other_max);
}

struct Affinity {
  int (*get)(pid_t, size_t, cpu_set_t*) = sched_getaffinity;
  int (*set)(pid_t, size_t, const cpu_set_t*) = sched_setaffinity;
  bool (*stored)(cpu_set_t*) = leader_mask;
  bool (*p_faster_now)(const cpu_set_t& fast, const cpu_set_t& other) = sys_p_faster_now;
};

struct Placement {
  std::mutex lock;
  const pid_t main = getpid();
  pid_t watcher = 0;
  cpu_set_t saved{}, requested_fast{}, installed{};
  bool enabled = true, placed = false, partial = false;

  // A successful affinity write can drop inactive CPUs from the stored
  // mask. Only adopt that exact intersection, corroborated by the unplaced
  // watcher. An arbitrary subset could be another caller's restriction.
  bool clipped(const Affinity& sys, const cpu_set_t& requested) {
    cpu_set_t current{}, available{}, expected{};
    if (sys.get(main, sizeof current, &current) || CPU_EQUAL(&current, &requested) ||
        sys.get(watcher, sizeof available, &available))
      return false;
    CPU_AND(&expected, &requested, &available);
    if (!CPU_EQUAL(&expected, &current) || !sys.stored(&current) || !CPU_EQUAL(&expected, &current))
      return false;
    installed = current;
    return true;
  }

  void start(const cpu_topo::Info& info, const Affinity& sys = {}) {
    if (!enabled || placed) return;
    cpu_set_t allowed{}, fast{};
    if (sys.get(main, sizeof allowed, &allowed) || !choose(info, allowed, &fast)) return;
    cpu_set_t other{};
    CPU_XOR(&other, &allowed, &fast);
    if (sys.p_faster_now && !sys.p_faster_now(fast, other)) return;
    cpu_set_t original = allowed;
    if (!CPU_EQUAL(&allowed, &info.all_mask) || partial) {
      // Do not permanently lose a CPU that was already inactive at touch down.
      cpu_set_t raw{}, common{};
      if (!sys.stored(&raw)) return;
      CPU_AND(&common, &allowed, &raw);
      if (!CPU_EQUAL(&common, &allowed)) return;
      original = partial && CPU_EQUAL(&installed, &raw) ? saved : raw;
    }
    if (sys.set(main, sizeof fast, &fast)) return;
    saved = original;
    requested_fast = installed = fast;
    placed = true;
    partial = false;
    if (clipped(sys, fast) && CPU_COUNT(&installed) < 2) restore(sys);
  }

  void restore(const Affinity& sys = {}) {
    if (!placed && !partial) return;
    cpu_set_t current{};
    // An external change, even one hidden by an inactive CPU, takes
    // precedence. Never retry a clipped write on effective affinity alone.
    // A failed read does not establish a change. Keep a pending restore
    // for the next timed check without writing on this one.
    if (!sys.stored(&current) && (partial || sys.get(main, sizeof current, &current))) return;
    // Android can reinstate our exact request after initially storing a
    // clipped mask. Recognize both while placed, never an arbitrary subset.
    if (!CPU_EQUAL(&current, &installed) && !(placed && CPU_EQUAL(&current, &requested_fast))) {
      placed = partial = false;
      return;
    }
    if (partial) {
      cpu_set_t available{}, common{};
      if (sys.get(watcher, sizeof available, &available)) return;
      CPU_AND(&common, &saved, &available);
      if (!CPU_EQUAL(&common, &saved)) return;
    }
    if (sys.set(main, sizeof saved, &saved)) {
      logf("home-cores: cannot restore affinity (errno %d)", errno);
      return;
    }
    placed = false;
    partial = clipped(sys, saved);
  }
};

// Process lifetime, like the watcher. An exec in the same Linux process can
// leave host threads running, so disable the old placement on an image change.
inline std::atomic<Placement*> owner;
inline bool needs_watcher(bool selected) {
  auto* p = owner.load();
  if (!p || p->main != getpid()) return selected && gettid() == getpid();
  std::lock_guard guard(p->lock);
  p->enabled = selected;
  if (!selected) {
    p->restore();
    p->partial = false;  // Do not retry a previous image restore after exec.
  }
  return false;
}

// A child inherits its creator's affinity. End the placement before cloning
// a thread or process and keep the watcher out until creation has finished.
inline std::unique_lock<std::mutex> before_clone() {
  auto* p = owner.load();
  if (!p || p->main != gettid()) return {};
  std::unique_lock guard(p->lock);
  p->restore();
  return guard;
}

// Sleep in SpringBoard itself. Only a clipped restore needs timed wakeups.
// Recheck during the gesture, then back off to one check per 5.12 s if
// a CPU stays unavailable. A new touch interrupts this same futex wait.
inline void* watch(void* arg) {
  auto& p = *static_cast<Placement*>(arg);
  const pid_t tid = gettid();
  int64_t retry_ms = 0;
  unsigned short_checks = 0;
  for (;;) {
    uint32_t end = until->load();
    if (!end) {
      if (!shm::wait_raw(until, 0, retry_ms ? retry_ms * 1000000 : -1)) {
        std::lock_guard guard(p.lock);
        if (!until->load() && p.partial) p.restore();
        if (!p.partial)
          retry_ms = 0;
        else if (retry_ms == 80 && short_checks < 20)
          ++short_checks;
        else if (retry_ms < 5120)
          retry_ms *= 2;
      }
      continue;
    }
    {
      std::lock_guard guard(p.lock);
      p.watcher = tid;
      if (remaining(end, now_ms()) && until->load() == end) p.start(cpu_topo::info());
    }
    while (until->load() == end) {
      uint32_t left = remaining(end, now_ms());
      if (!left) break;
      shm::wait_raw(until, end, left * 1000000LL);
    }
    std::lock_guard guard(p.lock);
    p.restore();
    short_checks = 0;
    retry_ms = p.partial ? 20 : 0;
    until->compare_exchange_strong(end, 0);
  }
}

}  // namespace idroid::home_cores
