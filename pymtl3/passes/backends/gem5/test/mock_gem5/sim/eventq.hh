#pragma once
#include <functional>
#include <queue>
#include <string>
#include <vector>
#include "base/types.hh"

namespace gem5 {

struct EventFunctionWrapper {
    std::function<void()> fn;
    std::string desc;
    bool scheduled = false;
    EventFunctionWrapper(std::function<void()> f, std::string d)
        : fn(std::move(f)), desc(std::move(d)) {}
};

class MockEventQueue {
  public:
    static MockEventQueue &instance() {
        static MockEventQueue q;
        return q;
    }
    void reset() {
        now_ = 0;
        exited_ = false;
        exitReason_.clear();
        while (!pq_.empty()) pq_.pop();
    }
    Tick curTick() const { return now_; }
    void schedule(EventFunctionWrapper &ev, Tick when) {
        ev.scheduled = true;
        pq_.push({when, seq_++, &ev});
    }
    void exitLoop(const std::string &reason) {
        exited_ = true;
        exitReason_ = reason;
    }
    bool exited() const { return exited_; }
    const std::string &exitReason() const { return exitReason_; }

    void run(Tick maxTick = ~0ULL) {
        while (!pq_.empty() && !exited_) {
            auto item = pq_.top();
            if (item.when > maxTick) break;
            pq_.pop();
            now_ = item.when;
            item.ev->scheduled = false;
            item.ev->fn();
        }
    }

  private:
    struct Entry {
        Tick when;
        uint64_t seq;
        EventFunctionWrapper *ev;
        bool operator>(const Entry &o) const {
            return (when != o.when) ? (when > o.when) : (seq > o.seq);
        }
    };
    Tick now_ = 0;
    uint64_t seq_ = 0;
    bool exited_ = false;
    std::string exitReason_;
    std::priority_queue<Entry, std::vector<Entry>, std::greater<Entry>> pq_;
};

inline Tick curTick() { return MockEventQueue::instance().curTick(); }

} // namespace gem5
