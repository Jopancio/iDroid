// SPDX-License-Identifier: GPL-3.0-or-later

// Unit tests for ShmRpc shared-memory completion futex state and helpers.
#include <sys/mman.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <thread>

#include "gpu_shm_rpc.h"

static_assert(offsetof(idroid::gpulink::ShmRpc, req_ring) == 4096,
              "ShmRpc req_ring must stay at offset 4096");
static_assert(offsetof(idroid::gpulink::ShmRpc, comp_wakes) == 256,
              "comp_wakes must sit at cache line 4");
static_assert(offsetof(idroid::gpulink::ShmRpc, comp_futex_seq) == 264);
static_assert(offsetof(idroid::gpulink::ShmRpc, comp_waiters) == 268);
static_assert(offsetof(idroid::gpulink::ShmRpcWatch, base) == 0);
static_assert((sizeof(idroid::gpulink::ShmRpc) % 4096) == 0);
static_assert((sizeof(idroid::gpulink::ShmRpcWatch) % 4096) == 0);

using namespace idroid::gpulink;

namespace {

int failures = 0;

void check(bool ok, const char* label) {
  printf("%s %s\n", ok ? "ok" : "FAIL", label);
  if (!ok) ++failures;
}

int64_t now_ms() {
  using namespace std::chrono;
  return duration_cast<milliseconds>(steady_clock::now().time_since_epoch()).count();
}

}  // namespace

int main() {
  const int fd = memfd_create("shmcompletiontest", MFD_CLOEXEC);
  if (fd < 0 || ftruncate(fd, static_cast<off_t>(sizeof(ShmRpc))) != 0) {
    perror("memfd_create/ftruncate");
    return 1;
  }
  void* mapped = mmap(nullptr, sizeof(ShmRpc), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  close(fd);
  if (mapped == MAP_FAILED) {
    perror("mmap");
    return 1;
  }
  auto* rpc = static_cast<ShmRpc*>(mapped);

  // 1) Initialization zeroes completion fields.
  shm_rpc_init(rpc);
  check(rpc->comp_wakes.load() == 0 && rpc->comp_futex_seq.load() == 0 &&
            rpc->comp_waiters.load() == 0,
        "shm_rpc_init zeroes completion futex fields");

  // 2) Already ahead returns immediately without sleeping.
  {
    const bool need_wake = shm_rpc_publish_completion(rpc, 7);
    check(!need_wake, "publish without waiters reports no wake needed");
    uint64_t out = 0;
    const int64_t t0 = now_ms();
    const bool ok = shm_rpc_wait_completions(rpc, 3, &out, [] { return false; });
    check(ok && out == 7 && now_ms() - t0 < 50,
          "already-ahead comp_wakes returns immediately");
  }

  // 3) Wake during active spin (5 us delay < 20 us spin window).
  {
    shm_rpc_init(rpc);
    std::thread notifier([&] {
      std::this_thread::sleep_for(std::chrono::microseconds(5));
      shm_rpc_notify_completion(rpc, 11);
    });
    uint64_t out = 0;
    const int64_t t0 = now_ms();
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    notifier.join();
    check(ok && out == 11 && now_ms() - t0 < 50,
          "completion during active spin wakes promptly");
  }

  // 4) Wake during futex wait (10 ms delay >> 20 us spin window).
  {
    shm_rpc_init(rpc);
    std::atomic<bool> wake_reported{false};
    std::thread notifier([&] {
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
      const bool need = shm_rpc_publish_completion(rpc, 42);
      wake_reported.store(need, std::memory_order_release);
      if (need) shm_rpc_wake_completion(rpc);
    });
    uint64_t out = 0;
    const int64_t t0 = now_ms();
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    const int64_t elapsed = now_ms() - t0;
    notifier.join();
    check(ok && out == 42 && wake_reported.load() && elapsed >= 5 && elapsed < 200,
          "delayed publish+wake wakes futex waiter promptly");
  }

  // 5) shm_rpc_close aborts a sleeping waiter cleanly.
  {
    shm_rpc_init(rpc);
    std::thread closer([&] {
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
      shm_rpc_close(rpc);
    });
    uint64_t out = 99;
    const int64_t t0 = now_ms();
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    const int64_t elapsed = now_ms() - t0;
    closer.join();
    check(!ok && out == 0 && elapsed < 200,
          "shm_rpc_close aborts sleeping waiter cleanly");
  }

  // 6) Already-closed rpc returns false immediately.
  {
    uint64_t out = 99;
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    check(!ok && out == 0, "closed rpc returns false immediately");
  }

  // 7) Stopping predicate aborts waiter cleanly.
  {
    shm_rpc_init(rpc);
    std::atomic<bool> stop{false};
    std::thread stopper([&] {
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
      stop.store(true, std::memory_order_release);
    });
    uint64_t out = 99;
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [&] { return stop.load(); });
    stopper.join();
    check(!ok && out == 0, "stopping predicate aborts waiter cleanly");
  }

  munmap(mapped, sizeof(ShmRpc));
  printf("shmcompletiontest: %s\n", failures ? "FAILED" : "all ok");
  return failures ? 1 : 0;
}
