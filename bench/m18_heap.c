// Diagnostic processes only. Observe glibc without interposing allocation calls.
#include <fcntl.h>
#include <malloc.h>
#include <pthread.h>
#include <stdio.h>
#include <unistd.h>

static void *observe(void *unused) {
    (void)unused;
    int fd = open("probe.fifo", O_RDWR | O_CLOEXEC);
    if (fd < 0) return NULL;
    char command;
    while (read(fd, &command, 1) == 1) {
        if (command == 'q') break;
        int trimmed = command == 't' ? malloc_trim(0) : -1;
        struct mallinfo2 m = mallinfo2();
        dprintf(STDOUT_FILENO, "heap %zu %zu %zu %d\n", m.uordblks,
                m.fordblks, m.hblkhd, trimmed);
    }
    close(fd);
    return NULL;
}

__attribute__((constructor))
static void start_observer(void) {
    pthread_t thread;
    if (pthread_create(&thread, NULL, observe, NULL) == 0) pthread_detach(thread);
}
