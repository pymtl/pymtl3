#pragma once
#include "base/types.hh"

namespace gem5 {

class System {
  public:
    RequestorID getRequestorId(void *) { return nextId_++; }
  private:
    RequestorID nextId_ = 1;
};

} // namespace gem5
