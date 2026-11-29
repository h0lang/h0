"""C target support for the bundled H0 host modules."""
from pathlib import Path

from h0_host_net import TCP, TCP_OPERATIONS
from h0_opt import nodes, reachable_functions
from h0_syntax import H0Error


GUI_OPERATIONS = {
    "gui_open": ((3, (0,), ()), "(const unsigned char *title, uint64_t size, uint64_t w, uint64_t h)",
                 "return nb_gui_open(title, size, w, h);"),
    "gui_rect": ((5, (), ()), "(uint64_t x, uint64_t y, uint64_t w, uint64_t h, uint64_t rgb)",
                 "return nb_gui_rect(x, y, w, h, rgb);"),
    "gui_text": ((4, (2,), ()), "(uint64_t x, uint64_t y, const unsigned char *text, uint64_t size, uint64_t rgb)",
                 "return nb_gui_text(x, y, text, size, rgb);"),
    "gui_present": ((0, (), ()), "(void)", "return nb_gui_present();"),
    "gui_event": ((0, (), ()), "(void)", "return nb_gui_event();"),
    "gui_close": ((0, (), ()), "(void)", "return nb_gui_close();"),
    "gui_measure": ((1, (0,), ()), "(const unsigned char *text, uint64_t size)",
                    "return nb_gui_measure(text, size);"),
}
FILE_REPLACE = "file_replace"
FILE_SEEK = "file_seek"
FILE_APPEND = "file_append"
FILE_UPDATE = "file_update"
OPTIONAL_HOST_OPERATIONS = {*GUI_OPERATIONS, FILE_REPLACE, FILE_SEEK, FILE_APPEND, FILE_UPDATE, "tcp_connect"}


OPERATIONS = {
    "get": ((0, (), ()), "(void)", """
    int byte = fgetc(stdin);
    if (byte != EOF) return (unsigned char)byte;
    return ferror(stdin) ? UINT64_MAX : 256;
"""),
    "put": ((1, (), ()), "(uint64_t byte)", """
    return fputc((unsigned char)byte, stdout) == EOF ? UINT64_MAX : 1;
"""),
    "stdin": ((1, (0,), (0,)), "(unsigned char *data, uint64_t len)", """
    if (!len) return 0;
    size_t count = fread(data, 1, (size_t)len, stdin);
    return ferror(stdin) ? UINT64_MAX : count;
"""),
    "stdout": ((1, (0,), ()), "(const unsigned char *data, uint64_t len)", """
    return !len || fwrite(data, 1, (size_t)len, stdout) == len ? len : UINT64_MAX;
"""),
    "flush": ((0, (), ()), "(void)", """
    return fflush(stdout) == 0 ? 0 : UINT64_MAX;
"""),
    "stderr": ((1, (0,), ()), "(const unsigned char *data, uint64_t len)", """
    return !len || fwrite(data, 1, (size_t)len, stderr) == len ? len : UINT64_MAX;
"""),
    "flush_error": ((0, (), ()), "(void)", """
    return fflush(stderr) == 0 ? 0 : UINT64_MAX;
"""),
    "file_open": ((2, (0,), ()), "(const unsigned char *path, uint64_t size, uint64_t writing)", """
    FILE *file = nb_host_open(path, size, writing != 0);
    return file ? (uint64_t)(uintptr_t)file : UINT64_MAX;
"""),
    "file_read_handle": ((2, (1,), (1,)), "(uint64_t handle, unsigned char *data, uint64_t len)", """
    FILE *file = (FILE *)(uintptr_t)handle;
    size_t count = len ? fread(data, 1, (size_t)len, file) : 0;
    return ferror(file) ? UINT64_MAX : count;
"""),
    "file_write_handle": ((2, (1,), ()), "(uint64_t handle, const unsigned char *data, uint64_t len)", """
    FILE *file = (FILE *)(uintptr_t)handle;
    size_t count = len ? fwrite(data, 1, (size_t)len, file) : 0;
    return count == len ? count : UINT64_MAX;
"""),
    "file_close": ((1, (), ()), "(uint64_t handle)", """
    return fclose((FILE *)(uintptr_t)handle) ? UINT64_MAX : 0;
"""),
    FILE_SEEK: ((3, (), ()), None, None),
    FILE_APPEND: ((1, (0,), ()), None, None),
    FILE_UPDATE: ((2, (0,), ()), None, None),
    FILE_REPLACE: ((2, (0, 1), ()), "(const unsigned char *path, uint64_t len, const unsigned char *data, uint64_t size)",
                   "return nb_host_replace(path, len, data, size);"),
} | TCP_OPERATIONS | GUI_OPERATIONS

STANDARD_STREAMS = {
    "get": "stdin", "stdin": "stdin",
    "put": "stdout", "stdout": "stdout", "flush": "stdout",
    "stderr": "stderr", "flush_error": "stderr",
}

BINARY_MODE = """\
#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
static void nb_binary(FILE *file) {
    int fd = _fileno(file);
    if (fd >= 0) _setmode(fd, _O_BINARY);
}
#endif
"""

OPEN = """\
#if defined(_WIN32)
#include <windows.h>
#include <limits.h>
#endif
static FILE *nb_host_open(const unsigned char *path, uint64_t len, int writing) {
    if (!len || memchr(path, 0, (size_t)len)) return NULL;
#if defined(_WIN32)
    if (len > INT_MAX || len >= SIZE_MAX / sizeof(wchar_t)) return NULL;
    wchar_t *name = malloc(((size_t)len + 1) * sizeof(*name));
    if (!name) return NULL;
    int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)path,
                                    (int)len, name, (int)len);
    FILE *file = NULL;
    if (count) {
        name[count] = 0;
        file = _wfopen(name, writing ? L"wb" : L"rb");
    }
#else
    if (len >= SIZE_MAX) return NULL;
    char *name = malloc((size_t)len + 1);
    if (!name) return NULL;
    memcpy(name, path, (size_t)len);
    name[len] = 0;
    FILE *file = fopen(name, writing ? "wb" : "rb");
#endif
    free(name);
    return file;
}
"""


def operation_name(fn):
    name = fn.args[0]
    operation = name.removeprefix("_h0_host_")
    return operation if fn.kind == "extern" and operation != name and operation in OPERATIONS else None


def check_operation(fn, operation):
    signature = OPERATIONS[operation][0]
    if (len(fn.args[1]), fn.byte_params, fn.mut_params) != signature:
        raise H0Error(f"invalid signature for H0 host operation {operation}")


def prepare_optional_host_calls(functions, *, imported_only=False):
    def optional(fn):
        return (not imported_only or fn.pos >> 64 != 0) and operation_name(fn) in OPTIONAL_HOST_OPERATIONS

    if not any(map(optional, functions)):
        return functions
    live = functions if imported_only else reachable_functions(functions)
    used = {node.args[0] for fn in live for node in nodes(fn.args[2]) if node.kind == "call"}
    return tuple(fn for fn in live if not optional(fn) or fn.args[0] in used)


def runtime(functions):
    definitions = []
    file_io = False
    tcp = False
    gui = False
    replace = False
    for fn in functions:
        name = fn.args[0]
        operation = operation_name(fn)
        if operation is None:
            continue
        check_operation(fn, operation)
        _, arguments, body = OPERATIONS[operation]
        if body is None:
            raise H0Error(f"H0 host operation {operation} requires a native x64 target")
        definitions.append(f"static uint64_t h0_{name}{arguments} {{{body}}}")
        file_io |= operation == "file_open"
        tcp |= operation in TCP_OPERATIONS
        gui |= operation in GUI_OPERATIONS
        replace |= operation == FILE_REPLACE
    platform = [TCP] * tcp + [OPEN] * file_io
    if gui:
        platform.append(Path(__file__).with_name("h0_gui.c").read_text(encoding="utf-8"))
    if replace:
        platform.append(Path(__file__).with_name("h0_fs_replace.c").read_text(encoding="utf-8"))
    return "\n".join(platform + definitions)
