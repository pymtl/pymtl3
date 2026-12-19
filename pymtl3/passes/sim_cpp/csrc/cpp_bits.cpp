//========================================================================
// cpp_bits.cpp
//========================================================================
// Fixed-bitwidth C++17 `CppBitsObject` implementation with inline narrow
// storage, wide multi-limb arithmetic, zero-copy SoA arena attach/detach,
// and monotonic `g_py_write_epoch` dirty-inport tracking.
//
// Author : Moyang Wang
//   Date : Dec 15, 2026

#include "cpp_bits.h"
#include <algorithm>
#include <cstdio>
#include <string>
#include <vector>

using namespace pymtl3_cpp;

uint64_t g_py_write_epoch = 1;

namespace {

constexpr size_t FREELIST_MAX = 2048;
CppBitsObject* g_freelist[FREELIST_MAX];
size_t g_freelist_top = 0;

inline uint32_t calc_nwords(uint32_t nbits) noexcept {
    return (nbits <= 64) ? 1U : ((nbits + 63U) >> 6);
}

inline uint64_t top_word_mask(uint32_t nbits) noexcept {
    uint32_t rem = nbits & 63U;
    return (rem == 0) ? ~uint64_t(0) : ((uint64_t(1) << rem) - 1ULL);
}

// Convert words[0..nwords-1] (unsigned) to PyLong
PyObject* words_to_pylong(const uint64_t* words, uint32_t nwords) {
    if (nwords == 1) {
        return PyLong_FromUnsignedLongLong(words[0]);
    }
    return _PyLong_FromByteArray(
        reinterpret_cast<const unsigned char*>(words),
        static_cast<size_t>(nwords) * sizeof(uint64_t),
        /*little_endian=*/1,
        /*is_signed=*/0
    );
}

// Build PyLong mask = (1 << nbits) - 1
PyObject* make_pylong_mask(uint32_t nbits) {
    PyObject* one = PyLong_FromLong(1);
    PyObject* sh = PyLong_FromUnsignedLong(nbits);
    PyObject* p2 = PyNumber_Lshift(one, sh);
    PyObject* mask = PyNumber_Subtract(p2, one);
    Py_DECREF(one);
    Py_DECREF(sh);
    Py_DECREF(p2);
    return mask;
}

// Helper: extract unsigned value from PyLong into words[0..nwords-1]
// If allow_signed: accepts [-(1<<(nbits-1)), (1<<nbits)-1] (and [-1,1] for nbits==1)
// If !allow_signed: accepts [0, (1<<nbits)-1]
// If trunc_int: masks arbitrary integer to nbits without range error
bool extract_pylong_to_words(PyObject* obj, uint32_t nbits, bool allow_signed,
                             bool trunc_int, uint64_t* out_words, uint32_t nwords)
{
    PyObject* num = nullptr;
    if (PyLong_Check(obj)) {
        num = obj;
        Py_INCREF(num);
    } else {
        num = PyNumber_Long(obj);
        if (!num) return false;
    }

    // Fast path for <= 64 bits
    if (nwords == 1) {
        uint64_t mask = bit_mask64(nbits);
        int overflow = 0;
        long long sval = PyLong_AsLongLongAndOverflow(num, &overflow);
        if (overflow == 0 && !PyErr_Occurred()) {
            if (!trunc_int) {
                if (sval < 0) {
                    if (!allow_signed) {
                        Py_DECREF(num);
                        PyErr_Format(PyExc_ValueError,
                            "Integer %lld is not a valid operand for Bits%u!", sval, nbits);
                        return false;
                    }
                    if (nbits == 1) {
                        if (sval < -1) {
                            Py_DECREF(num);
                            PyErr_Format(PyExc_ValueError,
                                "Value %lld is too wide for Bits1!", sval);
                            return false;
                        }
                    } else if (nbits < 64) {
                        long long lo = -(1LL << (nbits - 1));
                        if (sval < lo) {
                            Py_DECREF(num);
                            PyErr_Format(PyExc_ValueError,
                                "Value %lld is too wide for Bits%u!", sval, nbits);
                            return false;
                        }
                    }
                    // For nbits == 64, any signed int64_t >= INT64_MIN fits!
                } else {
                    uint64_t uval = static_cast<uint64_t>(sval);
                    if (uval > mask) {
                        Py_DECREF(num);
                        PyErr_Format(PyExc_ValueError,
                            "Value 0x%llx is too wide for Bits%u!",
                            static_cast<unsigned long long>(uval), nbits);
                        return false;
                    }
                }
            }
            out_words[0] = static_cast<uint64_t>(sval) & mask;
            Py_DECREF(num);
            return true;
        }
        PyErr_Clear();

        // Try unsigned 64-bit (covers [2^63, 2^64-1])
        if (overflow > 0) {
            unsigned long long uval = PyLong_AsUnsignedLongLong(num);
            if (!PyErr_Occurred()) {
                if (!trunc_int && uval > mask) {
                    Py_DECREF(num);
                    PyErr_Format(PyExc_ValueError,
                        "Value 0x%llx is too wide for Bits%u!", uval, nbits);
                    return false;
                }
                out_words[0] = static_cast<uint64_t>(uval) & mask;
                Py_DECREF(num);
                return true;
            }
            PyErr_Clear();
        }

        // Arbitrarily large or deeply negative integer
        if (!trunc_int) {
            Py_DECREF(num);
            PyErr_Format(PyExc_ValueError, "Integer value is too wide for Bits%u!", nbits);
            return false;
        }
        PyObject* pymask = PyLong_FromUnsignedLongLong(mask);
        PyObject* masked = PyNumber_And(num, pymask);
        Py_DECREF(pymask);
        Py_DECREF(num);
        if (!masked) return false;
        out_words[0] = PyLong_AsUnsignedLongLong(masked);
        Py_DECREF(masked);
        return !PyErr_Occurred();
    }

    // Wide path (nbits > 64)
    PyObject* zero = PyLong_FromLong(0);
    int is_neg = PyObject_RichCompareBool(num, zero, Py_LT);
    Py_DECREF(zero);
    if (is_neg < 0) { Py_DECREF(num); return false; }

    if (!trunc_int) {
        if (is_neg) {
            if (!allow_signed) {
                Py_DECREF(num);
                PyErr_Format(PyExc_ValueError,
                    "Negative integer is not a valid operand for Bits%u!", nbits);
                return false;
            }
            // Valid iff (-num - 1).bit_length() <= nbits - 1
            PyObject* neg = PyNumber_Negative(num);
            PyObject* one = PyLong_FromLong(1);
            PyObject* sub = PyNumber_Subtract(neg, one);
            size_t bl = _PyLong_NumBits(sub);
            Py_DECREF(neg);
            Py_DECREF(one);
            Py_DECREF(sub);
            if (bl == static_cast<size_t>(-1) && PyErr_Occurred()) {
                Py_DECREF(num);
                return false;
            }
            if (bl > nbits - 1) {
                Py_DECREF(num);
                PyErr_Format(PyExc_ValueError,
                    "Negative value is too wide for Bits%u!", nbits);
                return false;
            }
        } else {
            size_t bl = _PyLong_NumBits(num);
            if (bl == static_cast<size_t>(-1) && PyErr_Occurred()) {
                Py_DECREF(num);
                return false;
            }
            if (bl > nbits) {
                Py_DECREF(num);
                PyErr_Format(PyExc_ValueError,
                    "Value is too wide for Bits%u!", nbits);
                return false;
            }
        }
    }

    // Mask to unsigned [0, 2^nbits - 1] if negative or trunc_int
    PyObject* target = num;
    if (is_neg || trunc_int) {
        PyObject* pymask = make_pylong_mask(nbits);
        target = PyNumber_And(num, pymask);
        Py_DECREF(pymask);
        Py_DECREF(num);
        if (!target) return false;
    }

    std::memset(out_words, 0, nwords * sizeof(uint64_t));
    int rc = _PyLong_AsByteArray(
        reinterpret_cast<PyLongObject*>(target),
        reinterpret_cast<unsigned char*>(out_words),
        static_cast<size_t>(nwords) * sizeof(uint64_t),
        /*little_endian=*/1,
        /*is_signed=*/0
    );
    Py_DECREF(target);
    if (rc < 0) return false;
    out_words[nwords - 1] &= top_word_mask(nbits);
    return true;
}

inline const uint64_t* get_val_words(const CppBitsObject* b, uint64_t& scratch) noexcept {
    if (b->nwords == 1) {
        scratch = bits_read_u64(b);
        return &scratch;
    }
    return b->big_val;
}

// Wide limb comparison: returns -1, 0, +1
int compare_words(const uint64_t* a, const uint64_t* b, uint32_t nwords) noexcept {
    for (int i = static_cast<int>(nwords) - 1; i >= 0; --i) {
        if (a[i] < b[i]) return -1;
        if (a[i] > b[i]) return 1;
    }
    return 0;
}

// Wide addition
void add_words(uint64_t* dst, const uint64_t* a, const uint64_t* b,
               uint32_t nwords, uint32_t nbits) noexcept {
    unsigned __int128 carry = 0;
    for (uint32_t i = 0; i < nwords; ++i) {
        unsigned __int128 sum = static_cast<unsigned __int128>(a[i]) + b[i] + carry;
        dst[i] = static_cast<uint64_t>(sum);
        carry = sum >> 64;
    }
    dst[nwords - 1] &= top_word_mask(nbits);
}

// Wide subtraction
void sub_words(uint64_t* dst, const uint64_t* a, const uint64_t* b,
               uint32_t nwords, uint32_t nbits) noexcept {
    unsigned __int128 borrow = 0;
    for (uint32_t i = 0; i < nwords; ++i) {
        unsigned __int128 ai = a[i];
        unsigned __int128 bi = static_cast<unsigned __int128>(b[i]) + borrow;
        dst[i] = static_cast<uint64_t>(ai - bi);
        borrow = (ai < bi) ? 1 : 0;
    }
    dst[nwords - 1] &= top_word_mask(nbits);
}

// Wide left shift
void lshift_words(uint64_t* dst, const uint64_t* a, uint64_t shamt,
                  uint32_t nwords, uint32_t nbits) noexcept {
    std::memset(dst, 0, nwords * sizeof(uint64_t));
    if (shamt >= nbits) return;
    uint32_t wshift = static_cast<uint32_t>(shamt >> 6);
    uint32_t bshift = static_cast<uint32_t>(shamt & 63U);
    if (bshift == 0) {
        for (uint32_t i = wshift; i < nwords; ++i) {
            dst[i] = a[i - wshift];
        }
    } else {
        for (uint32_t i = wshift; i < nwords; ++i) {
            dst[i] = a[i - wshift] << bshift;
            if (i > wshift) {
                dst[i] |= a[i - wshift - 1] >> (64 - bshift);
            }
        }
    }
    dst[nwords - 1] &= top_word_mask(nbits);
}

// Wide right shift
void rshift_words(uint64_t* dst, const uint64_t* a, uint64_t shamt,
                  uint32_t nwords, uint32_t nbits) noexcept {
    std::memset(dst, 0, nwords * sizeof(uint64_t));
    if (shamt >= nbits) return;
    uint32_t wshift = static_cast<uint32_t>(shamt >> 6);
    uint32_t bshift = static_cast<uint32_t>(shamt & 63U);
    if (bshift == 0) {
        for (uint32_t i = 0; i + wshift < nwords; ++i) {
            dst[i] = a[i + wshift];
        }
    } else {
        for (uint32_t i = 0; i + wshift < nwords; ++i) {
            dst[i] = a[i + wshift] >> bshift;
            if (i + wshift + 1 < nwords) {
                dst[i] |= a[i + wshift + 1] << (64 - bshift);
            }
        }
    }
}

// Check if words fit in a shift amount (< nbits) and return saturated uint64
uint64_t words_to_shamt(const uint64_t* w, uint32_t nwords, uint32_t nbits) noexcept {
    for (uint32_t i = 1; i < nwords; ++i) {
        if (w[i] != 0) return static_cast<uint64_t>(nbits);
    }
    return w[0];
}

// Helper for extracting right-hand side of @= or <<= (handles Bits, BitStruct, int)
bool assign_rhs_to_words(PyObject* v, uint32_t nbits, uint32_t nwords,
                         uint64_t* dst_words, const char* op_name)
{
    if (PyObject_TypeCheck(v, &CppBitsType)) {
        const auto* rhs = reinterpret_cast<const CppBitsObject*>(v);
        if (rhs->nbits != nbits) {
            PyErr_Format(PyExc_ValueError,
                "Bitwidth of LHS must be equal to RHS during %s assignment, "
                "but here LHS Bits%u != RHS Bits%u.", op_name, nbits, rhs->nbits);
            return false;
        }
        if (nwords == 1) {
            dst_words[0] = bits_read_u64(rhs);
        } else {
            std::memcpy(dst_words, rhs->big_val, nwords * sizeof(uint64_t));
        }
        return true;
    }

    if (PyLong_Check(v)) {
        return extract_pylong_to_words(v, nbits, /*allow_signed=*/true,
                                       /*trunc_int=*/false, dst_words, nwords);
    }

    // Check for BitStruct / object with .nbits and .to_bits()
    PyObject* py_nbits = PyObject_GetAttrString(v, "nbits");
    if (py_nbits) {
        long rhs_nbits = PyLong_AsLong(py_nbits);
        Py_DECREF(py_nbits);
        if (rhs_nbits == -1 && PyErr_Occurred()) return false;
        if (static_cast<uint32_t>(rhs_nbits) != nbits) {
            PyErr_Format(PyExc_ValueError,
                "Bitwidth of LHS must be equal to RHS during %s assignment, "
                "but here LHS Bits%u != RHS Bits%ld.", op_name, nbits, rhs_nbits);
            return false;
        }
        PyObject* bits_obj = PyObject_CallMethod(v, "to_bits", nullptr);
        if (!bits_obj) return false;
        if (!PyObject_TypeCheck(bits_obj, &CppBitsType)) {
            Py_DECREF(bits_obj);
            PyErr_SetString(PyExc_TypeError, "to_bits() did not return a Bits object");
            return false;
        }
        const auto* rhs = reinterpret_cast<const CppBitsObject*>(bits_obj);
        if (nwords == 1) {
            dst_words[0] = bits_read_u64(rhs);
        } else {
            std::memcpy(dst_words, rhs->big_val, nwords * sizeof(uint64_t));
        }
        Py_DECREF(bits_obj);
        return true;
    }
    PyErr_Clear();

    // Fall back to int(v)
    return extract_pylong_to_words(v, nbits, /*allow_signed=*/true,
                                   /*trunc_int=*/false, dst_words, nwords);
}

// Resolve a binary op's operands where at least one is CppBitsObject
// Returns false on error; sets out_nbits, out_nwords, a_words, b_words
struct BinOpOperands {
    uint32_t nbits;
    uint32_t nwords;
    uint64_t a_buf[16];
    uint64_t b_buf[16];
    const uint64_t* a_ptr;
    const uint64_t* b_ptr;
};

bool unpack_binop(PyObject* lhs, PyObject* rhs, BinOpOperands& op, const char* op_name) {
    bool lhs_is_bits = PyObject_TypeCheck(lhs, &CppBitsType);
    bool rhs_is_bits = PyObject_TypeCheck(rhs, &CppBitsType);

    if (lhs_is_bits && rhs_is_bits) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of '%s' operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", op_name, a->nbits, b->nbits);
            return false;
        }
        op.nbits = a->nbits;
        op.nwords = a->nwords;
        op.a_ptr = get_val_words(a, op.a_buf[0]);
        op.b_ptr = get_val_words(b, op.b_buf[0]);
        return true;
    }
    if (lhs_is_bits) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        op.nbits = a->nbits;
        op.nwords = a->nwords;
        op.a_ptr = get_val_words(a, op.a_buf[0]);
        if (!extract_pylong_to_words(rhs, a->nbits, /*allow_signed=*/false,
                                     /*trunc_int=*/false, op.b_buf, a->nwords)) {
            return false;
        }
        op.b_ptr = op.b_buf;
        return true;
    }
    if (rhs_is_bits) {
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        op.nbits = b->nbits;
        op.nwords = b->nwords;
        op.b_ptr = get_val_words(b, op.b_buf[0]);
        if (!extract_pylong_to_words(lhs, b->nbits, /*allow_signed=*/false,
                                     /*trunc_int=*/false, op.a_buf, b->nwords)) {
            return false;
        }
        op.a_ptr = op.a_buf;
        return true;
    }
    PyErr_SetString(PyExc_TypeError, "Expected at least one Bits operand");
    return false;
}

// =========================================================================
// PyTypeObject slots
// =========================================================================

PyObject* CppBits_new(PyTypeObject* type, PyObject* args, PyObject* kwds) {
    static const char* kwlist[] = {"nbits", "v", "trunc_int", nullptr};
    PyObject* py_nbits = nullptr;
    PyObject* py_v = nullptr;
    int trunc_int = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwds, "O|Op:Bits",
            const_cast<char**>(kwlist), &py_nbits, &py_v, &trunc_int)) {
        return nullptr;
    }

    PyObject* nbits_long = PyNumber_Long(py_nbits);
    if (!nbits_long) return nullptr;
    long nbits_l = PyLong_AsLong(nbits_long);
    Py_DECREF(nbits_long);
    if (nbits_l == -1 && PyErr_Occurred()) return nullptr;

    if (nbits_l < 1 || nbits_l >= 1024) {
        PyErr_Format(PyExc_ValueError, "Only support 1 <= nbits < 1024, not %ld", nbits_l);
        return nullptr;
    }

    uint32_t nbits = static_cast<uint32_t>(nbits_l);
    uint32_t nwords = calc_nwords(nbits);

    CppBitsObject* self = nullptr;
    if (type == &CppBitsType && nwords == 1 && g_freelist_top > 0) {
        self = g_freelist[--g_freelist_top];
        Py_SET_REFCNT(self, 1);
    } else {
        self = reinterpret_cast<CppBitsObject*>(type->tp_alloc(type, 0));
        if (!self) return nullptr;
    }

    self->nbits = nbits;
    self->nwords = nwords;
    self->val = 0;
    self->next = 0;
    self->big_val = nullptr;
    self->big_next = nullptr;

    if (nwords > 1) {
        uint64_t* buf = new uint64_t[2 * nwords]();
        self->big_val = buf;
        self->big_next = buf + nwords;
    }

    if (py_v != nullptr) {
        if (PyObject_TypeCheck(py_v, &CppBitsType)) {
            const auto* rhs = reinterpret_cast<const CppBitsObject*>(py_v);
            if (rhs->nbits != nbits) {
                Py_DECREF(self);
                PyErr_Format(PyExc_ValueError,
                    "The Bits%u object on RHS cannot be used to construct Bits%u!",
                    rhs->nbits, nbits);
                return nullptr;
            }
            if (nwords == 1) {
                self->val = bits_read_u64(rhs);
            } else {
                std::memcpy(self->big_val, rhs->big_val, nwords * sizeof(uint64_t));
            }
        } else {
            uint64_t* dst = (nwords == 1) ? &self->val : self->big_val;
            if (!extract_pylong_to_words(py_v, nbits, /*allow_signed=*/true,
                                         trunc_int != 0, dst, nwords)) {
                Py_DECREF(self);
                return nullptr;
            }
        }
    }

    return reinterpret_cast<PyObject*>(self);
}

void CppBits_dealloc(CppBitsObject* self) {
    if (self->nwords > 1 && self->big_val != nullptr) {
        delete[] self->big_val;
        self->big_val = nullptr;
        self->big_next = nullptr;
    } else if (self->big_val != nullptr) {
        // Detached arena pointer (never heap-owned by CppBitsObject)
        self->big_val = nullptr;
        self->big_next = nullptr;
    }
    if (Py_TYPE(self) == &CppBitsType && g_freelist_top < FREELIST_MAX) {
        g_freelist[g_freelist_top++] = self;
        return;
    }
    Py_TYPE(self)->tp_free(reinterpret_cast<PyObject*>(self));
}

// Getters
PyObject* CppBits_get_nbits(CppBitsObject* self, void*) {
    return PyLong_FromUnsignedLong(self->nbits);
}

PyObject* CppBits_get_uint_attr(CppBitsObject* self, void*) {
    return cpp_bits_to_pylong_uint(self);
}

// Methods
PyObject* CppBits_uint(CppBitsObject* self, PyObject*) {
    return cpp_bits_to_pylong_uint(self);
}

PyObject* CppBits_int_method(CppBitsObject* self, PyObject*) {
    uint32_t nbits = self->nbits;
    if (self->nwords == 1) {
        uint64_t sv = bits_read_u64(self);
        uint64_t sign_bit = uint64_t(1) << (nbits - 1);
        if (sv & sign_bit) {
            if (nbits == 64) {
                return PyLong_FromLongLong(static_cast<long long>(sv));
            }
            int64_t sval = static_cast<int64_t>(sv | ~bit_mask64(nbits));
            return PyLong_FromLongLong(sval);
        }
        return PyLong_FromUnsignedLongLong(sv);
    }
    // Wide signed check: MSB at bit (nbits - 1)
    uint32_t msb_word = (nbits - 1) >> 6;
    uint32_t msb_bit  = (nbits - 1) & 63U;
    PyObject* u = words_to_pylong(self->big_val, self->nwords);
    if (!u) return nullptr;
    if ((self->big_val[msb_word] >> msb_bit) & 1ULL) {
        PyObject* one = PyLong_FromLong(1);
        PyObject* sh = PyLong_FromUnsignedLong(nbits);
        PyObject* p2 = PyNumber_Lshift(one, sh);
        PyObject* res = PyNumber_Subtract(u, p2);
        Py_DECREF(one);
        Py_DECREF(sh);
        Py_DECREF(p2);
        Py_DECREF(u);
        return res;
    }
    return u;
}

PyObject* CppBits_to_bits(CppBitsObject* self, PyObject*) {
    Py_INCREF(self);
    return reinterpret_cast<PyObject*>(self);
}

PyObject* CppBits_clone(CppBitsObject* self, PyObject*) {
    return reinterpret_cast<PyObject*>(CppBits_Clone(self));
}

PyObject* CppBits_deepcopy(CppBitsObject* self, PyObject*) {
    return reinterpret_cast<PyObject*>(CppBits_Clone(self));
}

PyObject* CppBits_flip(CppBitsObject* self, PyObject*) {
    bits_flip(self);
    ++g_py_write_epoch;
    Py_RETURN_NONE;
}

// Formatting helpers
std::string format_hex_digits(const CppBitsObject* self) {
    size_t hex_len = ((self->nbits - 1) / 4) + 1;
    std::string out(hex_len, '0');
    static const char HEX[] = "0123456789abcdef";
    uint64_t scratch = 0;
    const uint64_t* w = get_val_words(self, scratch);
    for (size_t i = 0; i < hex_len; ++i) {
        uint32_t bit_pos = static_cast<uint32_t>(i * 4);
        uint32_t widx = bit_pos >> 6;
        uint32_t boff = bit_pos & 63U;
        uint32_t nibble = static_cast<uint32_t>((w[widx] >> boff) & 0xFU);
        out[hex_len - 1 - i] = HEX[nibble];
    }
    return out;
}

std::string format_bin_digits(const CppBitsObject* self) {
    std::string out(self->nbits, '0');
    uint64_t scratch = 0;
    const uint64_t* w = get_val_words(self, scratch);
    for (uint32_t i = 0; i < self->nbits; ++i) {
        uint32_t widx = i >> 6;
        uint32_t boff = i & 63U;
        if ((w[widx] >> boff) & 1ULL) {
            out[self->nbits - 1 - i] = '1';
        }
    }
    return out;
}

std::string format_oct_digits(const CppBitsObject* self) {
    size_t oct_len = ((self->nbits - 1) / 3) + 1;
    std::string out(oct_len, '0');
    uint64_t scratch = 0;
    const uint64_t* w = get_val_words(self, scratch);
    for (size_t i = 0; i < oct_len; ++i) {
        uint32_t bit_pos = static_cast<uint32_t>(i * 3);
        uint32_t widx = bit_pos >> 6;
        uint32_t boff = bit_pos & 63U;
        uint64_t val = (w[widx] >> boff);
        if (boff > 61 && (widx + 1) < self->nwords) {
            val |= w[widx + 1] << (64 - boff);
        }
        out[oct_len - 1 - i] = static_cast<char>('0' + (val & 7U));
    }
    return out;
}

PyObject* CppBits_repr(CppBitsObject* self) {
    std::string digits = format_hex_digits(self);
    std::string res = "Bits" + std::to_string(self->nbits) + "(0x" + digits + ")";
    return PyUnicode_FromStringAndSize(res.data(), static_cast<Py_ssize_t>(res.size()));
}

PyObject* CppBits_str(CppBitsObject* self) {
    std::string digits = format_hex_digits(self);
    return PyUnicode_FromStringAndSize(digits.data(), static_cast<Py_ssize_t>(digits.size()));
}

PyObject* CppBits_bin(CppBitsObject* self, PyObject*) {
    std::string res = "0b" + format_bin_digits(self);
    return PyUnicode_FromStringAndSize(res.data(), static_cast<Py_ssize_t>(res.size()));
}

PyObject* CppBits_oct(CppBitsObject* self, PyObject*) {
    std::string res = "0o" + format_oct_digits(self);
    return PyUnicode_FromStringAndSize(res.data(), static_cast<Py_ssize_t>(res.size()));
}

PyObject* CppBits_hex(CppBitsObject* self, PyObject*) {
    std::string res = "0x" + format_hex_digits(self);
    return PyUnicode_FromStringAndSize(res.data(), static_cast<Py_ssize_t>(res.size()));
}

PyObject* CppBits_to_vcd_str(CppBitsObject* self, PyObject*) {
    if (self->nbits == 1) {
        const char* s = (bits_read_u64(self) & 1ULL) ? "1" : "0";
        return PyUnicode_FromStringAndSize(s, 1);
    }
    std::string res = "b" + format_bin_digits(self) + " ";
    return PyUnicode_FromStringAndSize(res.data(), static_cast<Py_ssize_t>(res.size()));
}

Py_hash_t CppBits_hash(CppBitsObject* self) {
    PyObject* tup = PyTuple_New(2);
    if (!tup) return -1;
    PyTuple_SET_ITEM(tup, 0, PyLong_FromUnsignedLong(self->nbits));
    PyTuple_SET_ITEM(tup, 1, cpp_bits_to_pylong_uint(self));
    Py_hash_t h = PyObject_Hash(tup);
    Py_DECREF(tup);
    return h;
}

// =========================================================================
// Number Methods
// =========================================================================

PyObject* CppBits_add(PyObject* lhs, PyObject* rhs) {
    // Ultra-fast path: both CppBits <= 64
    if (PyObject_TypeCheck(lhs, &CppBitsType) && PyObject_TypeCheck(rhs, &CppBitsType)) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of '+' (add) operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", a->nbits, b->nbits);
            return nullptr;
        }
        if (a->nwords == 1) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(a->nbits, bits_read_u64(a) + bits_read_u64(b)));
        }
        auto* res = CppBits_NewBig(a->nbits);
        if (!res) return nullptr;
        add_words(res->big_val, a->big_val, b->big_val, a->nwords, a->nbits);
        return reinterpret_cast<PyObject*>(res);
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "+")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] + op.b_ptr[0]));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    add_words(res->big_val, op.a_ptr, op.b_ptr, op.nwords, op.nbits);
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_sub(PyObject* lhs, PyObject* rhs) {
    if (PyObject_TypeCheck(lhs, &CppBitsType) && PyObject_TypeCheck(rhs, &CppBitsType)) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of '-' (sub) operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", a->nbits, b->nbits);
            return nullptr;
        }
        if (a->nwords == 1) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(a->nbits, bits_read_u64(a) - bits_read_u64(b)));
        }
        auto* res = CppBits_NewBig(a->nbits);
        if (!res) return nullptr;
        sub_words(res->big_val, a->big_val, b->big_val, a->nwords, a->nbits);
        return reinterpret_cast<PyObject*>(res);
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "-")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] - op.b_ptr[0]));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    sub_words(res->big_val, op.a_ptr, op.b_ptr, op.nwords, op.nbits);
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_mul(PyObject* lhs, PyObject* rhs) {
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "*")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] * op.b_ptr[0]));
    }
    PyObject* pa = words_to_pylong(op.a_ptr, op.nwords);
    PyObject* pb = words_to_pylong(op.b_ptr, op.nwords);
    PyObject* prod = PyNumber_Multiply(pa, pb);
    Py_DECREF(pa); Py_DECREF(pb);
    if (!prod) return nullptr;
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) { Py_DECREF(prod); return nullptr; }
    bool ok = extract_pylong_to_words(prod, op.nbits, false, true, res->big_val, res->nwords);
    Py_DECREF(prod);
    if (!ok) { Py_DECREF(res); return nullptr; }
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_floordiv(PyObject* lhs, PyObject* rhs) {
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "//")) return nullptr;
    if (op.nwords == 1) {
        if (op.b_ptr[0] == 0) {
            PyErr_SetString(PyExc_ZeroDivisionError, "integer division or modulo by zero");
            return nullptr;
        }
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] / op.b_ptr[0]));
    }
    PyObject* pa = words_to_pylong(op.a_ptr, op.nwords);
    PyObject* pb = words_to_pylong(op.b_ptr, op.nwords);
    PyObject* q = PyNumber_FloorDivide(pa, pb);
    Py_DECREF(pa); Py_DECREF(pb);
    if (!q) return nullptr;
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) { Py_DECREF(q); return nullptr; }
    bool ok = extract_pylong_to_words(q, op.nbits, false, true, res->big_val, res->nwords);
    Py_DECREF(q);
    if (!ok) { Py_DECREF(res); return nullptr; }
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_mod(PyObject* lhs, PyObject* rhs) {
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "%")) return nullptr;
    if (op.nwords == 1) {
        if (op.b_ptr[0] == 0) {
            PyErr_SetString(PyExc_ZeroDivisionError, "integer division or modulo by zero");
            return nullptr;
        }
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] % op.b_ptr[0]));
    }
    PyObject* pa = words_to_pylong(op.a_ptr, op.nwords);
    PyObject* pb = words_to_pylong(op.b_ptr, op.nwords);
    PyObject* r = PyNumber_Remainder(pa, pb);
    Py_DECREF(pa); Py_DECREF(pb);
    if (!r) return nullptr;
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) { Py_DECREF(r); return nullptr; }
    bool ok = extract_pylong_to_words(r, op.nbits, false, true, res->big_val, res->nwords);
    Py_DECREF(r);
    if (!ok) { Py_DECREF(res); return nullptr; }
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_and(PyObject* lhs, PyObject* rhs) {
    if (PyObject_TypeCheck(lhs, &CppBitsType) && PyObject_TypeCheck(rhs, &CppBitsType)) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of '&' (and) operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", a->nbits, b->nbits);
            return nullptr;
        }
        if (a->nwords == 1) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(a->nbits, bits_read_u64(a) & bits_read_u64(b)));
        }
        auto* res = CppBits_NewBig(a->nbits);
        if (!res) return nullptr;
        for (uint32_t i = 0; i < a->nwords; ++i) res->big_val[i] = a->big_val[i] & b->big_val[i];
        return reinterpret_cast<PyObject*>(res);
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "&")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] & op.b_ptr[0]));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    for (uint32_t i = 0; i < op.nwords; ++i) res->big_val[i] = op.a_ptr[i] & op.b_ptr[i];
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_or(PyObject* lhs, PyObject* rhs) {
    if (PyObject_TypeCheck(lhs, &CppBitsType) && PyObject_TypeCheck(rhs, &CppBitsType)) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of '|' (or) operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", a->nbits, b->nbits);
            return nullptr;
        }
        if (a->nwords == 1) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(a->nbits, bits_read_u64(a) | bits_read_u64(b)));
        }
        auto* res = CppBits_NewBig(a->nbits);
        if (!res) return nullptr;
        for (uint32_t i = 0; i < a->nwords; ++i) res->big_val[i] = a->big_val[i] | b->big_val[i];
        return reinterpret_cast<PyObject*>(res);
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "|")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] | op.b_ptr[0]));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    for (uint32_t i = 0; i < op.nwords; ++i) res->big_val[i] = op.a_ptr[i] | op.b_ptr[i];
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_xor(PyObject* lhs, PyObject* rhs) {
    if (PyObject_TypeCheck(lhs, &CppBitsType) && PyObject_TypeCheck(rhs, &CppBitsType)) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of '^' (xor) operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", a->nbits, b->nbits);
            return nullptr;
        }
        if (a->nwords == 1) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(a->nbits, bits_read_u64(a) ^ bits_read_u64(b)));
        }
        auto* res = CppBits_NewBig(a->nbits);
        if (!res) return nullptr;
        for (uint32_t i = 0; i < a->nwords; ++i) res->big_val[i] = a->big_val[i] ^ b->big_val[i];
        return reinterpret_cast<PyObject*>(res);
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "^")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(op.nbits, op.a_ptr[0] ^ op.b_ptr[0]));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    for (uint32_t i = 0; i < op.nwords; ++i) res->big_val[i] = op.a_ptr[i] ^ op.b_ptr[i];
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_invert(CppBitsObject* self) {
    if (self->nwords == 1) {
        return reinterpret_cast<PyObject*>(
            CppBits_NewU64(self->nbits, (~bits_read_u64(self)) & bit_mask64(self->nbits)));
    }
    auto* res = CppBits_NewBig(self->nbits);
    if (!res) return nullptr;
    for (uint32_t i = 0; i < self->nwords; ++i) {
        res->big_val[i] = ~self->big_val[i];
    }
    res->big_val[self->nwords - 1] &= top_word_mask(self->nbits);
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_lshift(PyObject* lhs, PyObject* rhs) {
    if (!PyObject_TypeCheck(lhs, &CppBitsType)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, "<<")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(
            CppBits_NewU64(op.nbits, lshift_u64(op.a_ptr[0], op.b_ptr[0], op.nbits)));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    uint64_t shamt = words_to_shamt(op.b_ptr, op.nwords, op.nbits);
    lshift_words(res->big_val, op.a_ptr, shamt, op.nwords, op.nbits);
    return reinterpret_cast<PyObject*>(res);
}

PyObject* CppBits_rshift(PyObject* lhs, PyObject* rhs) {
    if (!PyObject_TypeCheck(lhs, &CppBitsType)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    BinOpOperands op;
    if (!unpack_binop(lhs, rhs, op, ">>")) return nullptr;
    if (op.nwords == 1) {
        return reinterpret_cast<PyObject*>(
            CppBits_NewU64(op.nbits, rshift_u64(op.a_ptr[0], op.b_ptr[0])));
    }
    auto* res = CppBits_NewBig(op.nbits);
    if (!res) return nullptr;
    uint64_t shamt = words_to_shamt(op.b_ptr, op.nwords, op.nbits);
    rshift_words(res->big_val, op.a_ptr, shamt, op.nwords, op.nbits);
    return reinterpret_cast<PyObject*>(res);
}

int CppBits_bool(CppBitsObject* self) {
    if (self->nwords == 1) {
        return bits_read_u64(self) != 0 ? 1 : 0;
    }
    for (uint32_t i = 0; i < self->nwords; ++i) {
        if (self->big_val[i] != 0) return 1;
    }
    return 0;
}

PyObject* CppBits_int(CppBitsObject* self) {
    return cpp_bits_to_pylong_uint(self);
}

PyObject* CppBits_index(CppBitsObject* self) {
    return cpp_bits_to_pylong_uint(self);
}

PyObject* CppBits_ilshift(PyObject* self_obj, PyObject* v) {
    auto* self = reinterpret_cast<CppBitsObject*>(self_obj);
    if (self->nwords == 1) {
        uint64_t tmp = 0;
        if (!assign_rhs_to_words(v, self->nbits, 1, &tmp, "<<=")) {
            return nullptr;
        }
        bits_write_next_u64(self, tmp);
    } else {
        if (!assign_rhs_to_words(v, self->nbits, self->nwords, self->big_next, "<<=")) {
            return nullptr;
        }
    }
    ++g_py_write_epoch;
    Py_INCREF(self_obj);
    return self_obj;
}

PyObject* CppBits_imatmul(PyObject* self_obj, PyObject* v) {
    auto* self = reinterpret_cast<CppBitsObject*>(self_obj);
    if (self->nwords == 1) {
        uint64_t tmp = 0;
        if (!assign_rhs_to_words(v, self->nbits, 1, &tmp, "@=")) {
            return nullptr;
        }
        bits_write_u64(self, tmp);
    } else {
        if (!assign_rhs_to_words(v, self->nbits, self->nwords, self->big_val, "@=")) {
            return nullptr;
        }
    }
    ++g_py_write_epoch;
    Py_INCREF(self_obj);
    return self_obj;
}

// =========================================================================
// Rich Comparison (returns Bits1!)
// =========================================================================

PyObject* CppBits_richcompare(PyObject* lhs, PyObject* rhs, int op) {
    // Fast path: both CppBitsObject
    if (PyObject_TypeCheck(lhs, &CppBitsType) && PyObject_TypeCheck(rhs, &CppBitsType)) {
        const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);
        const auto* b = reinterpret_cast<const CppBitsObject*>(rhs);
        if (a->nbits != b->nbits) {
            PyErr_Format(PyExc_ValueError,
                "Operands of comparison operation must have matching bitwidth, "
                "but here Bits%u != Bits%u.", a->nbits, b->nbits);
            return nullptr;
        }
        int cmp;
        if (a->nwords == 1) {
            uint64_t av = bits_read_u64(a);
            uint64_t bv = bits_read_u64(b);
            cmp = (av < bv) ? -1 : (av > bv ? 1 : 0);
        } else {
            cmp = compare_words(a->big_val, b->big_val, a->nwords);
        }
        uint64_t res = 0;
        switch (op) {
            case Py_EQ: res = (cmp == 0); break;
            case Py_NE: res = (cmp != 0); break;
            case Py_LT: res = (cmp <  0); break;
            case Py_LE: res = (cmp <= 0); break;
            case Py_GT: res = (cmp >  0); break;
            case Py_GE: res = (cmp >= 0); break;
        }
        return reinterpret_cast<PyObject*>(CppBits_NewU64(1, res));
    }

    // One side is CppBitsObject (always lhs in CPython richcompare)
    const auto* a = reinterpret_cast<const CppBitsObject*>(lhs);

    // Check if rhs can convert to int
    if (!PyLong_Check(rhs)) {
        PyObject* as_long = PyNumber_Long(rhs);
        if (!as_long) {
            PyErr_Clear();
            if (op == Py_EQ) return reinterpret_cast<PyObject*>(CppBits_NewU64(1, 0));
            if (op == Py_NE) return reinterpret_cast<PyObject*>(CppBits_NewU64(1, 1));
            PyErr_SetString(PyExc_TypeError, "Cannot compare Bits with non-integer");
            return nullptr;
        }
        Py_DECREF(as_long);
    }

    uint64_t rhs_buf[16];
    if (!extract_pylong_to_words(rhs, a->nbits, /*allow_signed=*/false,
                                 /*trunc_int=*/false, rhs_buf, a->nwords)) {
        return nullptr;
    }

    int cmp;
    if (a->nwords == 1) {
        uint64_t av = bits_read_u64(a);
        cmp = (av < rhs_buf[0]) ? -1 : (av > rhs_buf[0] ? 1 : 0);
    } else {
        cmp = compare_words(a->big_val, rhs_buf, a->nwords);
    }
    uint64_t res = 0;
    switch (op) {
        case Py_EQ: res = (cmp == 0); break;
        case Py_NE: res = (cmp != 0); break;
        case Py_LT: res = (cmp <  0); break;
        case Py_LE: res = (cmp <= 0); break;
        case Py_GT: res = (cmp >  0); break;
        case Py_GE: res = (cmp >= 0); break;
    }
    return reinterpret_cast<PyObject*>(CppBits_NewU64(1, res));
}

// =========================================================================
// Mapping (Subscript / Slicing)
// =========================================================================

bool parse_slice_bounds(PyObject* slice_obj, uint32_t nbits, uint32_t& start_out, uint32_t& stop_out) {
    PySliceObject* sl = reinterpret_cast<PySliceObject*>(slice_obj);
    if (sl->step != Py_None) {
        PyErr_SetString(PyExc_IndexError, "Index cannot contain step");
        return false;
    }
    long start = 0;
    long stop = static_cast<long>(nbits);
    if (sl->start != Py_None) {
        PyObject* s_long = PyNumber_Long(sl->start);
        if (!s_long) {
            PyErr_Clear();
            PyErr_Format(PyExc_IndexError, "Invalid slice start in a Bits%u instance", nbits);
            return false;
        }
        start = PyLong_AsLong(s_long);
        Py_DECREF(s_long);
        if (start == -1 && PyErr_Occurred()) {
            PyErr_Clear();
            PyErr_Format(PyExc_IndexError, "Invalid slice start in a Bits%u instance", nbits);
            return false;
        }
    }
    if (sl->stop != Py_None) {
        PyObject* e_long = PyNumber_Long(sl->stop);
        if (!e_long) {
            PyErr_Clear();
            PyErr_Format(PyExc_IndexError, "Invalid slice stop in a Bits%u instance", nbits);
            return false;
        }
        stop = PyLong_AsLong(e_long);
        Py_DECREF(e_long);
        if (stop == -1 && PyErr_Occurred()) {
            PyErr_Clear();
            PyErr_Format(PyExc_IndexError, "Invalid slice stop in a Bits%u instance", nbits);
            return false;
        }
    }
    if (start < 0 || start >= stop || stop > static_cast<long>(nbits)) {
        PyErr_Format(PyExc_IndexError,
            "Invalid access: [%ld:%ld] in a Bits%u instance", start, stop, nbits);
        return false;
    }
    start_out = static_cast<uint32_t>(start);
    stop_out = static_cast<uint32_t>(stop);
    return true;
}

PyObject* CppBits_subscript(CppBitsObject* self, PyObject* key) {
    if (PySlice_Check(key)) {
        uint32_t start = 0, stop = 0;
        if (!parse_slice_bounds(key, self->nbits, start, stop)) return nullptr;
        uint32_t width = stop - start;
        if (width <= 64) {
            return reinterpret_cast<PyObject*>(
                CppBits_NewU64(width, bits_slice_u64(self, start, stop)));
        }
        auto* res = CppBits_NewBig(width);
        if (!res) return nullptr;
        bits_copy_slice(res, 0, self, start, width);
        return reinterpret_cast<PyObject*>(res);
    }

    PyObject* idx_long = PyNumber_Long(key);
    if (!idx_long) return nullptr;
    long i = PyLong_AsLong(idx_long);
    Py_DECREF(idx_long);
    if (i == -1 && PyErr_Occurred()) return nullptr;
    if (i < 0 || i >= static_cast<long>(self->nbits)) {
        PyErr_Format(PyExc_IndexError,
            "Invalid access: [%ld] in a Bits%u instance", i, self->nbits);
        return nullptr;
    }
    uint64_t bit = bits_slice_u64(self, static_cast<uint32_t>(i), static_cast<uint32_t>(i + 1));
    return reinterpret_cast<PyObject*>(CppBits_NewU64(1, bit));
}

int CppBits_ass_subscript(CppBitsObject* self, PyObject* key, PyObject* v) {
    if (v == nullptr) {
        PyErr_SetString(PyExc_TypeError, "Bits object does not support item deletion");
        return -1;
    }

    if (PySlice_Check(key)) {
        uint32_t start = 0, stop = 0;
        if (!parse_slice_bounds(key, self->nbits, start, stop)) return -1;
        uint32_t width = stop - start;

        if (PyObject_TypeCheck(v, &CppBitsType)) {
            const auto* rhs = reinterpret_cast<const CppBitsObject*>(v);
            if (rhs->nbits != width) {
                PyErr_Format(PyExc_ValueError,
                    "Cannot fit a Bits%u object into a %u-bit slice [%u:%u]",
                    rhs->nbits, width, start, stop);
                return -1;
            }
            bits_copy_slice(self, start, rhs, 0, width);
            ++g_py_write_epoch;
            return 0;
        }

        uint32_t rhs_nwords = calc_nwords(width);
        uint64_t rhs_buf[16];
        if (!extract_pylong_to_words(v, width, /*allow_signed=*/true,
                                     /*trunc_int=*/false, rhs_buf, rhs_nwords)) {
            return -1;
        }
        if (width <= 64) {
            bits_set_slice_u64(self, start, stop, rhs_buf[0]);
        } else {
            // Write chunk-by-chunk
            uint32_t rem = width;
            uint32_t widx = 0;
            uint32_t dlo = start;
            while (rem > 0) {
                uint32_t chunk = (rem >= 64) ? 64 : rem;
                bits_set_slice_u64(self, dlo, dlo + chunk, rhs_buf[widx]);
                dlo += chunk;
                widx += 1;
                rem -= chunk;
            }
        }
        ++g_py_write_epoch;
        return 0;
    }

    PyObject* idx_long = PyNumber_Long(key);
    if (!idx_long) return -1;
    long i = PyLong_AsLong(idx_long);
    Py_DECREF(idx_long);
    if (i == -1 && PyErr_Occurred()) return -1;
    if (i < 0 || i >= static_cast<long>(self->nbits)) {
        PyErr_Format(PyExc_IndexError,
            "Invalid access: [%ld] in a Bits%u instance", i, self->nbits);
        return -1;
    }

    uint64_t bit_val = 0;
    if (PyObject_TypeCheck(v, &CppBitsType)) {
        const auto* rhs = reinterpret_cast<const CppBitsObject*>(v);
        if (rhs->nbits > 1) {
            PyErr_Format(PyExc_ValueError,
                "Cannot fit a Bits%u object into the 1-bit slice", rhs->nbits);
            return -1;
        }
        bit_val = bits_read_u64(rhs) & 1ULL;
    } else {
        PyObject* vl = PyNumber_Long(v);
        if (!vl) return -1;
        int overflow = 0;
        long long sv = PyLong_AsLongLongAndOverflow(vl, &overflow);
        Py_DECREF(vl);
        if (overflow != 0 || sv < -1 || sv > 1) {
            PyErr_SetString(PyExc_ValueError, "Value is too big for the 1-bit slice!");
            return -1;
        }
        bit_val = static_cast<uint64_t>(sv) & 1ULL;
    }

    bits_set_slice_u64(self, static_cast<uint32_t>(i), static_cast<uint32_t>(i + 1), bit_val);
    ++g_py_write_epoch;
    return 0;
}

// =========================================================================
// Method / GetSet / Number / Mapping tables
// =========================================================================

PyGetSetDef CppBits_getset[] = {
    {"nbits",  (getter)CppBits_get_nbits,     nullptr, "bitwidth", nullptr},
    {"_nbits", (getter)CppBits_get_nbits,     nullptr, "bitwidth", nullptr},
    {"_uint",  (getter)CppBits_get_uint_attr, nullptr, "unsigned value", nullptr},
    {nullptr, nullptr, nullptr, nullptr, nullptr}
};

PyMethodDef CppBits_methods[] = {
    {"uint",         (PyCFunction)CppBits_uint,       METH_NOARGS, "Return unsigned int"},
    {"int",          (PyCFunction)CppBits_int_method, METH_NOARGS, "Return signed int"},
    {"to_bits",      (PyCFunction)CppBits_to_bits,    METH_NOARGS, "Return self"},
    {"clone",        (PyCFunction)CppBits_clone,      METH_NOARGS, "Clone Bits"},
    {"__deepcopy__", (PyCFunction)CppBits_deepcopy,   METH_O,      "Deepcopy Bits"},
    {"_flip",        (PyCFunction)CppBits_flip,       METH_NOARGS, "Flip double buffer"},
    {"bin",          (PyCFunction)CppBits_bin,        METH_NOARGS, "Binary string"},
    {"oct",          (PyCFunction)CppBits_oct,        METH_NOARGS, "Octal string"},
    {"hex",          (PyCFunction)CppBits_hex,        METH_NOARGS, "Hex string"},
    {"to_vcd_str",   (PyCFunction)CppBits_to_vcd_str, METH_NOARGS, "VCD string"},
    {nullptr, nullptr, 0, nullptr}
};

PyNumberMethods CppBits_as_number = {
    /*nb_add=*/                     CppBits_add,
    /*nb_subtract=*/                CppBits_sub,
    /*nb_multiply=*/                CppBits_mul,
    /*nb_remainder=*/               CppBits_mod,
    /*nb_divmod=*/                  nullptr,
    /*nb_power=*/                   nullptr,
    /*nb_negative=*/                nullptr,
    /*nb_positive=*/                nullptr,
    /*nb_absolute=*/                nullptr,
    /*nb_bool=*/                    (inquiry)CppBits_bool,
    /*nb_invert=*/                  (unaryfunc)CppBits_invert,
    /*nb_lshift=*/                  CppBits_lshift,
    /*nb_rshift=*/                  CppBits_rshift,
    /*nb_and=*/                     CppBits_and,
    /*nb_xor=*/                     CppBits_xor,
    /*nb_or=*/                      CppBits_or,
    /*nb_int=*/                     (unaryfunc)CppBits_int,
    /*nb_reserved=*/                nullptr,
    /*nb_float=*/                   nullptr,
    /*nb_inplace_add=*/             nullptr,
    /*nb_inplace_subtract=*/        nullptr,
    /*nb_inplace_multiply=*/        nullptr,
    /*nb_inplace_remainder=*/       nullptr,
    /*nb_inplace_power=*/           nullptr,
    /*nb_inplace_lshift=*/          CppBits_ilshift,
    /*nb_inplace_rshift=*/          nullptr,
    /*nb_inplace_and=*/             nullptr,
    /*nb_inplace_xor=*/             nullptr,
    /*nb_inplace_or=*/              nullptr,
    /*nb_floor_divide=*/            CppBits_floordiv,
    /*nb_true_divide=*/             nullptr,
    /*nb_inplace_floor_divide=*/    nullptr,
    /*nb_inplace_true_divide=*/     nullptr,
    /*nb_index=*/                   (unaryfunc)CppBits_index,
    /*nb_matrix_multiply=*/         nullptr,
    /*nb_inplace_matrix_multiply=*/ CppBits_imatmul,
};

PyMappingMethods CppBits_as_mapping = {
    /*mp_length=*/        nullptr,
    /*mp_subscript=*/     (binaryfunc)CppBits_subscript,
    /*mp_ass_subscript=*/ (objobjargproc)CppBits_ass_subscript,
};

} // anonymous namespace

PyTypeObject CppBitsType = {
    PyVarObject_HEAD_INIT(nullptr, 0)
    /*tp_name=*/            "_pymtl3_cpp_sim.Bits",
    /*tp_basicsize=*/       sizeof(CppBitsObject),
    /*tp_itemsize=*/        0,
    /*tp_dealloc=*/         (destructor)CppBits_dealloc,
    /*tp_vectorcall_offset=*/0,
    /*tp_getattr=*/         nullptr,
    /*tp_setattr=*/         nullptr,
    /*tp_as_async=*/        nullptr,
    /*tp_repr=*/            (reprfunc)CppBits_repr,
    /*tp_as_number=*/       &CppBits_as_number,
    /*tp_as_sequence=*/     nullptr,
    /*tp_as_mapping=*/      &CppBits_as_mapping,
    /*tp_hash=*/            (hashfunc)CppBits_hash,
    /*tp_call=*/            nullptr,
    /*tp_str=*/             (reprfunc)CppBits_str,
    /*tp_getattro=*/        nullptr,
    /*tp_setattro=*/        nullptr,
    /*tp_as_buffer=*/       nullptr,
    /*tp_flags=*/           Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE,
    /*tp_doc=*/             "C++ fixed-bitwidth Bits type for PyMTL3",
    /*tp_traverse=*/        nullptr,
    /*tp_clear=*/           nullptr,
    /*tp_richcompare=*/     CppBits_richcompare,
    /*tp_weaklistoffset=*/  0,
    /*tp_iter=*/            nullptr,
    /*tp_iternext=*/        nullptr,
    /*tp_methods=*/         CppBits_methods,
    /*tp_members=*/         nullptr,
    /*tp_getset=*/          CppBits_getset,
    /*tp_base=*/            nullptr,
    /*tp_dict=*/            nullptr,
    /*tp_descr_get=*/       nullptr,
    /*tp_descr_set=*/       nullptr,
    /*tp_dictoffset=*/      0,
    /*tp_init=*/            nullptr,
    /*tp_alloc=*/           nullptr,
    /*tp_new=*/             CppBits_new,
    /*tp_free=*/            nullptr,
    /*tp_is_gc=*/           nullptr,
    /*tp_bases=*/           nullptr,
    /*tp_mro=*/             nullptr,
    /*tp_cache=*/           nullptr,
    /*tp_subclasses=*/      nullptr,
    /*tp_weaklist=*/        nullptr,
    /*tp_del=*/             nullptr,
    /*tp_version_tag=*/     0,
    /*tp_finalize=*/        nullptr,
    /*tp_vectorcall=*/      nullptr,
};

// =========================================================================
// Public C++ Constructors & Helpers
// =========================================================================

CppBitsObject* CppBits_NewU64(uint32_t nbits, uint64_t val) {
    CppBitsObject* self;
    if (g_freelist_top > 0) {
        self = g_freelist[--g_freelist_top];
        Py_SET_REFCNT(self, 1);
    } else {
        self = reinterpret_cast<CppBitsObject*>(CppBitsType.tp_alloc(&CppBitsType, 0));
        if (!self) return nullptr;
    }
    self->nbits = nbits;
    self->nwords = 1;
    self->val = val & bit_mask64(nbits);
    self->next = 0;
    self->big_val = nullptr;
    self->big_next = nullptr;
    return self;
}

CppBitsObject* CppBits_NewBig(uint32_t nbits) {
    uint32_t nwords = calc_nwords(nbits);
    auto* self = reinterpret_cast<CppBitsObject*>(CppBitsType.tp_alloc(&CppBitsType, 0));
    if (!self) return nullptr;
    self->nbits = nbits;
    self->nwords = nwords;
    self->val = 0;
    self->next = 0;
    uint64_t* buf = new uint64_t[2 * nwords]();
    self->big_val = buf;
    self->big_next = buf + nwords;
    return self;
}

CppBitsObject* CppBits_Clone(const CppBitsObject* src) {
    if (src->nwords == 1) {
        return CppBits_NewU64(src->nbits, bits_read_u64(src));
    }
    auto* dst = CppBits_NewBig(src->nbits);
    if (!dst) return nullptr;
    std::memcpy(dst->big_val, src->big_val, src->nwords * sizeof(uint64_t));
    return dst;
}

bool cpp_bits_from_pylong_checked(PyObject* py_int, uint32_t nbits, bool allow_signed,
                                  bool trunc_int, uint64_t* out_words, uint32_t nwords)
{
    return extract_pylong_to_words(py_int, nbits, allow_signed, trunc_int, out_words, nwords);
}

PyObject* cpp_bits_to_pylong_uint(const CppBitsObject* b) {
    uint64_t scratch = 0;
    return words_to_pylong(get_val_words(b, scratch), b->nwords);
}

// =========================================================================
// Fast Module-Level Helper Functions (concat, trunc, zext, sext, reduce_*)
// =========================================================================

PyObject* cpp_concat(PyObject*, PyObject* const* args, Py_ssize_t nargs) {
    uint32_t total_bits = 0;
    for (Py_ssize_t i = 0; i < nargs; ++i) {
        if (!PyObject_TypeCheck(args[i], &CppBitsType)) {
            PyErr_SetString(PyExc_TypeError, "concat() arguments must be Bits objects");
            return nullptr;
        }
        total_bits += reinterpret_cast<const CppBitsObject*>(args[i])->nbits;
    }
    if (total_bits < 1 || total_bits >= 1024) {
        PyErr_Format(PyExc_ValueError, "concat() total bitwidth %u out of range", total_bits);
        return nullptr;
    }
    if (total_bits <= 64) {
        uint64_t acc = 0;
        for (Py_ssize_t i = 0; i < nargs; ++i) {
            const auto* b = reinterpret_cast<const CppBitsObject*>(args[i]);
            uint64_t bv = bits_read_u64(b);
            acc = (b->nbits == 64) ? bv : ((acc << b->nbits) | bv);
        }
        return reinterpret_cast<PyObject*>(CppBits_NewU64(total_bits, acc));
    }
    auto* res = CppBits_NewBig(total_bits);
    if (!res) return nullptr;
    uint32_t bit_pos = total_bits;
    for (Py_ssize_t i = 0; i < nargs; ++i) {
        const auto* b = reinterpret_cast<const CppBitsObject*>(args[i]);
        bit_pos -= b->nbits;
        bits_copy_slice(res, bit_pos, b, 0, b->nbits);
    }
    return reinterpret_cast<PyObject*>(res);
}

static bool resolve_target_width(PyObject* w_obj, uint32_t& out_nbits, PyTypeObject*& out_type) {
    if (PyLong_Check(w_obj)) {
        long w = PyLong_AsLong(w_obj);
        if (w < 1 || w >= 1024) {
            PyErr_Format(PyExc_ValueError, "Invalid target width %ld", w);
            return false;
        }
        out_nbits = static_cast<uint32_t>(w);
        out_type = &CppBitsType;
        return true;
    }
    if (PyType_Check(w_obj) && PyType_IsSubtype(reinterpret_cast<PyTypeObject*>(w_obj), &CppBitsType)) {
        PyObject* nb = PyObject_GetAttrString(w_obj, "nbits");
        if (!nb) return false;
        long w = PyLong_AsLong(nb);
        Py_DECREF(nb);
        if (w < 1 || w >= 1024) {
            PyErr_Format(PyExc_ValueError, "Invalid target width %ld", w);
            return false;
        }
        out_nbits = static_cast<uint32_t>(w);
        out_type = reinterpret_cast<PyTypeObject*>(w_obj);
        return true;
    }
    PyErr_SetString(PyExc_AssertionError, "Target width must be int or Bits subclass");
    return false;
}

static CppBitsObject* alloc_bits_of_type(PyTypeObject* type, uint32_t nbits) {
    uint32_t nwords = calc_nwords(nbits);
    if (type == &CppBitsType) {
        return (nwords == 1) ? CppBits_NewU64(nbits, 0) : CppBits_NewBig(nbits);
    }
    auto* self = reinterpret_cast<CppBitsObject*>(type->tp_alloc(type, 0));
    if (!self) return nullptr;
    self->nbits = nbits;
    self->nwords = nwords;
    self->val = 0;
    self->next = 0;
    self->big_val = nullptr;
    self->big_next = nullptr;
    if (nwords > 1) {
        uint64_t* buf = new uint64_t[2 * nwords]();
        self->big_val = buf;
        self->big_next = buf + nwords;
    }
    return self;
}

PyObject* cpp_trunc(PyObject*, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs != 2) {
        PyErr_SetString(PyExc_TypeError, "trunc() takes exactly 2 arguments");
        return nullptr;
    }
    if (!PyObject_TypeCheck(args[0], &CppBitsType)) {
        PyErr_SetString(PyExc_TypeError, "trunc() first arg must be Bits");
        return nullptr;
    }
    const auto* src = reinterpret_cast<const CppBitsObject*>(args[0]);
    uint32_t dst_nbits = 0;
    PyTypeObject* dst_type = nullptr;
    if (!resolve_target_width(args[1], dst_nbits, dst_type)) return nullptr;
    if (PyLong_Check(args[1]) && dst_nbits > src->nbits) {
        PyErr_SetString(PyExc_AssertionError, "trunc() target width must be <= source width");
        return nullptr;
    }
    auto* dst = alloc_bits_of_type(dst_type, dst_nbits);
    if (!dst) return nullptr;
    if (dst->nwords == 1) {
        dst->val = bits_read_u64(src) & bit_mask64(dst_nbits);
    } else {
        uint64_t scratch = 0;
        const uint64_t* sw = get_val_words(src, scratch);
        uint32_t copy_words = std::min(dst->nwords, src->nwords);
        std::memcpy(dst->big_val, sw, copy_words * sizeof(uint64_t));
        dst->big_val[dst->nwords - 1] &= top_word_mask(dst_nbits);
    }
    return reinterpret_cast<PyObject*>(dst);
}

PyObject* cpp_zext(PyObject*, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs != 2) {
        PyErr_SetString(PyExc_TypeError, "zext() takes exactly 2 arguments");
        return nullptr;
    }
    if (!PyObject_TypeCheck(args[0], &CppBitsType)) {
        PyErr_SetString(PyExc_TypeError, "zext() first arg must be Bits");
        return nullptr;
    }
    const auto* src = reinterpret_cast<const CppBitsObject*>(args[0]);
    uint32_t dst_nbits = 0;
    PyTypeObject* dst_type = nullptr;
    if (!resolve_target_width(args[1], dst_nbits, dst_type)) return nullptr;
    if (dst_nbits < src->nbits) {
        PyErr_SetString(PyExc_AssertionError, "zext() target width must be >= source width");
        return nullptr;
    }
    auto* dst = alloc_bits_of_type(dst_type, dst_nbits);
    if (!dst) return nullptr;
    if (dst->nwords == 1) {
        dst->val = bits_read_u64(src);
    } else if (src->nwords == 1) {
        dst->big_val[0] = bits_read_u64(src);
    } else {
        std::memcpy(dst->big_val, src->big_val, src->nwords * sizeof(uint64_t));
    }
    return reinterpret_cast<PyObject*>(dst);
}

PyObject* cpp_sext(PyObject*, PyObject* const* args, Py_ssize_t nargs) {
    if (nargs != 2) {
        PyErr_SetString(PyExc_TypeError, "sext() takes exactly 2 arguments");
        return nullptr;
    }
    if (!PyObject_TypeCheck(args[0], &CppBitsType)) {
        PyErr_SetString(PyExc_TypeError, "sext() first arg must be Bits");
        return nullptr;
    }
    const auto* src = reinterpret_cast<const CppBitsObject*>(args[0]);
    uint32_t dst_nbits = 0;
    PyTypeObject* dst_type = nullptr;
    if (!resolve_target_width(args[1], dst_nbits, dst_type)) return nullptr;
    if (dst_nbits < src->nbits) {
        PyErr_SetString(PyExc_AssertionError, "sext() target width must be >= source width");
        return nullptr;
    }
    auto* dst = alloc_bits_of_type(dst_type, dst_nbits);
    if (!dst) return nullptr;

    if (dst->nwords == 1) {
        dst->val = sext_u64(bits_read_u64(src), src->nbits, dst_nbits);
        return reinterpret_cast<PyObject*>(dst);
    }

    // Wide destination
    uint64_t scratch = 0;
    const uint64_t* sw = get_val_words(src, scratch);
    std::memcpy(dst->big_val, sw, src->nwords * sizeof(uint64_t));
    uint32_t msb_w = (src->nbits - 1) >> 6;
    uint32_t msb_b = (src->nbits - 1) & 63U;
    if ((sw[msb_w] >> msb_b) & 1ULL) {
        uint32_t rem = src->nbits & 63U;
        if (rem != 0) {
            dst->big_val[src->nwords - 1] |= ~((uint64_t(1) << rem) - 1ULL);
        }
        for (uint32_t i = src->nwords; i < dst->nwords; ++i) {
            dst->big_val[i] = ~uint64_t(0);
        }
        dst->big_val[dst->nwords - 1] &= top_word_mask(dst_nbits);
    }
    return reinterpret_cast<PyObject*>(dst);
}

PyObject* cpp_reduce_and(PyObject*, PyObject* arg) {
    if (!PyObject_TypeCheck(arg, &CppBitsType)) {
        PyErr_SetString(PyExc_TypeError, "Cannot call reduce_and on non-Bits");
        return nullptr;
    }
    const auto* b = reinterpret_cast<const CppBitsObject*>(arg);
    if (b->nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(1, reduce_and_u64(bits_read_u64(b), b->nbits)));
    }
    for (uint32_t i = 0; i + 1 < b->nwords; ++i) {
        if (b->big_val[i] != ~uint64_t(0)) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(1, 0));
        }
    }
    uint64_t ok = (b->big_val[b->nwords - 1] == top_word_mask(b->nbits)) ? 1ULL : 0ULL;
    return reinterpret_cast<PyObject*>(CppBits_NewU64(1, ok));
}

PyObject* cpp_reduce_or(PyObject*, PyObject* arg) {
    if (PyObject_TypeCheck(arg, &CppBitsType)) {
        const auto* b = reinterpret_cast<const CppBitsObject*>(arg);
        if (b->nwords == 1) {
            return reinterpret_cast<PyObject*>(CppBits_NewU64(1, bits_read_u64(b) != 0 ? 1ULL : 0ULL));
        }
        for (uint32_t i = 0; i < b->nwords; ++i) {
            if (b->big_val[i] != 0) {
                return reinterpret_cast<PyObject*>(CppBits_NewU64(1, 1));
            }
        }
        return reinterpret_cast<PyObject*>(CppBits_NewU64(1, 0));
    }
    int truth = PyObject_IsTrue(arg);
    if (truth < 0) return nullptr;
    return reinterpret_cast<PyObject*>(CppBits_NewU64(1, truth ? 1ULL : 0ULL));
}

PyObject* cpp_reduce_xor(PyObject*, PyObject* arg) {
    if (!PyObject_TypeCheck(arg, &CppBitsType)) {
        PyErr_SetString(PyExc_TypeError, "Cannot call reduce_xor on non-Bits");
        return nullptr;
    }
    const auto* b = reinterpret_cast<const CppBitsObject*>(arg);
    if (b->nwords == 1) {
        return reinterpret_cast<PyObject*>(CppBits_NewU64(1, reduce_xor_u64(bits_read_u64(b), b->nbits)));
    }
    uint64_t x = 0;
    for (uint32_t i = 0; i < b->nwords; ++i) x ^= b->big_val[i];
    return reinterpret_cast<PyObject*>(
        CppBits_NewU64(1, static_cast<uint64_t>(__builtin_parityll(x))));
}
