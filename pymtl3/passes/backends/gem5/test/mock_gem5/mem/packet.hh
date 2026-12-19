#pragma once
#include <cstdint>
#include <cstring>
#include <vector>
#include "mem/request.hh"

namespace gem5 {

struct MemCmd {
    enum Command {
        ReadReq,
        ReadResp,
        WriteReq,
        WriteResp,
        LoadLockedReq,
        StoreCondReq,
        SwapReq,
        SwapResp,
        CleanInvalidReq,
        CleanInvalidResp,
    };
    Command cmd;
    MemCmd(Command c = ReadReq) : cmd(c) {}
    bool operator==(const MemCmd &o) const { return cmd == o.cmd; }
};

class Packet {
  public:
    struct SenderState {
        SenderState *predecessor = nullptr;
        virtual ~SenderState() = default;
    };

    RequestPtr req;
    MemCmd cmd;
    SenderState *senderState = nullptr;

    Packet(RequestPtr r, MemCmd c) : req(std::move(r)), cmd(c) {}

    static Packet *createRead(RequestPtr r) { return new Packet(std::move(r), MemCmd::ReadReq); }
    static Packet *createWrite(RequestPtr r) {
        if (r->isCacheInvalidate()) {
            return new Packet(std::move(r), MemCmd::CleanInvalidReq);
        }
        return new Packet(std::move(r), MemCmd::WriteReq);
    }

    void allocate() { data_.assign(req->getSize(), 0); }
    bool hasData() const { return !data_.empty(); }
    unsigned getSize() const { return req->getSize(); }
    Addr getAddr() const { return req->getPaddr(); }
    bool isRead() const { return cmd.cmd == MemCmd::ReadReq || cmd.cmd == MemCmd::LoadLockedReq; }
    bool isWrite() const { return cmd.cmd == MemCmd::WriteReq || cmd.cmd == MemCmd::StoreCondReq; }
    bool isSwap() const { return cmd.cmd == MemCmd::SwapReq; }
    bool isCleanInvalidateRequest() const { return cmd.cmd == MemCmd::CleanInvalidReq; }
    bool needsResponse() const { return true; }

    void setData(const uint8_t *src) {
        if (data_.size() < req->getSize()) data_.resize(req->getSize(), 0);
        std::memcpy(data_.data(), src, req->getSize());
    }
    void writeData(uint8_t *dst) const {
        if (!data_.empty()) std::memcpy(dst, data_.data(), req->getSize());
    }
    uint8_t *getPtr() { return data_.data(); }

    void makeResponse() {
        if (cmd.cmd == MemCmd::ReadReq || cmd.cmd == MemCmd::LoadLockedReq) cmd = MemCmd::ReadResp;
        else if (cmd.cmd == MemCmd::WriteReq || cmd.cmd == MemCmd::StoreCondReq) cmd = MemCmd::WriteResp;
        else if (cmd.cmd == MemCmd::SwapReq) cmd = MemCmd::SwapResp;
        else if (cmd.cmd == MemCmd::CleanInvalidReq) cmd = MemCmd::CleanInvalidResp;
    }

    void pushSenderState(SenderState *s) {
        s->predecessor = senderState;
        senderState = s;
    }
    SenderState *popSenderState() {
        SenderState *top = senderState;
        if (top) senderState = top->predecessor;
        return top;
    }

  private:
    std::vector<uint8_t> data_;
};

using PacketPtr = Packet *;

} // namespace gem5
