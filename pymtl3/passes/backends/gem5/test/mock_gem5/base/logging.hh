#pragma once
#include <cstdio>
#include <cstdlib>
#include <sstream>
#include <stdexcept>
#include <string>

namespace gem5 {

inline std::string mockFormatArg(const std::string &s) { return s; }
inline std::string mockFormatArg(const char *s) { return s ? s : ""; }
template <typename T>
inline std::string mockFormatArg(const T &v) {
    std::ostringstream oss;
    oss << v;
    return oss.str();
}

template <typename... Args>
[[noreturn]] inline void mockPanic(const char *fmt, const Args &...args) {
    std::ostringstream oss;
    oss << "gem5 panic: " << fmt;
    ((oss << " [" << mockFormatArg(args) << "]"), ...);
    throw std::runtime_error(oss.str());
}

} // namespace gem5

#define panic(...) ::gem5::mockPanic(__VA_ARGS__)
#define panic_if(cond, ...) do { if (cond) ::gem5::mockPanic(__VA_ARGS__); } while (0)
