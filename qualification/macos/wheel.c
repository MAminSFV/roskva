// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

extern const char *wheel_marker(void);

int main(void)
{
    const char *library = "libroskva_dyld_control.dylib";
    const char *marker = wheel_marker();
    char resolved[PATH_MAX];
    int matches = 0;
    for (uint32_t i = 0; i < _dyld_image_count(); i++) {
        const char *path = _dyld_get_image_name(i);
        if (path == NULL) {
            continue;
        }
        const char *base = strrchr(path, '/');
        if (strcmp(base ? base + 1 : path, library) == 0) {
            if (realpath(path, resolved) == NULL) {
                return 2;
            }
            matches++;
        }
    }
    if (matches != 1) {
        return 3;
    }
    printf("%ld\t%s\t%s\t%d\n", (long)getpid(), marker, resolved,
           getenv("DYLD_LIBRARY_PATH") != NULL);
    fflush(stdout);
    /* The parent samples this running child's mapped files before releasing it. */
    return getchar() == '\n' ? 0 : 4;
}
