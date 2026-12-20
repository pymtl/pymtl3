#pragma once
#include <cstdint>
#include <memory>

namespace gem5 {

struct AtomicOpFunctor {
    virtual void operator()(uint8_t *p) = 0;
    virtual AtomicOpFunctor *clone() = 0;
    virtual ~AtomicOpFunctor() = default;
};

using AtomicOpFunctorPtr = std::unique_ptr<AtomicOpFunctor>;

template <typename T>
struct TypedAtomicOpFunctor : public AtomicOpFunctor {
    void operator()(uint8_t *p) override { execute(reinterpret_cast<T *>(p)); }
    virtual void execute(T *p) = 0;
};

template <typename T>
struct AtomicOpAdd : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpAdd(T _a) : a(_a) {}
    void execute(T *b) override { *b += a; }
    AtomicOpFunctor *clone() override { return new AtomicOpAdd(a); }
};

template <typename T>
struct AtomicOpAnd : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpAnd(T _a) : a(_a) {}
    void execute(T *b) override { *b &= a; }
    AtomicOpFunctor *clone() override { return new AtomicOpAnd(a); }
};

template <typename T>
struct AtomicOpOr : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpOr(T _a) : a(_a) {}
    void execute(T *b) override { *b |= a; }
    AtomicOpFunctor *clone() override { return new AtomicOpOr(a); }
};

template <typename T>
struct AtomicOpXor : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpXor(T _a) : a(_a) {}
    void execute(T *b) override { *b ^= a; }
    AtomicOpFunctor *clone() override { return new AtomicOpXor(a); }
};

template <typename T>
struct AtomicOpExch : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpExch(T _a) : a(_a) {}
    void execute(T *b) override { *b = a; }
    AtomicOpFunctor *clone() override { return new AtomicOpExch(a); }
};

template <typename T>
struct AtomicOpMin : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpMin(T _a) : a(_a) {}
    void execute(T *b) override { if (a < *b) *b = a; }
    AtomicOpFunctor *clone() override { return new AtomicOpMin(a); }
};

template <typename T>
struct AtomicOpMax : public TypedAtomicOpFunctor<T> {
    T a;
    explicit AtomicOpMax(T _a) : a(_a) {}
    void execute(T *b) override { if (a > *b) *b = a; }
    AtomicOpFunctor *clone() override { return new AtomicOpMax(a); }
};

} // namespace gem5
