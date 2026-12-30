// SPDX-License-Identifier: GPL-3.0-or-later

// Unit tests for ShmRpc shared-memory completion futex state and helpers.
#include <sys/mman.h>
#include <sys/socket.h>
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

int64_t now_us() {
  using namespace std::chrono;
  return duration_cast<microseconds>(steady_clock::now().time_since_epoch()).count();
}

int64_t now_ms() { return now_us() / 1000; }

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
  // Bound post-publish latency strictly below the 50 ms futex timeout so removing
  // shm_rpc_wake_completion() reliably fails this test.
  {
    shm_rpc_init(rpc);
    std::atomic<bool> wake_reported{false};
    std::atomic<int64_t> fired_us{0};
    std::thread notifier([&] {
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
      fired_us.store(now_us(), std::memory_order_release);
      const bool need = shm_rpc_publish_completion(rpc, 42);
      wake_reported.store(need, std::memory_order_release);
      if (need) shm_rpc_wake_completion(rpc);
    });
    uint64_t out = 0;
    const int64_t t0_us = now_us();
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    const int64_t wake_us = now_us();
    notifier.join();
    const int64_t total_us = wake_us - t0_us;
    const int64_t post_us = wake_us - fired_us.load(std::memory_order_acquire);
    check(ok && out == 42 && wake_reported.load() && rpc->comp_waiters.load() == 0 &&
              total_us >= 5000 && total_us < 40000 && post_us < 25000,
          "delayed publish+wake wakes futex waiter promptly (well below 50 ms timeout)");
  }

  // 5) shm_rpc_close aborts a sleeping waiter cleanly, well below the 50 ms timeout.
  {
    shm_rpc_init(rpc);
    std::atomic<int64_t> fired_us{0};
    std::thread closer([&] {
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
      fired_us.store(now_us(), std::memory_order_release);
      shm_rpc_close(rpc);
    });
    uint64_t out = 99;
    const int64_t t0_us = now_us();
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    const int64_t wake_us = now_us();
    closer.join();
    const int64_t total_us = wake_us - t0_us;
    const int64_t post_us = wake_us - fired_us.load(std::memory_order_acquire);
    check(!ok && out == 0 && rpc->comp_waiters.load() == 0 &&
              total_us < 40000 && post_us < 25000,
          "shm_rpc_close aborts sleeping waiter cleanly (well below 50 ms timeout)");
  }

  // 6) Already-closed rpc returns false immediately.
  {
    uint64_t out = 99;
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; });
    check(!ok && out == 0 && rpc->comp_waiters.load() == 0, "closed rpc returns false immediately");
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
    check(!ok && out == 0 && rpc->comp_waiters.load() == 0, "stopping predicate aborts waiter cleanly");
  }

  // 8) Closed companion peer_fd aborts waiter via shm_rpc_peer_gone.
  {
    shm_rpc_init(rpc);
    int sp[2] = {-1, -1};
    check(socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sp) == 0,
          "socketpair for peer_fd test");
    std::thread peer_closer([&] {
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
      close(sp[1]);
    });
    uint64_t out = 99;
    const int64_t t0_us = now_us();
    const bool ok = shm_rpc_wait_completions(rpc, 0, &out, [] { return false; }, sp[0]);
    const int64_t elapsed_us = now_us() - t0_us;
    peer_closer.join();
    close(sp[0]);
    check(!ok && out == 0 && rpc->comp_waiters.load() == 0 && elapsed_us < 200000,
          "closed peer_fd aborts waiter via shm_rpc_peer_gone");
  }

  // 9) Multi-iteration concurrent Dekker stress test: zero missed wakes and low wake latency.
  {
    shm_rpc_init(rpc);
    constexpr uint64_t kIters = 100;
    uint64_t seen = 0;
    int64_t max_post_us = 0;
    bool stress_ok = true;
    std::atomic<uint64_t> ready_iter{0};
    std::atomic<int64_t> fired_us{0};
    std::thread notifier([&] {
      for (uint64_t i = 1; i <= kIters; ++i) {
        while (ready_iter.load(std::memory_order_acquire) < i) shm_rpc_pause();
        if ((i % 3) == 0) std::this_thread::sleep_for(std::chrono::microseconds(300));
        else if ((i % 3) == 1) std::this_thread::sleep_for(std::chrono::microseconds(10));
        fired_us.store(now_us(), std::memory_order_release);
        shm_rpc_notify_completion(rpc, i);
      }
    });
    for (uint64_t i = 1; i <= kIters; ++i) {
      ready_iter.store(i, std::memory_order_release);
      uint64_t out = 0;
      const bool ok = shm_rpc_wait_completions(rpc, seen, &out, [] { return false; });
      const int64_t post_us = now_us() - fired_us.load(std::memory_order_acquire);
      if (post_us > max_post_us) max_post_us = post_us;
      if (!ok || out != i || post_us >= 25000 || rpc->comp_waiters.load() != 0) {
        stress_ok = false;
        printf("  stress iter %llu failed: ok=%d out=%llu post_us=%lld waiters=%u\n",
               static_cast<unsigned long long>(i), ok ? 1 : 0, static_cast<unsigned long long>(out),
               static_cast<long long>(post_us), rpc->comp_waiters.load());
        break;
      }
      seen = out;
    }
    notifier.join();
    check(stress_ok && max_post_us < 25000,
          "100-iteration Dekker stress test has zero missed wakes and < 25 ms wake latency");
  }

  munmap(mapped, sizeof(ShmRpc));
  printf("shmcompletiontest: %s\n", failures ? "FAILED" : "all ok");
  return failures ? 1 : 0;
}
