/*
 * ========================================================================
 * multicore_dot_product.c
 * ========================================================================
 * Multithreaded RV64GC shared-memory coherence workload for co-simulating
 * N PyMTL3 RTL RV64GC cores with gem5 Ruby CHI.
 *
 * Exercises across all N cores concurrently:
 *   - RV64I + RV64C (16-bit compressed instructions) + Zicsr (mhartid)
 *   - RV64M (64-bit integer multiply/divide)
 *   - RV64A (amoadd.d atomic barrier + lr.d/sc.d CAS spinlock contention)
 *   - RV64FD (IEEE-754 double-precision SAXPY, dot product, and fsqrt.d)
 *   - gem5 Ruby CHI cache coherence (cross-core dirty-line transfers,
 *     invalidation snoops on barrier flags, and LL/SC monitor coherence)
 *
 * Compiled freestanding with:
 *   clang --target=riscv64-unknown-elf -march=rv64gc -mabi=lp64d \
 *         -ffreestanding -nostdlib -fno-math-errno -O2
 */

#include <stdint.h>

#ifndef NUM_CORES
#define NUM_CORES 4
#endif

#ifndef VEC_LEN
#define VEC_LEN 64
#endif

/* Fixed shared result layout at 0x20000 for easy gem5 functional readback */
struct SharedResults {
    volatile uint64_t magic;
    volatile uint64_t num_cores;
    volatile uint64_t atomic_lock_sum;
    volatile uint64_t atomic_fetch_add_count;
    volatile uint64_t global_dot_int;
    volatile double   global_dot_f64;
    volatile double   global_sqrt_f64;
    volatile uint64_t partial_int[16];
};

#define SHARED_RESULTS ((struct SharedResults *)0x20000ULL)

/* Shared coherent arrays placed on separate cache lines */
__attribute__((aligned(64))) volatile double vec_a[VEC_LEN];
__attribute__((aligned(64))) volatile double vec_b[VEC_LEN];
__attribute__((aligned(64))) volatile double vec_c[VEC_LEN];
__attribute__((aligned(64))) volatile double partial_dot[16];

/* Sense-reversing shared-memory barrier (exercises CHI atomic + snoop traffic) */
__attribute__((aligned(64))) volatile int64_t barrier_count = 0;
__attribute__((aligned(64))) volatile int64_t barrier_sense = 0;

/* CAS (lr.d/sc.d) spinlock protecting shared accumulator */
__attribute__((aligned(64))) volatile int64_t cas_lock = 0;
__attribute__((aligned(64))) volatile uint64_t lock_protected_sum = 0;
__attribute__((aligned(64))) volatile int64_t atomic_done_cnt = 0;

static inline uint64_t read_mhartid(void) {
    uint64_t id;
    __asm__ volatile("csrr %0, mhartid" : "=r"(id));
    return id;
}

static inline void write_proc2mngr(uint64_t val) {
    __asm__ volatile("csrw 0x7c0, %0" :: "r"(val));
}

static inline void fence_rw(void) {
    __asm__ volatile("fence rw, rw" ::: "memory");
}

static void barrier_wait(int64_t *local_sense) {
    int64_t my_sense = !(*local_sense);
    *local_sense = my_sense;
    fence_rw();
    int64_t arrived = __atomic_fetch_add(&barrier_count, 1, __ATOMIC_ACQ_REL) + 1;
    if (arrived == NUM_CORES) {
        __atomic_store_n(&barrier_count, 0, __ATOMIC_RELAXED);
        fence_rw();
        __atomic_store_n(&barrier_sense, my_sense, __ATOMIC_RELEASE);
    } else {
        while (__atomic_load_n(&barrier_sense, __ATOMIC_ACQUIRE) != my_sense) {
            /* Spin polling coherent shared cache line via Ruby CHI */
        }
    }
}

static void spin_lock(volatile int64_t *lock) {
    for (;;) {
        int64_t expected = 0;
        if (__atomic_compare_exchange_n(
                lock, &expected, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
            return;
        }
        while (__atomic_load_n(lock, __ATOMIC_RELAXED) != 0) {
        }
    }
}

static void spin_unlock(volatile int64_t *lock) {
    __atomic_store_n(lock, 0, __ATOMIC_RELEASE);
}

void main_multicore(void);

__attribute__((section(".text.start"), naked))
void _start(void) {
    /* Each hart sets up its own private 16 KiB stack at 0x40000 + (hartid+1)*0x4000 */
    __asm__ volatile(
        "csrr t0, mhartid\n"
        "addi t0, t0, 1\n"
        "slli t0, t0, 14\n"
        "li   t1, 0x40000\n"
        "add  sp, t1, t0\n"
        "call main_multicore\n"
        "ebreak\n"
    );
}

void main_multicore(void) {
    uint64_t hid = read_mhartid();
    int64_t local_sense = 0;

    uint64_t chunk = VEC_LEN / NUM_CORES;
    uint64_t start = hid * chunk;
    uint64_t end   = (hid == (NUM_CORES - 1)) ? VEC_LEN : (start + chunk);

    /* Phase 1: Parallel initialization of shared arrays A and B */
    for (uint64_t i = start; i < end; ++i) {
        vec_a[i] = (double)(i + 1) * 0.5;   /* 0.5, 1.0, 1.5, ... */
        vec_b[i] = (double)((i % 8) + 1);   /* 1.0 .. 8.0 */
    }
    barrier_wait(&local_sense);

    /* Phase 2: Parallel double-precision SAXPY (C = 2.0*A + B) + local dot(A, C) */
    double alpha = 2.0;
    double local_dot = 0.0;
    for (uint64_t i = start; i < end; ++i) {
        double a = vec_a[i];
        double c = alpha * a + vec_b[i];
        vec_c[i] = c;
        local_dot += a * c;
    }
    partial_dot[hid] = local_dot;

    /* Exercise RV64A lr.d/sc.d CAS spinlock + amoadd.d across all cores */
    spin_lock(&cas_lock);
    lock_protected_sum += (hid + 1) * 100;
    spin_unlock(&cas_lock);

    __atomic_fetch_add(&atomic_done_cnt, 1, __ATOMIC_SEQ_CST);

    /* Barrier 2: ensure all cores' partial_dot[] & vec_c[] writes are visible */
    barrier_wait(&local_sense);

    /* Phase 3: Core 0 performs cross-core coherent reduction & publishes results */
    if (hid == 0) {
        double total_dot = 0.0;
        for (uint64_t k = 0; k < NUM_CORES; ++k) {
            double pk = partial_dot[k];
            total_dot += pk;
            SHARED_RESULTS->partial_int[k] = (uint64_t)pk;
        }
        double root = __builtin_sqrt(total_dot);

        SHARED_RESULTS->magic                  = 0xCAFEBABE12345678ULL;
        SHARED_RESULTS->num_cores              = NUM_CORES;
        SHARED_RESULTS->atomic_lock_sum        = lock_protected_sum;
        SHARED_RESULTS->atomic_fetch_add_count = (uint64_t)atomic_done_cnt;
        SHARED_RESULTS->global_dot_f64         = total_dot;
        SHARED_RESULTS->global_sqrt_f64        = root;
        SHARED_RESULTS->global_dot_int         = (uint64_t)total_dot;
        fence_rw();

        write_proc2mngr((uint64_t)total_dot);
    } else {
        write_proc2mngr((uint64_t)local_dot);
    }
}
