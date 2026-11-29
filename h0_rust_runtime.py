"""Self-contained Rust host bindings and the optional executable entry."""
import re

from h0_host import OPERATIONS
from h0_syntax import H0Error

MARKER = "// H0 generated runtime "

READ = """\
fn __h0_read(mut source: impl std::io::Read, mut data: &mut [u8]) -> u64 {
    let size = data.len();
    while !data.is_empty() {
        match source.read(data) {
            Ok(0) => break,
            Ok(count) => data = &mut data[count..],
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => return u64::MAX,
        }
    }
    (size - data.len()) as u64
}"""

WRITE = """\
fn __h0_write(mut target: impl std::io::Write, data: &[u8]) -> u64 {
    target.write_all(data).map_or(u64::MAX, |()| data.len() as u64)
}"""

FILES = """\
std::thread_local! {
    static __H0_FILES: std::cell::RefCell<std::collections::BTreeMap<u64, std::fs::File>> =
        std::cell::RefCell::new(std::collections::BTreeMap::new());
}"""

OPEN = """\
fn __h0_open(path: &[u8], writing: bool) -> u64 {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    if path.is_empty() || path.contains(&0) { return u64::MAX; }
    #[cfg(unix)]
    let path = <std::ffi::OsStr as std::os::unix::ffi::OsStrExt>::from_bytes(path);
    #[cfg(not(unix))]
    let Ok(path) = std::str::from_utf8(path) else { return u64::MAX };
    let file = if writing { std::fs::File::create(path) } else { std::fs::File::open(path) };
    let Ok(file) = file else { return u64::MAX };
    #[allow(deprecated)] // Keep compatibility with Rust versions before try_update.
    let Ok(id) = NEXT.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| n.checked_add(1))
        else { return u64::MAX };
    __H0_FILES.with(|files| files.borrow_mut().insert(id, file));
    id
}"""

BODIES = {
    "get": """let mut byte = [0];
    match __h0_read(std::io::stdin().lock(), &mut byte) {
        0 => 256,
        1 => u64::from(byte[0]),
        _ => u64::MAX,
    }""",
    "put": "__h0_write(std::io::stdout().lock(), &[a as u8])",
    "stdin": "__h0_read(std::io::stdin().lock(), a)",
    "stdout": "__h0_write(std::io::stdout().lock(), a)",
    "stderr": "__h0_write(std::io::stderr().lock(), a)",
    "flush": "std::io::Write::flush(&mut std::io::stdout().lock()).map_or(u64::MAX, |()| 0)",
    "flush_error": "std::io::Write::flush(&mut std::io::stderr().lock()).map_or(u64::MAX, |()| 0)",
    "file_open": "__h0_open(a, b != 0)",
    "file_read_handle": """__H0_FILES.with(|files| files.borrow_mut().get_mut(&a)
        .map_or(u64::MAX, |file| __h0_read(file, b)))""",
    "file_write_handle": """__H0_FILES.with(|files| files.borrow_mut().get_mut(&a)
        .map_or(u64::MAX, |file| __h0_write(file, b)))""",
    "file_close": "__H0_FILES.with(|files| files.borrow_mut().remove(&a).map_or(u64::MAX, |_| 0))",
}

HEX = """\
fn __h0_hex(text: &str) -> Option<Vec<u8>> {
    fn digit(byte: u8) -> Option<u8> {
        match byte {
            b'0'..=b'9' => Some(byte - b'0'),
            b'a'..=b'f' => Some(byte - b'a' + 10),
            b'A'..=b'F' => Some(byte - b'A' + 10),
            _ => None,
        }
    }
    if text.len() % 2 != 0 { return None; }
    text.as_bytes().chunks_exact(2).map(|pair| Some(digit(pair[0])? * 16 + digit(pair[1])?)).collect()
}"""


def foreign_args(params, spans, mutable):
    return ", ".join(piece for i, param in enumerate(params) for piece in
                     ((f"p_{param}: *{'mut' if i in mutable else 'const'} u8", f"n_{param}: u64")
                      if i in spans else (f"{param}: u64",)))


def host_signature(operation):
    arity, spans, mutable = OPERATIONS[operation][0]
    params = "ab"[:arity]
    return f"fn h0__h0_host_{operation}({foreign_args(params, spans, mutable)}) -> u64", params, spans, mutable


def binding(operation):
    signature, params, spans, mutable = host_signature(operation)
    lines = [f"unsafe {signature} {{"]
    for i in spans:
        p = params[i]
        method = "from_raw_parts_mut" if i in mutable else "from_raw_parts"
        lines.append(f"    let {p} = unsafe {{ std::slice::{method}(p_{p}, n_{p} as usize) }};")
    return "\n".join([*lines, f"    {BODIES[operation]}", "}"])


def executable(layout, exit_code):
    result_type = " -> std::process::ExitCode" if exit_code else ""
    lines = [f"fn main(){result_type} {{", "    let mut args = std::env::args_os().skip(1);"]
    values = []
    for i, kind in enumerate(layout):
        array = len(kind) > 1
        parse = ("__h0_hex(text)" if kind != "s" else
                 "if !text.is_empty() && text.bytes().all(|c| c.is_ascii_digit()) "
                 "{ text.parse::<u64>().ok() } else { None }")
        mutable = "mut " if kind.startswith("m") else ""
        lines.extend([
            f"    let Some({'' if array else mutable}arg{i}) = args.next().and_then(|arg| arg.to_str().and_then(|text| {parse}))",
            "        else { std::process::exit(2) };",
        ])
        if array:
            element = kind[1:]
            size = 1 if element == "bool" else int(element[1:]) // 8
            decode = "chunk[0] != 0" if element == "bool" else f"{element}::from_le_bytes(chunk.try_into().unwrap())"
            lines.append(f"    let {mutable}arg{i}: Vec<{element}> = arg{i}.chunks_exact({size}).map(|chunk| {decode}).collect();")
        prefix = {"s": "", "r": "&", "a": "&", "m": "&mut "}[kind[0]]
        values.append(f"{prefix}arg{i}")
    lines += ["    if args.next().is_some() { std::process::exit(2); }",
              f"    let result = h0_main({', '.join(values)});"]
    if exit_code:
        lines.append("    std::process::ExitCode::from(if result <= 255 { result as u8 } else { 1 })")
    else:
        lines.append('    println!("{result}");')
    return "\n".join([*lines, "}"])


def runtime(operations, entry=None, exit_code=False):
    if not operations and entry is None:
        return ""
    ops = set(operations)
    if unsupported := ops - BODIES.keys():
        raise H0Error(f"no Rust translation for H0 host operation {min(unsupported)}")
    declaration = ",".join(sorted(ops)) or "-"
    if entry is None:
        command = "-"
    else:
        layout = ("".join(entry) if all(len(kind) == 1 for kind in entry) else ",".join(entry))
        command = ("x" if exit_code else "p") + layout
    sections = [f"{MARKER}{declaration} {command}"]
    if ops & {"get", "stdin", "file_read_handle"}:
        sections.append(READ)
    if ops & {"put", "stdout", "stderr", "file_write_handle"}:
        sections.append(WRITE)
    if any(op.startswith("file_") for op in ops):
        sections.append(FILES)
    if "file_open" in ops:
        sections.append(OPEN)
    sections.extend(binding(op) for op in sorted(ops))
    if entry is not None:
        if any(kind != "s" for kind in entry):
            sections.append(HEX)
        sections.append(executable(entry, exit_code))
    return "\n\n".join(sections) + "\n"


def recover_bindings(source):
    """Restore compiler-known bindings only when the generated suffix matches exactly."""
    if not source.startswith("// Generated by H0 "):
        return source
    head, marker, suffix = source.rpartition("\n" + MARKER)
    if not marker:
        return source
    match = re.fullmatch(r"([a-z_,]+|-) (-|[xp][a-z0-9,]*)", suffix.partition("\n")[0])
    if match is None:
        return source
    names, command = match.groups()
    ops = [] if names == "-" else names.split(",")
    if any(op not in BODIES for op in ops):
        return source
    entry = None
    if command != "-":
        layout = command[1:]
        entry = tuple(layout) if all(code in "srm" for code in layout) else tuple(layout.split(","))
        if any(not re.fullmatch(r"[srm]|[am](?:[ui](?:8|16|32|64)|bool)", kind) for kind in entry):
            return source
    if (MARKER + suffix).rstrip("\n") != runtime(ops, entry, command.startswith("x")).rstrip("\n"):
        return source
    if entry is not None:
        head = re.sub(r"\bh0_main(?=\()", "main", head)
    imports = [f'unsafe extern "C" {{ {host_signature(op)[0]}; }}' for op in ops]
    return "\n".join([head, *imports, ""])
