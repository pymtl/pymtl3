#pragma once

#include <Python.h>
#include <cstdint>
#include <cstring>

#define PYMTL3_CPP_ABI_VERSION 2

#ifdef __cplusplus
extern "C" {
#endif

// =========================================================================
// CppBitsObject — Shared ABI between _pymtl3_cpp_sim and JIT C++ kernels
// =========================================================================
// Author : Moyang Wang
//   Date : Dec 15, 2026
//
// Three zero-overhead storage modes (zero extra bytes in CppBitsObject!):
//   1. Standalone narrow (nwords == 1, big_val == nullptr):
//        val and next live inline in the object.
//   2. Arena-backed narrow (nwords == 1, big_val != nullptr):
//        - If nbits <= 32: big_val / big_next point into CppSimEngine's
//          contiguous 64B-aligned uint32_t arena (V32 / NX32).
//        - If 33 <= nbits <= 64: big_val / big_next point into CppSimEngine's
//          contiguous 64B-aligned uint64_t arena (V64 / NX64).
//        CppSimEngine detaches (copies back to inline val/next and nulls
//        big_val/big_next) before freeing the arena, guaranteeing memory safety.
//   3. Wide heap (nwords > 1):
//        nwords = (nbits + 63) / 64, big_val points to a contiguous heap
//        array of 2 * nwords uint64_t words: [0..nwords-1]=val, [nwords..]=next.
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
    if (__builtin_expect(b->big_val == nullptr, 1)) {
        return b->val;
    }
    if (b->nwords == 1) {
        if (b->nbits <= 32) {
            return static_cast<uint64_t>(*reinterpret_cast<const uint32_t*>(b->big_val));
        }
        return *b->big_val;
    }
    return b->big_val[0];
}

inline uint64_t bits_read_next_u64(const CppBitsObject* b) noexcept {
    if (__builtin_expect(b->big_next == nullptr, 1)) {
        return b->next;
    }
    if (b->nwords == 1) {
        if (b->nbits <= 32) {
            return static_cast<uint64_t>(*reinterpret_cast<const uint32_t*>(b->big_next));
        }
        return *b->big_next;
    }
    return b->big_next[0];
}

inline void bits_write_u64(CppBitsObject* b, uint64_t v) noexcept {
    uint64_t masked = v & bit_mask64(b->nbits);
    if (__builtin_expect(b->big_val == nullptr, 1)) {
        b->val = masked;
        return;
    }
    if (b->nbits <= 32) {
        *reinterpret_cast<uint32_t*>(b->big_val) = static_cast<uint32_t>(masked);
    } else {
        *b->big_val = masked;
    }
}

inline void bits_write_next_u64(CppBitsObject* b, uint64_t v) noexcept {
    uint64_t masked = v & bit_mask64(b->nbits);
    if (__builtin_expect(b->big_next == nullptr, 1)) {
        b->next = masked;
        return;
    }
    if (b->nbits <= 32) {
        *reinterpret_cast<uint32_t*>(b->big_next) = static_cast<uint32_t>(masked);
    } else {
        *b->big_next = masked;
    }
}

// Extract a slice [lo, hi) of width <= 64 bits from any CppBitsObject
inline uint64_t bits_slice_u64(const CppBitsObject* b, uint32_t lo, uint32_t hi) noexcept {
    uint32_t width = hi - lo;
    uint64_t mask = bit_mask64(width);
    if (b->nwords == 1) {
        return (bits_read_u64(b) >> lo) & mask;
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
        uint64_t cur = bits_read_u64(b);
        bits_write_u64(b, (cur & ~shifted_mask) | (v << lo));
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
        uint64_t cur = bits_read_next_u64(b);
        bits_write_next_u64(b, (cur & ~shifted_mask) | (v << lo));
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

// Safe 32-bit left/right shifts (branchless for Clang NEON/AVX2 auto-vectorization)
inline uint32_t lshift_u32(uint32_t v, uint32_t shamt, uint32_t nbits) noexcept {
    uint32_t m = (nbits >= 32) ? ~uint32_t(0) : ((uint32_t(1) << nbits) - 1U);
    return (shamt < nbits) ? ((v << (shamt & 31U)) & m) : 0U;
}

inline uint32_t rshift_u32(uint32_t v, uint32_t shamt) noexcept {
    return (shamt < 32U) ? (v >> (shamt & 31U)) : 0U;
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
        bits_write_u64(dst, bits_read_u64(src));
    } else {
        std::memcpy(dst->big_val, src->big_val, dst->nwords * sizeof(uint64_t));
    }
}

// Full-object copy between equal-width CppBitsObject (val -> next)
inline void bits_copy_to_next(CppBitsObject* dst, const CppBitsObject* src) noexcept {
    if (dst->nwords == 1) {
        bits_write_next_u64(dst, bits_read_u64(src));
    } else {
        std::memcpy(dst->big_next, src->big_val, dst->nwords * sizeof(uint64_t));
    }
}

// Flip a single CppBitsObject (next -> val)
inline void bits_flip(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        bits_write_u64(b, bits_read_next_u64(b));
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
        return bits_read_u64(a) == bits_read_u64(b);
    }
    return std::memcmp(a->big_val, b->big_val, a->nwords * sizeof(uint64_t)) == 0;
}

// Zero out a CppBitsObject (val or next)
inline void bits_zero_val(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        bits_write_u64(b, 0ULL);
    } else {
        std::memset(b->big_val, 0, b->nwords * sizeof(uint64_t));
    }
}

inline void bits_zero_next(CppBitsObject* b) noexcept {
    if (b->nwords == 1) {
        bits_write_next_u64(b, 0ULL);
    } else {
        std::memset(b->big_next, 0, b->nwords * sizeof(uint64_t));
    }
}

// Arena attach/detach helpers (called exclusively by CppSimEngine)
inline void bits_attach_arena32(CppBitsObject* b, uint32_t* v32_slot, uint32_t* nx32_slot) noexcept {
    uint32_t cur_v = static_cast<uint32_t>(bits_read_u64(b));
    uint32_t cur_nx = static_cast<uint32_t>(bits_read_next_u64(b));
    if (nx32_slot != v32_slot) {
        *nx32_slot = cur_nx;
    }
    *v32_slot = cur_v;
    b->big_val = reinterpret_cast<uint64_t*>(v32_slot);
    b->big_next = reinterpret_cast<uint64_t*>(nx32_slot);
}

inline void bits_attach_arena64(CppBitsObject* b, uint64_t* v64_slot, uint64_t* nx64_slot) noexcept {
    uint64_t cur_v = bits_read_u64(b);
    uint64_t cur_nx = bits_read_next_u64(b);
    if (nx64_slot != v64_slot) {
        *nx64_slot = cur_nx;
    }
    *v64_slot = cur_v;
    b->big_val = v64_slot;
    b->big_next = nx64_slot;
}

inline void bits_detach_arena(CppBitsObject* b) noexcept {
    if (b->nwords == 1 && b->big_val != nullptr) {
        uint64_t cur_v = bits_read_u64(b);
        uint64_t cur_nx = bits_read_next_u64(b);
        b->big_val = nullptr;
        b->big_next = nullptr;
        b->val = cur_v;
        b->next = cur_nx;
    }
}

// Kernel signature for Arena-accelerated compiled C++17 kernels
using NativeArenaKernelFn = int (*)(
    uint32_t* __restrict__ ff32_in,
    uint32_t* __restrict__ ff32_out,
    uint32_t* __restrict__ comb32,
    uint64_t* __restrict__ ff64_in,
    uint64_t* __restrict__ ff64_out,
    uint64_t* __restrict__ comb64,
    CppBitsObject** S
);

} // namespace pymtl3_cpp
#endif
