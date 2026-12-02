#include "ghostdb/thread_pool.h"

namespace ghostdb {

ThreadPool::ThreadPool(size_t nthreads) {
  for (size_t i = 0; i < nthreads; ++i) threads_.emplace_back([this, i] { worker(i); });
}

ThreadPool::~ThreadPool() {
  {
    std::lock_guard<std::mutex> g(mu_);
    stop_ = true;
  }
  cv_.notify_all();
  for (auto& t : threads_) t.join();
}

void ThreadPool::run_items(size_t slot) {
  for (;;) {
    size_t i = next_.fetch_add(1, std::memory_order_relaxed);
    if (i >= n_) break;
    (*fn_)(slot, i);
  }
}

void ThreadPool::worker(size_t slot) {
  uint64_t seen = 0;
  for (;;) {
    {
      std::unique_lock<std::mutex> lk(mu_);
      cv_.wait(lk, [&] { return stop_ || generation_ != seen; });
      if (stop_) return;
      seen = generation_;
    }
    run_items(slot);
    {
      std::lock_guard<std::mutex> g(mu_);
      if (--active_ == 0) done_cv_.notify_all();
    }
  }
}

void ThreadPool::parallel_for(size_t n, const std::function<void(size_t, size_t)>& fn) {
  if (n == 0) return;
  std::lock_guard<std::mutex> job(job_mu_);
  if (threads_.empty() || n == 1) {
    for (size_t i = 0; i < n; ++i) fn(threads_.size(), i);
    return;
  }
  {
    std::lock_guard<std::mutex> g(mu_);
    fn_ = &fn;
    n_ = n;
    next_.store(0);
    active_ = threads_.size();
    ++generation_;
  }
  cv_.notify_all();
  run_items(threads_.size());
  std::unique_lock<std::mutex> lk(mu_);
  done_cv_.wait(lk, [&] { return active_ == 0; });
  fn_ = nullptr;
}

}  // namespace ghostdb
