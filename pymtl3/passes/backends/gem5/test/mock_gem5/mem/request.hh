#pragma once
#include <cstdint>
#include <memory>
#include "base/amo.hh"
#include "base/types.hh"

namespace gem5 {

class Request {
  public:
    using Flags = uint32_t;
    static constexpr Flags INST_FETCH       = 0x00000100;
    static constexpr Flags LLSC             = 0x00200000;
    static constexpr Flags CLEAN            = 0x00010000;
    static constexpr Flags INVALIDATE       = 0x00020000;
    static constexpr Flags DST_POC          = 0x00040000;
    static constexpr Flags ATOMIC_RETURN_OP = 0x40000000;

    Request(Addr paddr, unsigned size, Flags flags, RequestorID id)
        : paddr_(paddr), size_(size), flags_(flags), requestorId_(id) {}

    Request(Addr vaddr, unsigned size, Flags flags, RequestorID id,
            Addr /*pc*/, ContextID cid, AtomicOpFunctorPtr amo = nullptr)
        : paddr_(vaddr), size_(size), flags_(flags), requestorId_(id),
          contextId_(cid), amo_(std::move(amo)) {}

    void setPaddr(Addr p) { paddr_ = p; }
    Addr getPaddr() const { return paddr_; }
    unsigned getSize() const { return size_; }
    Flags getFlags() const { return flags_; }
    bool isInstFetch() const { return (flags_ & INST_FETCH) != 0; }
    bool isLLSC() const { return (flags_ & LLSC) != 0; }
    bool isCacheClean() const { return (flags_ & CLEAN) != 0; }
    bool isCacheInvalidate() const { return (flags_ & INVALIDATE) != 0; }
    bool isCacheMaintenance() const { return (flags_ & (CLEAN | INVALIDATE)) != 0; }
    bool isAtomicReturn() const { return (flags_ & ATOMIC_RETURN_OP) != 0; }
    RequestorID requestorId() const { return requestorId_; }
    void setContext(ContextID c) { contextId_ = c; }
    ContextID contextId() const { return contextId_; }
    void setExtraData(uint64_t v) { extraData_ = v; }
    uint64_t getExtraData() const { return extraData_; }
    AtomicOpFunctor *getAtomicOpFunctor() const { return amo_.get(); }

  private:
    Addr paddr_ = 0;
    unsigned size_ = 0;
    Flags flags_ = 0;
    RequestorID requestorId_ = 0;
    ContextID contextId_ = 0;
    uint64_t extraData_ = 0;
    AtomicOpFunctorPtr amo_;
};

using RequestPtr = std::shared_ptr<Request>;

} // namespace gem5
