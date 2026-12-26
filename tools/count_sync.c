/* Optional Linux instrumentation for measure_sqlite.py only.
 * Count completed calls on the synthetic databases. No buffers, names or
 * per-request records are emitted. Always forward the original operation.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

typedef unsigned long long Count;
/* The two probes use one thread and one synthetic database per process.
 * Return null instead of a partial distribution on overflow. */
#define LIMIT 16384
static Count latency[4][LIMIT], journal_high_water[LIMIT], journal_end;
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
        Count n = counts[i].fsyncs + counts[i].fdatasyncs;
        if (n < LIMIT) latency[i][n] = elapsed;
        if (i == 0) {
            /* For these DELETE/FULL probes only: the largest journal write
             * end offset since the preceding database sync, not disk I/O. */
            if (n < LIMIT) journal_high_water[n] = journal_end;
            journal_end = 0;
        }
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
        if (i == 1 && rc > 0 && offset >= 0) {
            Count end = (Count)offset + (Count)rc;
            if (end > journal_end) journal_end = end;
        }
    }
    errno = saved;
    return rc;
}

static int compare(const void *a, const void *b) {
    Count left = *(const Count *)a, right = *(const Count *)b;
    return (left > right) - (left < right);
}

static void distribution(Count *values, Count n) {
    if (!n || n > LIMIT) {
        fprintf(stderr, "null");
        return;
    }
    qsort(values, n, sizeof *values, compare);
    /* Nearest rank: ceil(n*p/100) - 1 for zero-based arrays. */
    fprintf(stderr, "{\"n\":%llu,\"p50\":%llu,\"p95\":%llu,\"p99\":%llu,\"max\":%llu}",
            n, values[(50*n - 1)/100], values[(95*n - 1)/100], values[(99*n - 1)/100], values[n-1]);
}

__attribute__((destructor)) static void show_meter(void) {
    fprintf(stderr, "{");
    for (int i = 0; i < 4; i++) {
        fprintf(stderr, "%s\"%s\":{\"fsync\":%llu,\"fdatasync\":%llu,\"sync_ns\":%llu,"
                "\"pwrite_calls\":%llu,\"pwrite_bytes\":%llu,\"sync_latency_ns\":", i ? "," : "", labels[i],
                counts[i].fsyncs, counts[i].fdatasyncs, counts[i].sync_ns,
                counts[i].pwrite_calls, counts[i].pwrite_bytes);
        distribution(latency[i], counts[i].fsyncs + counts[i].fdatasyncs);
        if (i == 1) {
            fprintf(stderr, ",\"high_water_at_db_sync_bytes\":");
            distribution(journal_high_water, counts[i].pwrite_calls ? counts[0].fsyncs + counts[0].fdatasyncs : 0);
        }
        fprintf(stderr, "}");
    }
    fprintf(stderr, "}\n");
}
