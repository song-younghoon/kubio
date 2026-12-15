// Linux glibc only. Count public allocator entries in the instrumented process.
// Counters are per process and include initialization, parity and warmup.
#include <stdatomic.h>
#include <stdio.h>
#include <sys/resource.h>
#include <unistd.h>

extern void *__libc_malloc(size_t);
extern void *__libc_realloc(void *, size_t);
extern void *__libc_calloc(size_t, size_t);
static _Atomic unsigned long calls, bytes;

static void count(size_t size) {
    atomic_fetch_add_explicit(&calls, 1, memory_order_relaxed);
    atomic_fetch_add_explicit(&bytes, size, memory_order_relaxed);
}

void *malloc(size_t size) {
    count(size);
    return __libc_malloc(size);
}

void *calloc(size_t n, size_t size) {
    count(n * size);
    return __libc_calloc(n, size);
}

void *realloc(void *ptr, size_t size) {
    count(size);
    return __libc_realloc(ptr, size);
}

__attribute__((destructor)) static void finish(void) {
    struct rusage r;
    FILE *out = fopen("usage.json", "wx");
    if (!out || getrusage(RUSAGE_SELF, &r))
        _exit(72);
    fprintf(out, "{\"alloc_calls\":%lu,\"requested_bytes\":%lu,"
                 "\"voluntary_switches\":%ld,\"involuntary_switches\":%ld}\n",
            atomic_load(&calls), atomic_load(&bytes), r.ru_nvcsw, r.ru_nivcsw);
    fclose(out);
}
