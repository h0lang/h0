/* Write a sibling file completely before replacing a document. */
#if defined(_WIN32)
#include <windows.h>

static uint64_t nb_host_replace(const unsigned char *path, uint64_t len, const unsigned char *data, uint64_t size) {
    if (!len || len > 32746 || memchr(path, 0, (size_t)len)) return UINT64_MAX;
    wchar_t *names = malloc(((size_t)len * 2 + 22) * sizeof(*names));
    if (!names) return UINT64_MAX;
    int chars = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)path, (int)len, names, (int)len);
    if (!chars) { free(names); return UINT64_MAX; }
    names[chars] = 0;
    DWORD attrs = GetFileAttributesW(names);
    if (attrs != INVALID_FILE_ATTRIBUTES && attrs & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)) {
        free(names);
        return UINT64_MAX;
    }
    wchar_t *temp = names + chars + 1;
    int parent = chars;
    while (parent && names[parent - 1] != L'/' && names[parent - 1] != L'\\') --parent;
    if (!parent && chars >= 2 && names[1] == L':') parent = 2;
    memcpy(temp, names, (size_t)parent * sizeof(*temp));
    memcpy(temp + parent, L".h0-", 4 * sizeof(*temp));
    temp[parent + 20] = 0;
    static LONG counter;
    static const wchar_t hex[] = L"0123456789abcdef";
    HANDLE file = INVALID_HANDLE_VALUE;
    for (unsigned retry = 0; retry < 32; ++retry) {
        uint64_t id = ((uint64_t)GetCurrentProcessId() << 32) | (uint32_t)InterlockedIncrement(&counter);
        for (unsigned n = 0; n < 16; ++n) temp[parent + 19 - n] = hex[(id >> (n * 4)) & 15];
        file = CreateFileW(temp, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
        if (file != INVALID_HANDLE_VALUE || GetLastError() != ERROR_FILE_EXISTS) break;
    }
    uint64_t saved = UINT64_MAX;
    if (file != INVALID_HANDLE_VALUE) {
        uint64_t offset = 0;
        while (offset < size) {
            DWORD step = (DWORD)(size - offset > (1u << 30) ? (1u << 30) : size - offset), written;
            if (!WriteFile(file, data + offset, step, &written, NULL) || !written) break;
            offset += written;
        }
        BOOL ok = offset == size && FlushFileBuffers(file);
        BOOL closed = CloseHandle(file);
        if (ok && closed && MoveFileExW(temp, names, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
            saved = size;
        else
            DeleteFileW(temp);
    }
    free(names);
    return saved;
}
#else
#include <sys/types.h>
#include <sys/stat.h>
#include <unistd.h>

extern int mkstemp(char *);
extern int lstat(const char *, struct stat *);
extern int fchmod(int, mode_t);

static uint64_t nb_host_replace(const unsigned char *path, uint64_t len, const unsigned char *data, uint64_t size) {
    static const char suffix[] = ".h0-XXXXXX";
    if (!len || len > (SIZE_MAX - 1 - sizeof(suffix)) / 2 || memchr(path, 0, (size_t)len)) return UINT64_MAX;
    char *names = malloc((size_t)len * 2 + 1 + sizeof(suffix));
    if (!names) return UINT64_MAX;
    char *temp = names + len + 1;
    memcpy(names, path, (size_t)len);
    names[len] = 0;
    struct stat prior;
    int exists = lstat(names, &prior) == 0;
    if (exists ? !S_ISREG(prior.st_mode) : errno != ENOENT) { free(names); return UINT64_MAX; }
    size_t parent = (size_t)len;
    while (parent && path[parent - 1] != '/') --parent;
    memcpy(temp, path, parent);
    memcpy(temp + parent, suffix, sizeof(suffix));
    int file = mkstemp(temp);
    uint64_t saved = UINT64_MAX;
    if (file >= 0) {
        uint64_t offset = 0;
        while (offset < size) {
            size_t step = (size_t)(size - offset > (1u << 30) ? (1u << 30) : size - offset);
            ssize_t written = write(file, data + offset, step);
            if (written < 0 && errno == EINTR) continue;
            if (written <= 0) break;
            offset += (uint64_t)written;
        }
        int ok = offset == size && (!exists || fchmod(file, prior.st_mode & 0777) == 0) && fsync(file) == 0;
        int closed = close(file);
        if (ok && closed == 0 && rename(temp, names) == 0)
            saved = size;
        else
            unlink(temp);
    }
    free(names);
    return saved;
}
#endif
