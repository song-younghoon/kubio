// glibc's process-local PC histogram, used only by the profiling experiment.
// The launcher supplies the checked PIE .text offset and length at compile time.
#define _GNU_SOURCE
#include <link.h>
#include <stdio.h>
#include <sys/time.h>
#include <unistd.h>

static unsigned short bins[(TEXT_SIZE + 1) / 2];

static int start(struct dl_phdr_info *info, size_t size, void *unused) {
    (void)size;
    (void)unused;
    if (info->dlpi_name[0] != '\0')
        return 0;
    struct itimerval timer = {{0, 1000}, {0, 1000}};
    if (profil(bins, sizeof bins, info->dlpi_addr + TEXT_VMA, 65536) ||
        setitimer(ITIMER_PROF, &timer, NULL))
        _exit(70);
    return 1;
}

__attribute__((constructor)) static void enable(void) {
    if (dl_iterate_phdr(start, NULL) != 1)
        _exit(70);
}

__attribute__((destructor)) static void save(void) {
    if (profil(bins, 0, 0, 0))
        _exit(71);
    FILE *out = fopen("sample.pc", "wx");
    if (!out || fwrite(bins, 1, sizeof bins, out) != sizeof bins || fclose(out))
        _exit(71);
}
