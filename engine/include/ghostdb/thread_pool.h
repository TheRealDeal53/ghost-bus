// Fixed-size thread pool with a blocking parallel_for. The calling thread
// participates as worker `size()`; work items are claimed with an atomic
// counter so fast workers steal remaining blocks from slow ones.
#pragma once
#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <functional>
#include <mutex>
#include <thread>
#include <vector>

namespace ghostdb {

class ThreadPool {
 public:
  explicit ThreadPool(size_t nthreads);
  ~ThreadPool();
  ThreadPool(const ThreadPool&) = delete;
  ThreadPool& operator=(const ThreadPool&) = delete;

  // Number of worker slots available to fn (pool threads + caller).
  size_t slots() const { return threads_.size() + 1; }
  // fn(slot, item) for item in [0, n). Blocks until all items are done.
  void parallel_for(size_t n, const std::function<void(size_t, size_t)>& fn);

 private:
  void worker(size_t slot);
  void run_items(size_t slot);

  std::vector<std::thread> threads_;
  std::mutex job_mu_;  // serialises parallel_for calls
  std::mutex mu_;
  std::condition_variable cv_, done_cv_;
  const std::function<void(size_t, size_t)>* fn_ = nullptr;
  size_t n_ = 0;
  std::atomic<size_t> next_{0};
  size_t active_ = 0;
  uint64_t generation_ = 0;
  bool stop_ = false;
};

}  // namespace ghostdb
