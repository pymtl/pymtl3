#pragma once
#include <string>
#include "sim/eventq.hh"

namespace gem5 {

inline void exitSimLoop(const std::string &msg, int /*code*/ = 0) {
    MockEventQueue::instance().exitLoop(msg);
}

} // namespace gem5
