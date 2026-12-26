/* Optional Linux instrumentation for measure_sqlite.py only.
 * Count completed calls on the synthetic databases. No buffers, names or
 * per-request records are emitted. Always forward the original operation.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

typedef unsigned long long Count;
static struct {
    Count fsyncs, fdatasyncs, sync_ns, pwrite_calls, pwrite_bytes;
} counts[4];
static const char *labels[] = {"database", "journal", "directory", "other"};
static int (*sync_file)(int), (*sync_data)(int);
static ssize_t (*write_at)(int, const void *, size_t, off64_t);

__attribute__((constructor)) static void init_meter(void) {
    sync_file = dlsym(RTLD_NEXT, "fsync");
    sync_data = dlsym(RTLD_NEXT, "fdatasync");
    write_at = dlsym(RTLD_NEXT, "pwrite64");
    if (!sync_file || !sync_data || !write_at) _exit(125);
}

static int group(int fd) {
    char key[64], path[PATH_MAX];
    snprintf(key, sizeof key, "/proc/self/fd/%d", fd);
    ssize_t n = readlink(key, path, sizeof path - 1);
    if (n < 0) return 3;
    path[n] = 0;
    char *name = strrchr(path, '/');
    if (!name) return 3;
    if (!strcmp(name, "/board.sqlite3") || !strcmp(name, "/usage.sqlite3")) return 0;
    if (!strcmp(name, "/board.sqlite3-journal") || !strcmp(name, "/usage.sqlite3-journal")) return 1;
    struct stat info;
    return !fstat(fd, &info) && S_ISDIR(info.st_mode) ? 2 : 3;
}

static Count now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (Count)t.tv_sec * 1000000000 + t.tv_nsec;
}

static int timed_sync(int fd, int data) {
    Count start = now_ns();
    int rc = data ? sync_data(fd) : sync_file(fd);
    int saved = errno;
    Count elapsed = now_ns() - start;
    if (rc == 0) {
        int i = group(fd);
        if (data) counts[i].fdatasyncs++;
        else counts[i].fsyncs++;
        counts[i].sync_ns += elapsed;
    }
    errno = saved;
    return rc;
}

int fsync(int fd) { return timed_sync(fd, 0); }
int fdatasync(int fd) { return timed_sync(fd, 1); }
ssize_t pwrite64(int fd, const void *buf, size_t len, off64_t offset) {
    ssize_t rc = write_at(fd, buf, len, offset);
    int saved = errno;
    if (rc >= 0) {
        int i = group(fd);
        counts[i].pwrite_calls++;
        counts[i].pwrite_bytes += rc;
    }
    errno = saved;
    return rc;
}

__attribute__((destructor)) static void show_meter(void) {
    fprintf(stderr, "{");
    for (int i = 0; i < 4; i++) {
        fprintf(stderr, "%s\"%s\":{\"fsync\":%llu,\"fdatasync\":%llu,\"sync_ns\":%llu,"
                "\"pwrite_calls\":%llu,\"pwrite_bytes\":%llu}", i ? "," : "", labels[i],
                counts[i].fsyncs, counts[i].fdatasyncs, counts[i].sync_ns,
                counts[i].pwrite_calls, counts[i].pwrite_bytes);
    }
    fprintf(stderr, "}\n");
}
