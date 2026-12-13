#pragma once

#include <Python.h>
#include <cstdint>
#include <cstring>

#define PYMTL3_CPP_ABI_VERSION 1

#ifdef __cplusplus
extern "C" {
#endif

// =========================================================================
// CppBitsObject — Shared ABI between _pymtl3_cpp_sim and JIT C++ kernels
// =========================================================================
// For nbits <= 64 (99%+ of hardware signals):
//   val and next live inline in the object (zero extra indirection/malloc).
// For nbits > 64:
//   nwords = (nbits + 63) / 64, big_val points to a contiguous array of
//   2 * nwords uint64_t words: [0..nwords-1] = val, [nwords..2*nwords-1] = next.
struct CppBitsObject {
    PyObject_HEAD
    uint32_t  nbits;
    uint32_t  nwords;
    uint64_t  val;
    uint64_t  next;
    uint64_t* big_val;
    uint64_t* big_next;
};

#ifdef __cplusplus
} // extern "C"

// =========================================================================
// Inline Bit Helpers (used by CppSimEngine, CppBits, and JIT C++ kernels)
// =========================================================================

namespace pymtl3_cpp {

inline constexpr uint64_t bit_mask64(uint32_t nbits) noexcept {
    return (nbits >= 64) ? ~uint64_t(0) : ((uint64_t(1) << nbits) - 1ULL);
}

inline uint64_t bits_read_u64(const CppBitsObject* b) noexcept {
    return (b->nwords == 1) ? b->val : b->big_val[0];
}

inline void bits_write_u64(CppBitsObject* b, uint64_t v) noexcept {
    uint64_t m = bit_mask64(b->nbits);
    b->val = v & m;
}

inline void bits_write_next_u64(CppBitsObject* b, uint64_t v) noexcept {
    uint64_t m = bit_mask64(b->nbits);
    b->next = v & m;
}

// Extract a slice [lo, hi) of width <= 64 bits from any CppBitsObject
inline uint64_t bits_slice_u64(const CppBitsObject* b, uint32_t lo, uint32_t hi) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    if (b->nwords == 1) {
        return (b->val >> lo) & mask;
    }
    uint32_t widx = lo >> 6;
    uint32_t boff = lo & 63;
    uint64_t res = b->big_val[widx] >> boff;
    if (boff != 0 && (boff + width) > 64 && (widx + 1) < b->nwords) {
        res |= b->big_val[widx + 1] << (64 - boff);
    }
    return res & mask;
}

// Write a slice [lo, hi) of width <= 64 bits into any CppBitsObject (val)
inline void bits_set_slice_u64(CppBitsObject* b, uint32_t lo, uint32_t hi, uint64_t v) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    v &= mask;
    if (b->nwords == 1) {
        uint64_t shifted_mask = mask << lo;
        b->val = (b->val & ~shifted_mask) | (v << lo);
        return;
    }
    uint32_t widx = lo >> 6;
    uint32_t boff = lo & 63;
    uint64_t lo_mask = mask << boff;
    b->big_val[widx] = (b->big_val[widx] & ~lo_mask) | (v << boff);
    if (boff != 0 && (boff + width) > 64 && (widx + 1) < b->nwords) {
        uint32_t hi_bits = (boff + width) - 64;
        uint64_t hi_mask = bit_mask64(hi_bits);
        b->big_val[widx + 1] = (b->big_val[widx + 1] & ~hi_mask) | (v >> (64 - boff));
    }
}

// Write a slice [lo, hi) of width <= 64 bits into any CppBitsObject (next)
inline void bits_set_next_slice_u64(CppBitsObject* b, uint32_t lo, uint32_t hi, uint64_t v) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    v &= mask;
    if (b->nwords == 1) {
        uint64_t shifted_mask = mask << lo;
        b->next = (b->next & ~shifted_mask) | (v << lo);
        return;
    }
    uint32_t widx = lo >> 6;
    uint32_t boff = lo & 63;
    uint64_t lo_mask = mask << boff;
    b->big_next[widx] = (b->big_next[widx] & ~lo_mask) | (v << boff);
    if (boff != 0 && (boff + width) > 64 && (widx + 1) < b->nwords) {
        uint32_t hi_bits = (boff + width) - 64;
        uint64_t hi_mask = bit_mask64(hi_bits);
        b->big_next[widx + 1] = (b->big_next[widx + 1] & ~hi_mask) | (v >> (64 - boff));
    }
}

// Sign-extend a value of `from_bits` (1..64) to `to_bits` (<= 64)
inline uint64_t sext_u64(uint64_t v, uint32_t from_bits, uint32_t to_bits) noexcept {
    uint64_t sign_bit = uint64_t(1) << (from_bits - 1);
    uint64_t res = v & bit_mask64(from_bits);
    if (res & sign_bit) {
        res |= ~bit_mask64(from_bits);
    }
    return res & bit_mask64(to_bits);
}

// Safe left-shift matching PyMTL3 Bits semantics (shift >= nbits => 0)
inline uint64_t lshift_u64(uint64_t v, uint64_t shamt, uint32_t nbits) noexcept {
    if (shamt >= nbits) return 0ULL;
    return (v << shamt) & bit_mask64(nbits);
}

// Safe right-shift matching PyMTL3 Bits semantics (shift >= 64 => 0)
inline uint64_t rshift_u64(uint64_t v, uint64_t shamt) noexcept {
    if (shamt >= 64) return 0ULL;
    return v >> shamt;
}

// Reduce operations on <= 64-bit values
inline uint64_t reduce_and_u64(uint64_t v, uint32_t nbits) noexcept {
    return ((v & bit_mask64(nbits)) == bit_mask64(nbits)) ? 1ULL : 0ULL;
}

inline uint64_t reduce_or_u64(uint64_t v, uint32_t nbits) noexcept {
    return ((v & bit_mask64(nbits)) != 0ULL) ? 1ULL : 0ULL;
}

inline uint64_t reduce_xor_u64(uint64_t v, uint32_t nbits) noexcept {
    return static_cast<uint64_t>(__builtin_parityll(v & bit_mask64(nbits)));
}

// Full-object copy between equal-width CppBitsObject (val -> val)
inline void bits_copy_val(CppBitsObject* dst, const CppBitsObject* src) noexcept {
    if (dst->nwords == 1) {
        dst->val = src->val;
    } else {
        std::memcpy(dst->big_val, src->big_val, dst->nwords * sizeof(uint64_t));
    }
}

// Full-object copy between equal-width CppBitsObject (val -> next)
inline void bits_copy_to_next(CppBitsObject* dst, const CppBitsObject* src) noexcept {
    if (dst->nwords == 1) {
        dst->next = src->val;
    } else {
        std::memcpy(dst->big_next, src->big_val, dst->nwords * sizeof(uint64_t));
    }
}

// Flip a single CppBitsObject (next -> val)
inline void bits_flip(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        b->val = b->next;
    } else {
        std::memcpy(b->big_val, b->big_next, b->nwords * sizeof(uint64_t));
    }
}

// Copy arbitrary-width slice [src_lo, src_lo+width) -> [dst_lo, dst_lo+width)
inline void bits_copy_slice(
    CppBitsObject* dst, uint32_t dst_lo,
    const CppBitsObject* src, uint32_t src_lo,
    uint32_t width) noexcept
{
    if (width <= 64) {
        uint64_t v = bits_slice_u64(src, src_lo, src_lo + width);
        bits_set_slice_u64(dst, dst_lo, dst_lo + width, v);
        return;
    }
    if (src_lo == 0 && dst_lo == 0 && width == src->nbits && width == dst->nbits) {
        bits_copy_val(dst, src);
        return;
    }
    // General wide slice copy in 64-bit chunks
    uint32_t rem = width;
    uint32_t slo = src_lo;
    uint32_t dlo = dst_lo;
    while (rem > 0) {
        uint32_t chunk = (rem >= 64) ? 64 : rem;
        uint64_t v = bits_slice_u64(src, slo, slo + chunk);
        bits_set_slice_u64(dst, dlo, dlo + chunk, v);
        slo += chunk;
        dlo += chunk;
        rem -= chunk;
    }
}

// Compare full CppBitsObject equality
inline bool bits_equal_val(const CppBitsObject* a, const CppBitsObject* b) noexcept {
    if (a->nwords == 1) {
        return a->val == b->val;
    }
    return std::memcmp(a->big_val, b->big_val, a->nwords * sizeof(uint64_t)) == 0;
}

// Zero out a CppBitsObject (val or next)
inline void bits_zero_val(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        b->val = 0;
    } else {
        std::memset(b->big_val, 0, b->nwords * sizeof(uint64_t));
    }
}

inline void bits_zero_next(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        b->next = 0;
    } else {
        std::memset(b->big_next, 0, b->nwords * sizeof(uint64_t));
    }
}

} // namespace pymtl3_cpp
#endif
