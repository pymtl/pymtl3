#pragma once
#include <string>
#include "base/types.hh"
#include "mem/packet.hh"

namespace gem5 {

class Port {
  public:
    explicit Port(std::string n) : name_(std::move(n)) {}
    virtual ~Port() = default;
    const std::string &name() const { return name_; }
  private:
    std::string name_;
};

class ResponsePort;

class RequestPort : public Port {
  public:
    explicit RequestPort(std::string n) : Port(std::move(n)) {}
    void bind(ResponsePort *peer) { peer_ = peer; }
    bool isConnected() const { return peer_ != nullptr; }

    bool sendTimingReq(PacketPtr pkt);
    void sendFunctional(PacketPtr pkt);

    bool deliverTimingResp(PacketPtr pkt) { return recvTimingResp(pkt); }
    void deliverReqRetry() { recvReqRetry(); }

  protected:
    virtual bool recvTimingResp(PacketPtr pkt) = 0;
    virtual void recvReqRetry() = 0;

  private:
    ResponsePort *peer_ = nullptr;
};

class ResponsePort : public Port {
  public:
    explicit ResponsePort(std::string n) : Port(std::move(n)) {}
    void bind(RequestPort *peer) { peer_ = peer; }
    bool isConnected() const { return peer_ != nullptr; }
    void sendRangeChange() {}

    bool sendTimingResp(PacketPtr pkt) { return peer_->deliverTimingResp(pkt); }
    void sendRetryReq() { if (peer_) peer_->deliverReqRetry(); }

    virtual AddrRangeList getAddrRanges() const = 0;
    virtual Tick recvAtomic(PacketPtr pkt) = 0;
    virtual void recvFunctional(PacketPtr pkt) = 0;
    virtual bool recvTimingReq(PacketPtr pkt) = 0;
    virtual void recvRespRetry() = 0;

  private:
    RequestPort *peer_ = nullptr;
};

inline bool RequestPort::sendTimingReq(PacketPtr pkt) {
    return peer_->recvTimingReq(pkt);
}

inline void RequestPort::sendFunctional(PacketPtr pkt) {
    peer_->recvFunctional(pkt);
}

} // namespace gem5
