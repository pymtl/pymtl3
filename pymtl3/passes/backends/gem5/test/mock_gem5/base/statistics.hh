#pragma once
#include <cstdint>

namespace gem5 {
namespace statistics {

namespace units {
struct Cycle { static Cycle *get() { return nullptr; } };
struct Count { static Count *get() { return nullptr; } };
struct Ratio { static Ratio *get() { return nullptr; } };
struct Tick  { static Tick *get()  { return nullptr; } };
} // namespace units

struct Group {
    explicit Group(void *) {}
};

struct Scalar {
    double val = 0.0;
    Scalar(Group *, const char *, void *, const char *) {}
    Scalar &operator++() { val += 1.0; return *this; }
    Scalar &operator+=(double v) { val += v; return *this; }
    double value() const { return val; }
    Scalar operator+(const Scalar &o) const {
        Scalar r(nullptr, "", nullptr, "");
        r.val = val + o.val;
        return r;
    }
    double operator/(const Scalar &o) const { return o.val ? val / o.val : 0.0; }
};

struct Formula {
    double val = 0.0;
    Formula(Group *, const char *, void *, const char *) {}
    Formula &operator=(double v) { val = v; return *this; }
};

} // namespace statistics
} // namespace gem5

#define ADD_STAT(name, unit, desc) name(this, #name, unit, desc)
