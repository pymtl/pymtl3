// Lightweight mock gem5 headers for standalone C++17 unit testing of
// PyMTL3 Gem5SimObjectPass outputs without requiring a full gem5 build.
#pragma once

#include <cstdint>
#include <list>
#include <utility>

namespace gem5 {

using Tick = uint64_t;
using Addr = uint64_t;
using Cycles = uint64_t;
using PortID = int;
using RequestorID = uint16_t;
using ContextID = int;

constexpr PortID InvalidPortID = -1;

struct AddrRange {
    Addr start_;
    Addr end_;
    AddrRange(Addr s = 0, Addr e = 0) : start_(s), end_(e) {}
    Addr start() const { return start_; }
    Addr end() const { return end_; }
    bool contains(Addr a) const { return a >= start_ && a < end_; }
};

using AddrRangeList = std::list<AddrRange>;

} // namespace gem5
