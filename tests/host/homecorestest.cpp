// SPDX-License-Identifier: GPL-3.0-or-later

#include <cstdio>
#include <initializer_list>

#include "cpu_topo.h"
#include "home_cores.h"
#include "launch_boost.h"

namespace idroid {
void logf(const char*, ...) {}
}  // namespace idroid

namespace cpu_topo = idroid::cpu_topo;
namespace home_cores = idroid::home_cores;
namespace launch_boost = idroid::launch_boost;

static int failures;

static void check(bool ok, const char* what) {
  printf("%s %s\n", ok ? "ok" : "FAIL", what);
  if (!ok) ++failures;
}

static cpu_topo::Policy make_policy(long max_khz, const char* list) {
  cpu_topo::Policy p{};
  p.max_khz = max_khz;
  CPU_ZERO(&p.mask);
  p.count = 0;
  cpu_topo::parse_cpu_list(list, &p.mask, &p.count);
  return p;
}

static cpu_set_t make_mask(std::initializer_list<int> cpus) {
  cpu_set_t s{};
  CPU_ZERO(&s);
  for (int c : cpus) CPU_SET(c, &s);
  return s;
}

static bool has_exact_cpus(const cpu_set_t& set, std::initializer_list<int> want) {
  if (CPU_COUNT(&set) != static_cast<int>(want.size())) return false;
  for (int c : want) {
    if (!CPU_ISSET(c, &set)) return false;
  }
  return true;
}

int main() {
  static_assert(launch_boost::kLimitMs == 5000, "cold-launch boost window should be 5000 ms");
  check(launch_boost::kLimitMs == 5000, "launch_boost::kLimitMs == 5000");
  check(launch_boost::kLimitNs == 5000LL * 1000000LL, "launch_boost::kLimitNs == 5s in ns");

  struct Fake {
    cpu_set_t mask{};
    cpu_set_t online{};
    int set_calls = 0;
    int p_faster_calls = 0;
    bool p_faster = true;
    bool clip_on_set = false;
    cpu_set_t seen_fast{};
    cpu_set_t seen_other{};
  };
  static Fake fake;

  const cpu_topo::Policy p44[] = {
      make_policy(1800000, "0-3"),
      make_policy(3000000, "4-7"),
  };
  const cpu_topo::Info het44 = cpu_topo::classify(8, p44, 2);

  home_cores::Affinity sys{
      [](pid_t tid, size_t, cpu_set_t* m) {
        cpu_set_t eff{};
        CPU_AND(&eff, &fake.mask, &fake.online);
        *m = tid == -1 ? fake.online : eff;
        return 0;
      },
      [](pid_t, size_t, const cpu_set_t* m) {
        if (fake.clip_on_set) {
          CPU_AND(&fake.mask, m, &fake.online);
        } else {
          fake.mask = *m;
        }
        ++fake.set_calls;
        return 0;
      },
      [](cpu_set_t* m) {
        *m = fake.mask;
        return true;
      },
      [](const cpu_set_t& fast, const cpu_set_t& other) {
        ++fake.p_faster_calls;
        fake.seen_fast = fast;
        fake.seen_other = other;
        return fake.p_faster;
      }};

  // 1. Thermal guard blocks pinning when p_faster_now returns false.
  {
    home_cores::Placement home;
    home.watcher = -1;
    fake.mask = het44.all_mask;
    fake.online = het44.all_mask;
    fake.set_calls = 0;
    fake.p_faster_calls = 0;
    fake.p_faster = false;
    fake.clip_on_set = false;

    home.start(het44, sys);
    check(fake.p_faster_calls == 1, "start() invokes p_faster_now guard");
    check(has_exact_cpus(fake.seen_fast, {4, 5, 6, 7}) &&
              has_exact_cpus(fake.seen_other, {0, 1, 2, 3}),
          "p_faster_now receives fast P-cores and complementary allowed cores");
    check(!home.placed && fake.set_calls == 0 && CPU_EQUAL(&fake.mask, &het44.all_mask),
          "start() skips pinning when p_faster_now returns false");
  }

  // 2. Thermal guard allows pinning when p_faster_now returns true, and restore() restores full mask.
  {
    home_cores::Placement home;
    home.watcher = -1;
    fake.mask = het44.all_mask;
    fake.online = het44.all_mask;
    fake.set_calls = 0;
    fake.p_faster_calls = 0;
    fake.p_faster = true;
    fake.clip_on_set = false;

    home.start(het44, sys);
    check(fake.p_faster_calls == 1 && home.placed && fake.set_calls == 1 &&
              has_exact_cpus(fake.mask, {4, 5, 6, 7}),
          "start() pins to P-cores when p_faster_now returns true");

    home.restore(sys);
    check(!home.placed && fake.set_calls == 2 && CPU_EQUAL(&fake.mask, &het44.all_mask),
          "restore() restores full mask after thermal-guarded placement");
  }

  // 3. Partial restore state is preserved when p_faster_now rejects a new touch.
  {
    home_cores::Placement home;
    home.watcher = -1;
    fake.mask = het44.all_mask;
    fake.online = het44.all_mask;
    fake.p_faster = true;
    fake.clip_on_set = false;
    home.start(het44, sys);
    const cpu_set_t reduced = make_mask({0, 1, 2, 3, 4, 5, 6});
    fake.online = reduced;
    fake.clip_on_set = true;
    home.restore(sys);
    check(!home.placed && home.partial && CPU_EQUAL(&fake.mask, &reduced),
          "setup: clipped restore leaves partial state pending");

    fake.p_faster = false;
    const int sets_before = fake.set_calls;
    home.start(het44, sys);
    check(!home.placed && home.partial && fake.set_calls == sets_before &&
              CPU_EQUAL(&home.saved, &het44.all_mask),
          "start() preserves pending partial restore when p_faster_now returns false");

    fake.online = het44.all_mask;
    fake.clip_on_set = false;
    home.restore(sys);
    check(!home.partial && CPU_EQUAL(&fake.mask, &het44.all_mask),
          "pending partial restore still completes after rejected touch");
  }

  printf("homecorestest: %s\n", failures == 0 ? "PASS" : "FAIL");
  return failures == 0 ? 0 : 1;
}
