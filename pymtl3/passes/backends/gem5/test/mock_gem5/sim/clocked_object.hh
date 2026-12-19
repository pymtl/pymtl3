#pragma once
#include <string>
#include "base/logging.hh"
#include "base/types.hh"
#include "mem/port.hh"
#include "sim/eventq.hh"

namespace gem5 {

struct ClockedObjectParams {
    std::string name = "mock_simobj";
    Tick clockPeriod = 1000;
};

class ClockedObject {
  public:
    explicit ClockedObject(const ClockedObjectParams &p)
        : name_(p.name), clockPeriod_(p.clockPeriod) {}
    virtual ~ClockedObject() = default;

    virtual void init() {}
    virtual void startup() {}
    virtual Port &getPort(const std::string &if_name, PortID /*idx*/ = InvalidPortID) {
        panic("Unknown port %s", if_name);
    }

    const std::string &name() const { return name_; }
    Tick clockPeriod() const { return clockPeriod_; }
    Tick clockEdge(Cycles c) const { return curTick() + c * clockPeriod_; }
    void schedule(EventFunctionWrapper &ev, Tick when) {
        MockEventQueue::instance().schedule(ev, when);
    }

  private:
    std::string name_;
    Tick clockPeriod_;
};

} // namespace gem5
