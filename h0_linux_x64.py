"""Linux ELF64 images and system calls for the direct x64 backend."""
from struct import pack, pack_into

from h0_host import STANDARD_STREAMS
from h0_pe import align
from h0_syntax import H0Error, MAX
from h0_x64 import (ABOVE, BELOW, BELOW_EQ, EQ, NE, SIGN, ARGUMENTS, RAX, RCX, RDX, RSP,
                    RSI, RDI, R8, R9, R10, R11, decode_hex_argument, tcp_destination)

DEFAULT_INTERPRETER = "/lib64/ld-linux-x86-64.so.2"
RBP = 5  # Reserved by the x64 allocator; Linux exec uses it for the original envp.

FILE_SYSCALLS = {
    "lstat": (6, 2, (0, 1), (1,)),
    "random": (318, 3, (0,), (0,)),
    "open": (2, 3, (0,), ()),
    "chmod": (91, 2, (), ()),
    "sync": (74, 1, (), ()),
    "rename": (82, 2, (0, 1), ()),
    "unlink": (87, 1, (0,), ()),
}

PROCESS_SYSCALLS = {
    "linux_process__fork": (57, 0, (), ()),
    "linux_process__close": (3, 1, (), ()),
    "linux_process__dup2": (33, 2, (), ()),
    "linux_process__pipe": (293, 2, (0,), (0,)),
    "linux_process__wait": (61, 3, (2,), (2,)),
    "linux_process__exec": (59, 1, (0,), ()),
    "linux_process__read": (0, 2, (1,), (1,)),
    "linux_process__write": (1, 2, (1,), ()),
    "linux_process__poll": (7, 2, (0,), (0,)),
    "linux_process__clock": (228, 1, (0,), (0,)),
    "linux_process__kill": (62, 1, (), ()),
    "linux_process__pidfd": (434, 1, (), ()),
    "linux_process__nonblock": (72, 1, (), ()),
    "linux_process__ignore_sigpipe": (13, 0, (), ()),
}


def emit_file_syscall(c, label, fn):
    operation = fn.args[0].removeprefix("linux_fs__")
    number, arity, views, mutable = FILE_SYSCALLS[operation]
    if (len(fn.args[1]), fn.byte_params, fn.mut_params) != (arity, views, mutable):
        raise H0Error(f"invalid signature for Linux file operation {operation}")
    saved = c.function(label, 0, (RSI, RDI))
    source = 0
    for index, register in enumerate((RDI, RSI, RDX)[:arity]):
        c.mov(register, ARGUMENTS[source])
        source += 1 + (index in views)
    syscall(c, number, retry=True)
    c.epilogue(0, saved)


def emit_process_syscall(c, label, fn):
    name, params, _ = fn.args
    number, arity, views, mutable = PROCESS_SYSCALLS[name]
    if (len(params), fn.byte_params, fn.mut_params) != (arity, views, mutable):
        raise H0Error(f"invalid signature for {name}")
    if fn.owns_signature or fn.tagged_signature:
        raise H0Error(f"{name} requires an untagged scalar result")

    frame = {59: 16, 13: 32}.get(number, 0)
    saved = c.function(label, frame, (RSI, RDI))
    invalid = object()
    if number == 293:  # pipe2(int descriptors[2], int flags)
        c.compare_immediate(RDX, 8)
        c.jump(invalid, BELOW)
        c.mov(RDI, RCX)
        c.mov(RSI, R8)
    elif number == 61:  # wait4(pid, status, options, NULL)
        c.compare_immediate(R9, 4)
        c.jump(invalid, BELOW)
        c.mov(RDI, RCX)
        c.mov(RSI, R8)
        c.immediate(R10, 0)
    elif number == 59:  # execve(path, {path, NULL}, envp)
        c.test(RDX)
        c.jump(invalid, EQ)
        c.mov(RAX, RCX)
        c.regs(b"\x01", RAX, RDX)
        c.mem(b"\x0f\xb6", R10, RAX, -1, wide=False)
        c.test(R10)
        c.jump(invalid, NE)
        c.mov(RDI, RCX)
        c.save(0, RCX)
        c.immediate(RAX, 0)
        c.save(8)
        c.mov(RSI, RSP)
        c.mov(RDX, RBP)
    elif number in (0, 1):  # read/write
        c.mov(RDI, RCX)
        c.mov(RSI, RDX)
        c.mov(RDX, R8)
    elif number == 7:  # poll; struct pollfd is eight bytes
        c.mov(RSI, RDX)
        c.imm8(RDX, 4, 7)  # and
        c.jump(invalid, NE)
        c.regs(b"\xc1", RSI, 5)  # shr
        c.emit(b"\x03")
        c.mov(RDI, RCX)
        c.mov(RDX, R8)
    elif number == 228:  # clock_gettime(CLOCK_MONOTONIC, timespec)
        c.compare_immediate(RDX, 16)
        c.jump(invalid, BELOW)
        c.immediate(RDI, 1)
        c.mov(RSI, RCX)
    elif number == 62:  # kill one PID with SIGKILL; never a process group
        c.test(RCX)
        c.jump(invalid, EQ)
        c.compare_immediate(RCX, 0x7fffffff)
        c.jump(invalid, ABOVE)
        c.mov(RDI, RCX)
        c.immediate(RSI, 9)
    elif number == 434:  # pidfd_open(pid, 0)
        c.mov(RDI, RCX)
        c.immediate(RSI, 0)
    elif number == 72:  # fcntl(F_SETFL, O_NONBLOCK) for supervisor pipe descriptors
        c.mov(RDI, RCX)
        c.immediate(RSI, 4)
        c.immediate(RDX, 2048)
    elif number == 13:  # rt_sigaction(SIGPIPE, &ignore, NULL, 8)
        c.immediate(RAX, 1)
        c.save(0)
        c.immediate(RAX, 0)
        for offset in (8, 16, 24):
            c.save(offset)
        c.immediate(RDI, 13)
        c.mov(RSI, RSP)
        c.immediate(RDX, 0)
        c.immediate(R10, 8)
    else:
        for register, source in zip((RDI, RSI)[:arity], ARGUMENTS):
            c.mov(register, source)

    # Close must not be retried. Poll returns EINTR so the caller can recheck its deadline.
    syscall(c, number, retry=number in (0, 1, 61))
    c.epilogue(frame, saved)
    if number in (293, 61, 59, 7, 228, 62):
        c.mark(invalid)
        c.immediate(RAX, MAX - 21)  # -EINVAL
        c.epilogue(frame, saved)


def elf_image(code, entry):
    base, offset = 0x400000, 64 + 2 * 56
    size = offset + len(code)
    ident = b"\x7fELF\x02\x01\x01" + bytes(9)
    header = pack("<16sHHIQQQIHHHHHH", ident, 2, 62, 1, base + offset + entry,
                  64, 0, 0, 64, 56, 2, 0, 0, 0)
    load = pack("<IIQQQQQQ", 1, 5, 0, base, base, size, size, 4096)
    stack = pack("<IIQQQQQQ", 0x6474e551, 6, 0, 0, 0, 0, 0, 16)
    return header + load + stack + code


def elf_export_hash(names):
    buckets = [0] * max(1, len(names))
    chains = [0] * (len(names) + 1)
    for index, name in enumerate(names, 1):
        value = 0
        for byte in name:
            value = (value << 4) + byte
            upper = value & 0xf0000000
            value = (value ^ (upper >> 24)) & ~upper
        bucket = value % len(buckets)
        chains[index] = buckets[bucket]
        buckets[bucket] = index
    return pack(f"<{2 + len(buckets) + len(chains)}I", len(buckets), len(chains), *buckets, *chains)


def elf_library(code, exports):
    """Emit a position-independent library with a standard ELF symbol table."""
    page, segment_count = 4096, 5
    text_at = align(64 + segment_count * 56, 16)
    data_at = align(text_at + len(code), page)
    data = bytearray()

    def append(block, alignment=1):
        data.extend(bytes(align(len(data), alignment) - len(data)))
        offset = data_at + len(data)
        data.extend(block)
        return offset

    strings, symbols = bytearray(b"\0"), bytearray(24)
    names = []
    for label, offset in exports.items():
        name = label.encode("ascii")
        names.append(name)
        symbols.extend(pack("<IBBHQQ", len(strings), 0x12, 0, 1, text_at + offset, 0))
        strings.extend(name + b"\0")
    strtab = append(strings)
    symtab = append(symbols, 8)
    hashes = elf_export_hash(names)
    hash_at = append(hashes, 4)
    dynamic = b"".join(pack("<QQ", tag, value) for tag, value in
                       ((4, hash_at), (5, strtab), (6, symtab), (10, len(strings)), (11, 24), (0, 0)))
    dynamic_at = append(dynamic, 8)
    data_size = len(data)

    section_names = b"\0.text\0.dynstr\0.dynsym\0.hash\0.dynamic\0.shstrtab\0"
    names_at = append(section_names)
    sections_at = align(data_at + len(data), 8)

    def section(name, type_, flags, address, size, alignment, *, link=0, info=0, entsize=0):
        offset = names_at if name == b".shstrtab" else address
        return pack("<IIQQQQIIQQ", section_names.index(name + b"\0"), type_, flags, address, offset,
                    size, link, info, alignment, entsize)

    sections = b"".join((
        bytes(64),
        section(b".text", 1, 6, text_at, len(code), 16),
        section(b".dynstr", 3, 2, strtab, len(strings), 1),
        section(b".dynsym", 11, 2, symtab, len(symbols), 8, link=2, info=1, entsize=24),
        section(b".hash", 5, 2, hash_at, len(hashes), 4, link=3, entsize=4),
        section(b".dynamic", 6, 3, dynamic_at, len(dynamic), 8, link=2, entsize=16),
        section(b".shstrtab", 3, 0, 0, len(section_names), 1),
    ))
    ident = b"\x7fELF\x02\x01\x01" + bytes(9)
    header = pack("<16sHHIQQQIHHHHHH", ident, 3, 62, 1, 0, 64, sections_at, 0,
                  64, 56, segment_count, 64, len(sections) // 64, 6)
    data_pages = align(data_size, page)
    segments = b"".join(pack("<IIQQQQQQ", type_, flags, offset, offset, offset, length, memory, alignment)
                        for type_, flags, offset, length, memory, alignment in (
                            (1, 5, 0, text_at + len(code), text_at + len(code), page),
                            (1, 6, data_at, data_size, data_pages, page),
                            (2, 6, dynamic_at, len(dynamic), len(dynamic), 8),
                            (0x6474e551, 6, 0, 0, 0, 16),
                            (0x6474e552, 4, data_at, data_size, data_pages, page),
                        ))
    prefix = (header + segments).ljust(text_at, b"\0") + code
    return ((prefix.ljust(data_at, b"\0") + data).ljust(sections_at, b"\0") + sections)


def dynamic_elf_image(code, entry, imports, interpreter):
    """Emit a PIE with eager function relocations and separate RX/RW segments."""
    ident = b"\x7fELF\x02\x01\x01" + bytes(9)
    interpreter = interpreter.encode("utf-8") + b"\0"
    count, page = 7, 4096
    interp_at = 64 + count * 56
    code_at = align(interp_at + len(interpreter), 16)
    data_at = align(code_at + len(code), page)
    text = bytearray(code)
    data = bytearray()

    def append(block, alignment=1):
        data.extend(bytes(align(len(data), alignment) - len(data)))
        address = data_at + len(data)
        data.extend(block)
        return address

    strings = bytearray(b"\0")

    def string(value):
        offset = len(strings)
        strings.extend(value.encode("ascii") + b"\0")
        return offset

    needed = {module: string(module) for module in dict.fromkeys(module for module, _ in imports)}
    got = append(bytes(8 * len(imports)), 8)
    symbols, relocations = bytearray(24), bytearray()
    imported = set()
    for index, ((_, name), sites) in enumerate(imports.items(), 1):
        if name in imported:
            raise H0Error(f"ELF symbol {name!r} is requested from multiple libraries")
        imported.add(name)
        symbols.extend(pack("<IBBHQQ", string(name), 0x12, 0, 0, 0, 0))  # Global, undefined function.
        slot = got + (index - 1) * 8
        relocations.extend(pack("<QQq", slot, (index << 32) | 6, 0))  # R_X86_64_GLOB_DAT
        for site in sites:
            pack_into("<i", text, site, slot - (code_at + site + 4))

    strtab = append(strings)
    symtab = append(symbols, 8)
    # The executable exports no symbols. One empty bucket suffices.
    hash_at = append(pack("<III", 1, len(imports) + 1, 0) + bytes(4 * (len(imports) + 1)), 4)
    rela = append(relocations, 8)
    entries = [(1, offset) for offset in needed.values()]  # DT_NEEDED
    entries.extend(((4, hash_at), (5, strtab), (6, symtab), (7, rela), (8, len(relocations)), (9, 24),
                    (10, len(strings)), (11, 24), (0x6ffffffb, 0x08000000), (0, 0)))  # DF_1_PIE, DT_NULL
    dynamic = b"".join(pack("<QQ", tag, value) for tag, value in entries)
    dynamic_at = append(dynamic, 8)

    def segment(ty, flags, address, size, alignment, *, memsize=None):
        return pack("<IIQQQQQQ", ty, flags, address, address, address, size,
                    size if memsize is None else memsize, alignment)

    data_memsize = align(len(data), page)
    header = pack("<16sHHIQQQIHHHHHH", ident, 3, 62, 1, code_at + entry,
                  64, 0, 0, 64, 56, count, 0, 0, 0)
    headers = b"".join((
        segment(6, 4, 64, count * 56, 8),                           # PT_PHDR
        segment(3, 4, interp_at, len(interpreter), 1),              # PT_INTERP
        segment(1, 5, 0, code_at + len(text), page),                # PT_LOAD RX
        segment(1, 6, data_at, len(data), page, memsize=data_memsize),  # PT_LOAD RW
        segment(2, 6, dynamic_at, len(dynamic), 8),                 # PT_DYNAMIC
        segment(0x6474e551, 6, 0, 0, 16),                           # PT_GNU_STACK
        segment(0x6474e552, 4, data_at, len(data), page, memsize=data_memsize),  # PT_GNU_RELRO
    ))
    return ((header + headers + interpreter).ljust(code_at, b"\0") + text).ljust(data_at, b"\0") + data


def emit_linux_import(c, label, function, library, symbol):
    """Adapt H0's register/stack layout to integer arguments in the System V ABI."""
    outgoing = (RDI, RSI, RDX, RCX, R8, R9)
    argc = len(function.args[1])
    frame = align(max(0, argc - len(outgoing)) * 8 + 8, 16) - 8
    saved = c.function(label, frame, (RSI, RDI))
    views = frozenset(function.byte_params)
    source = 0
    for target in range(argc):
        if source < len(ARGUMENTS):
            register = ARGUMENTS[source]
        else:
            register = RAX
            c.load(RAX, frame + 8 * (len(saved) + source + 1))
        if target < len(outgoing):
            c.mov(outgoing[target], register)
        else:
            c.save(8 * (target - len(outgoing)), register)
        source += 1 + (target in views)
    c.regs(b"\x31", RAX, RAX, wide=False)  # SysV variadic calls receive zero vector arguments.
    c.call_import(library, symbol)
    c.epilogue(frame, saved)


def emit_linux_export(c, label, target, argc):
    """Enter the H0 register ABI from a System V integer or byte-view call."""
    incoming = (RDI, RSI, RDX, RCX, R8, R9)
    frame = align(max(4, argc) * 8 + 8, 16) - 8
    c.function(label, frame)
    for index in range(len(ARGUMENTS), argc):
        if index < len(incoming):
            register = incoming[index]
        else:
            register = RAX
            c.load(RAX, frame + 8 * (index - len(incoming) + 1))
        c.save(index * 8, register)
    for index in reversed(range(min(argc, len(ARGUMENTS)))):
        c.mov(ARGUMENTS[index], incoming[index])
    c.rel(b"\xe8", target)
    c.epilogue(frame)


def syscall(c, number, *, retry=False):
    again = object()
    if retry:
        c.mark(again)
    c.immediate(RAX, number)
    c.emit(b"\x0f\x05")
    if retry:
        c.imm8(RAX, 7, -4)  # EINTR
        c.jump(again, EQ)


def finish_host(c, frame, saved, failed, done):
    c.mark(failed)
    c.immediate(RAX, MAX)
    c.mark(done)
    c.epilogue(frame, saved)


def transfer_loop(c, reading, done, failed):
    """Complete a read or write from Linux ABI registers, returning bytes transferred."""
    loop, complete = object(), object()
    c.immediate(R9, 0)
    c.mark(loop)
    c.test(RDX)
    c.jump(complete, EQ)
    syscall(c, 0 if reading else 1, retry=True)
    c.test()
    c.jump(failed, SIGN)
    c.jump(complete if reading else failed, EQ)
    c.regs(b"\x01", RSI, RAX)
    c.regs(b"\x01", R9, RAX)
    c.regs(b"\x29", RDX, RAX)
    c.jump(loop)
    c.mark(complete)
    c.mov(RAX, R9)
    c.jump(done)


def linux_transfer(c, label, reading):
    failed, done = object(), object()
    saved = c.function(label, 0, (RSI, RDI))
    c.compare_immediate(RCX, 0x7fffffff)
    c.jump(failed, ABOVE)
    c.mov(RDI, RCX)
    c.mov(RSI, RDX)
    c.mov(RDX, R8)
    transfer_loop(c, reading, done, failed)
    finish_host(c, 0, saved, failed, done)


def linux_stack_handler(c):
    """Give the entry thread a stack-overflow diagnostic on an alternate signal stack."""
    setup, done, handler, restore, message = (object() for _ in range(5))
    stack_size = 65536
    c.function(setup, 56)
    for reg, value in ((RDI, 0), (RSI, stack_size), (RDX, 3), (R10, 0x22), (R8, MAX), (R9, 0)):
        c.immediate(reg, value)
    syscall(c, 9)  # mmap
    c.test()
    c.jump(done, SIGN)
    c.save(0)
    c.immediate(RAX, 0)
    c.save(8)
    c.immediate(RAX, stack_size)
    c.save(16)
    c.mov(RDI, RSP)
    c.immediate(RSI, 0)
    syscall(c, 131)  # sigaltstack
    c.test()
    c.jump(done, SIGN)
    c.rel(b"\x48\x8d\x05", handler)
    c.save(24)
    c.immediate(RAX, 0x8C000004)  # SA_RESETHAND | SA_ONSTACK | SA_RESTORER | SA_SIGINFO
    c.save(32)
    c.rel(b"\x48\x8d\x05", restore)
    c.save(40)
    c.immediate(RAX, 0)
    c.save(48)
    c.immediate(RDI, 11)  # SIGSEGV
    c.mem(b"\x8d", RSI, RSP, 24)
    c.immediate(RDX, 0)
    c.immediate(R10, 8)
    syscall(c, 13)  # rt_sigaction
    c.mark(done)
    c.epilogue(56)

    c.mark(handler)
    # Only classify a page fault on a write immediately around the saved RSP.
    # Other faults are delivered again with the default signal action restored.
    resume = object()
    c.mem(b"\x8b", RAX, RSI, 8, wide=False)  # si_code
    c.imm8(RAX, 5, 1)
    c.imm8(RAX, 7, 1)  # SEGV_MAPERR or SEGV_ACCERR
    c.jump(resume, ABOVE)
    c.mem(b"\x8b", RAX, RDX, 200)  # ucontext.uc_mcontext.trapno
    c.compare_immediate(RAX, 14)
    c.jump(resume, NE)
    c.mem(b"\x8b", RAX, RDX, 192)  # ucontext.uc_mcontext.err
    c.imm8(RAX, 4, 2)  # Write access
    c.jump(resume, EQ)
    c.mem(b"\x8b", RAX, RSI, 16)  # si_addr
    c.mem(b"\x8b", RCX, RDX, 160)  # ucontext.uc_mcontext.rsp
    c.imm8(RAX, 0, 8)  # A faulting call or push writes below the saved RSP.
    c.regs(b"\x29", RAX, RCX)
    c.compare_immediate(RAX, 4096 + 8)
    c.jump(resume, ABOVE)
    diagnostic = b"h0: stack overflow\n"
    c.immediate(RDI, 2)
    c.rel(b"\x48\x8d\x35", message)
    c.immediate(RDX, len(diagnostic))
    syscall(c, 1)  # write
    c.immediate(RDI, 125)
    syscall(c, 60)  # exit
    c.mark(resume)
    syscall(c, 39)  # getpid
    c.mov(RDI, RAX)
    syscall(c, 186)  # gettid
    c.mov(RSI, RAX)
    c.immediate(RDX, 11)
    syscall(c, 234)  # tgkill, delivered when rt_sigreturn unblocks SIGSEGV
    c.emit(b"\xc3")
    c.mark(restore)
    syscall(c, 15)  # rt_sigreturn
    c.emit(b"\x0f\x0b")
    c.mark(message)
    c.emit(diagnostic)
    return setup


def linux_entry(c, arity, byte_params, main, exit_code, *, dynamic=False, stack_errors=False,
                preserve_env=False):
    label, invalid, exit_process = object(), object(), object()
    decode_hex = object() if byte_params else None
    words = arity + len(byte_params)
    outgoing = max(4, words) * 8
    values = outgoing + (0 if exit_code else 24)
    frame = (values + words * 8 + 15) & -16
    if frame >= 4096:
        raise H0Error("x64 entry point has too many command-line parameters")
    stack_setup = linux_stack_handler(c) if stack_errors else None
    c.mark(label)
    c.mem(b"\x8b", RAX, RSP, 0)
    c.compare_immediate(RAX, arity + 1)
    c.jump(invalid, NE)
    if preserve_env:
        c.mem(b"\x8d", RBP, RSP, (arity + 3) * 8)
    c.emit(c.stack_adjustment(frame, True))
    if stack_setup is not None:
        c.rel(b"\xe8", stack_setup)
    offset = values
    for i in range(arity):
        c.load(R10, frame + 16 + i * 8)
        if i in byte_params:
            c.mov(RCX, R10)
            c.save(offset, R10)
            c.rel(b"\xe8", decode_hex)
            c.imm8(RAX, 7, -1)
            c.jump(invalid, EQ)
            c.save(offset + 8)
            offset += 16
            continue
        c.immediate(R11, 1844674407370955161)
        c.immediate(RAX, 0)
        c.mem(b"\x0f\xb6", RCX, R10, 0, wide=False)
        c.test(RCX)
        c.jump(invalid, EQ)
        digit, multiply = object(), object()
        c.mark(digit)
        c.imm8(RCX, 5, 48)
        c.imm8(RCX, 7, 9)
        c.jump(invalid, ABOVE)
        c.compare(RAX, R11)
        c.jump(invalid, ABOVE)
        c.jump(multiply, BELOW)
        c.imm8(RCX, 7, 5)
        c.jump(invalid, ABOVE)
        c.mark(multiply)
        c.regs(b"\x6b", RAX, RAX)
        c.emit(b"\x0a")
        c.regs(b"\x01", RAX, RCX)
        c.imm8(R10, 0, 1)
        c.mem(b"\x0f\xb6", RCX, R10, 0, wide=False)
        c.test(RCX)
        c.jump(digit, NE)
        c.save(offset)
        offset += 8
    for i in range(words):
        c.load(ARGUMENTS[i] if i < 4 else RAX, values + i * 8)
        if i >= 4:
            c.save(i * 8)
    c.rel(b"\xe8", main)
    if exit_code:
        c.immediate(RDI, 1)
        c.compare_immediate(RAX, 255)
        c.regs(b"\x0f\x46", RAX, RDI)  # cmovbe rdi, rax
        c.jump(exit_process)
    else:
        c.mem(b"\x8d", RSI, RSP, outgoing + 20)
        c.mem(b"\xc6", 0, RSI, 0, wide=False)
        c.emit(b"\n")
        c.immediate(RCX, 10)
        c.immediate(R8, 1)
        digit = object()
        c.mark(digit)
        c.regs(b"\x31", RDX, RDX, wide=False)
        c.regs(b"\xf7", RCX, 6)
        c.imm8(RDX, 0, 48)
        c.imm8(RSI, 0, -1)
        c.mem(b"\x88", RDX, RSI, 0, wide=False)
        c.imm8(R8, 0, 1)
        c.test()
        c.jump(digit, NE)
        c.immediate(RDI, 1)
        c.mov(RDX, R8)
        written, failed = object(), object()
        transfer_loop(c, False, written, failed)
        c.mark(written)
        c.immediate(RDI, 0)
        c.jump(exit_process)
        c.mark(failed)
        c.immediate(RDI, 1)
        c.jump(exit_process)
    c.mark(invalid)
    c.immediate(RDI, 2)
    c.mark(exit_process)
    syscall(c, 231 if dynamic else 60)  # A shared library may have started other threads.
    c.emit(b"\x0f\x0b")
    if decode_hex is not None:
        decode_hex_argument(c, decode_hex, utf16=False)
    return label


def linux_heap(c, allocate, dispose):
    failed, done = object(), object()
    saved = c.function(allocate, 0, (RSI, RDI))
    c.imm8(RCX, 0, 16)  # Store the mapping length before the aligned payload.
    c.jump(failed, BELOW)
    c.immediate(RDI, 0)
    c.mov(RSI, RCX)
    c.immediate(RDX, 3)  # PROT_READ | PROT_WRITE
    c.immediate(R10, 0x22)  # MAP_PRIVATE | MAP_ANONYMOUS
    c.immediate(R8, MAX)
    c.immediate(R9, 0)
    syscall(c, 9)
    c.test()
    c.jump(failed, SIGN)
    c.mem(b"\x89", RSI, RAX, 0)
    c.imm8(RAX, 0, 16)
    c.jump(done)
    c.mark(failed)
    c.immediate(RAX, 0)
    c.mark(done)
    c.epilogue(0, saved)

    done = object()
    saved = c.function(dispose, 0, (RSI, RDI))
    c.test(RCX)
    c.jump(done, EQ)
    c.mem(b"\x8d", RDI, RCX, -16)
    c.mem(b"\x8b", RSI, RDI, 0)
    syscall(c, 11)
    c.mark(done)
    c.epilogue(0, saved)


def linux_stream(c, label, operation, transfers):
    reading = operation in {"get", "stdin"}
    fd = 0 if reading else 2 if operation == "stderr" else 1
    c.mark(label)
    if operation.startswith("flush"):
        c.emit(b"\x31\xc0\xc3")  # Transfers are unbuffered.
        return
    transfer = transfers.setdefault(reading, object())
    if operation in {"get", "put"}:
        frame = 40
        c.emit(c.stack_adjustment(frame, True))
        if not reading:
            c.save(32, RCX)
        c.mem(b"\x8d", RDX, RSP, 32)
        c.immediate(R8, 1)
        c.immediate(RCX, fd)
        c.rel(b"\xe8", transfer)
        if reading:
            eof, done = object(), object()
            c.compare_immediate(RAX, 1)
            c.jump(eof, BELOW)
            c.jump(done, ABOVE)
            c.mem(b"\x0f\xb6", RAX, RSP, 32, wide=False)
            c.jump(done)
            c.mark(eof)
            c.immediate(RAX, 256)
            c.mark(done)
        c.epilogue(frame)
        return
    c.mov(R8, RDX)
    c.mov(RDX, RCX)
    c.immediate(RCX, fd)
    c.jump(transfer)


def linux_file_open(c, label, allocate, dispose, operation):
    path, length, flags, scratch, result, frame = 32, 40, 48, 56, 64, 72
    failed, done, ready = object(), object(), object()
    saved = c.function(label, frame, (RSI, RDI))
    c.test(RDX)
    c.jump(failed, EQ)
    c.save(path, RCX)
    c.save(length, RDX)
    if operation == "file_append":
        c.immediate(RAX, 0x80441)  # O_CLOEXEC | O_WRONLY | O_CREAT | O_APPEND
    elif operation == "file_update":
        c.compare_immediate(R8, 1)
        c.jump(failed, ABOVE)
        c.immediate(RAX, 0x80002)  # O_CLOEXEC | O_RDWR
        c.test(R8)
        c.jump(ready, EQ)
        c.immediate(RAX, 0x80042)  # O_CLOEXEC | O_RDWR | O_CREAT
    else:
        c.immediate(RAX, 0)
        c.test(R8)
        c.jump(ready, EQ)
        c.immediate(RAX, 0x241)  # O_WRONLY | O_CREAT | O_TRUNC
    c.mark(ready)
    c.save(flags)
    c.mov(RDI, RCX)
    c.mov(RCX, RDX)
    c.immediate(RAX, 0)
    c.emit(b"\xf2\xae")  # repne scasb: a NUL inside the path is invalid.
    c.jump(failed, EQ)
    c.mem(b"\x8d", RCX, RDX, 1)
    c.rel(b"\xe8", allocate)
    c.test()
    c.jump(failed, EQ)
    c.save(scratch)
    c.mov(RDI, RAX)
    c.load(RSI, path)
    c.load(RCX, length)
    c.emit(b"\xf3\xa4")  # rep movsb; the mapping already contains the terminator.
    c.immediate(RDI, MAX - 99)  # AT_FDCWD
    c.load(RSI, scratch)
    c.load(RDX, flags)
    c.immediate(R10, 0o666)
    syscall(c, 257, retry=True)
    c.save(result)
    c.load(RCX, scratch)
    c.rel(b"\xe8", dispose)
    c.load(RAX, result)
    c.test()
    c.jump(failed, SIGN)
    c.jump(done)
    finish_host(c, frame, saved, failed, done)


def linux_close(c, label):
    failed, done = object(), object()
    saved = c.function(label, 0, (RDI,))
    c.compare_immediate(RCX, 0x7fffffff)
    c.jump(failed, ABOVE)
    c.mov(RDI, RCX)
    syscall(c, 3)
    c.test()
    c.jump(failed, SIGN)
    c.jump(done)
    finish_host(c, 0, saved, failed, done)


def linux_file_seek(c, label):
    failed, done = object(), object()
    saved = c.function(label, 0, (RSI, RDI))
    c.compare_immediate(RCX, 0x7fffffff)
    c.jump(failed, ABOVE)
    c.compare_immediate(R8, 2)
    c.jump(failed, ABOVE)
    c.mov(RDI, RCX)
    c.mov(RSI, RDX)
    c.mov(RDX, R8)
    syscall(c, 8, retry=True)
    c.test()
    c.jump(failed, SIGN)
    c.jump(done)
    finish_host(c, 0, saved, failed, done)


def linux_tcp_open(c, label, *, connecting):
    address, reuse, socket, frame = 0, 16, 24, 32
    local, close, failed, done = (object() for _ in range(4))
    saved = c.function(label, frame, (RSI, RDI))
    if connecting:
        tcp_destination(c, failed)
    else:
        c.compare_immediate(RCX, 65535)
        c.jump(failed, ABOVE)
        c.compare_immediate(RDX, 1)
        c.jump(failed, ABOVE)
        c.emit(b"\x66\xc1\xc1\x08")  # Port in network byte order.
        c.regs(b"\xc1", RCX, 4)
        c.emit(b"\x10")
        c.imm8(RCX, 1, 2)
        c.test(RDX)
        c.jump(local, NE)
        c.immediate(RAX, 0x0100007f00000000)
        c.regs(b"\x09", RCX, RAX)
        c.mark(local)
    c.save(address, RCX)
    c.immediate(RAX, 0)
    c.save(address + 8)
    if not connecting:
        c.immediate(RAX, 1)
        c.save(reuse)
    c.immediate(RDI, 2)
    c.immediate(RSI, 0x80001 if connecting else 1)  # SOCK_CLOEXEC | SOCK_STREAM for the client.
    c.immediate(RDX, 6)
    syscall(c, 41)
    c.test()
    c.jump(failed, SIGN)
    c.save(socket)
    if not connecting:
        c.mov(RDI, RAX)
        c.immediate(RSI, 1)  # SOL_SOCKET
        c.immediate(RDX, 2)  # SO_REUSEADDR
        c.mem(b"\x8d", R10, RSP, reuse)
        c.immediate(R8, 4)
        syscall(c, 54)
    c.load(RDI, socket)
    c.mem(b"\x8d", RSI, RSP, address)
    c.immediate(RDX, 16)
    syscall(c, 42 if connecting else 49)
    if not connecting:
        c.test()
        c.jump(close, SIGN)
        c.load(RDI, socket)
        c.immediate(RSI, 4096)  # The kernel caps this at somaxconn.
        syscall(c, 50)
    c.test()
    c.jump(close, SIGN)
    c.load(RAX, socket)
    c.jump(done)
    c.mark(close)
    c.load(RDI, socket)
    syscall(c, 3)
    finish_host(c, frame, saved, failed, done)


def linux_tcp_io(c, label, operation):
    port = operation == "tcp_port"
    frame = 24 if port else 0
    failed, done, empty = object(), object(), object()
    saved = c.function(label, frame, (RSI, RDI))
    c.compare_immediate(RCX, 0x7fffffff)
    c.jump(failed, ABOVE)
    c.mov(RDI, RCX)
    if port:
        c.immediate(RAX, 0)
        c.save(0)
        c.save(8)
        c.immediate(RAX, 16)
        c.save(16)
        c.mov(RSI, RSP)
        c.mem(b"\x8d", RDX, RSP, 16)
        syscall(c, 51)
        c.test()
        c.jump(failed, SIGN)
        c.emit(b"\x66")
        c.mem(b"\x83", 7, RSP, 0, wide=False)
        c.emit(b"\x02")
        c.jump(failed, NE)
        c.mem(b"\x0f\xb7", RAX, RSP, 2, wide=False)
        c.emit(b"\x66\xc1\xc0\x08")
        c.jump(done)
    elif operation == "tcp_accept":
        c.immediate(RSI, 0)
        c.immediate(RDX, 0)
        syscall(c, 43, retry=True)
    else:
        reading = operation == "tcp_read"
        c.test(R8)
        c.jump(empty, EQ)
        c.mov(RSI, RDX)
        c.immediate(RDX, 0x7fffffff)
        c.compare(R8, RDX)
        c.regs(b"\x0f\x46", R8, RDX)
        c.immediate(R10, 0 if reading else 0x4000)  # MSG_NOSIGNAL
        c.immediate(R8, 0)
        c.immediate(R9, 0)
        syscall(c, 45 if reading else 44, retry=True)
    if not port:
        c.test()
        c.jump(failed, SIGN)
        c.jump(done)
        if operation != "tcp_accept":
            c.mark(empty)
            c.immediate(RAX, 0)
            c.jump(done)
    finish_host(c, frame, saved, failed, done)


def linux_tcp_pair(c, label):
    vectors, frame = 56, 88
    first, one, empty, failed, done = (object() for _ in range(5))
    saved = c.function(label, frame, (RSI, RDI))
    c.compare_immediate(RCX, 0x7fffffff)
    c.jump(failed, ABOVE)
    c.mov(RDI, RCX)
    c.load(R10, frame + 16 + 40)
    c.test(R8)
    c.jump(first, NE)
    c.test(R10)
    c.jump(empty, EQ)
    c.mov(RDX, R9)
    c.mov(R8, R10)
    c.immediate(R10, 0)
    c.mark(first)
    c.immediate(RAX, 0x7fffffff)
    c.compare(R8, RAX)
    c.regs(b"\x0f\x47", RAX, R8)
    c.regs(b"\x29", RAX, R8)
    c.compare(R10, RAX)
    c.regs(b"\x0f\x47", RAX, R10)
    c.save(vectors, RDX)
    c.save(vectors + 8, R8)
    c.save(vectors + 16, R9)
    c.save(vectors + 24, R10)
    c.immediate(RAX, 0)
    for slot in (0, 8, 32, 40, 48):
        c.save(slot)
    c.mem(b"\x8d", RAX, RSP, vectors)
    c.save(16)
    c.immediate(RAX, 1)
    c.test(R10)
    c.jump(one, EQ)
    c.imm8(RAX, 0, 1)
    c.mark(one)
    c.save(24)
    c.mov(RSI, RSP)
    c.immediate(RDX, 0x4000)  # MSG_NOSIGNAL
    syscall(c, 46, retry=True)
    c.test()
    c.jump(failed, SIGN)
    c.jump(done)
    c.mark(empty)
    c.immediate(RAX, 0)
    c.jump(done)
    finish_host(c, frame, saved, failed, done)


def linux_host(c, label, operation, transfers, heap):
    if operation in {"file_open", "file_append", "file_update"}:
        linux_file_open(c, label, *heap, operation)
    elif operation in {"file_read_handle", "file_write_handle"}:
        c.mark(label)
        c.jump(transfers.setdefault(operation == "file_read_handle", object()))
    elif operation in {"file_close", "tcp_close"}:
        linux_close(c, label)
    elif operation == "file_seek":
        linux_file_seek(c, label)
    elif operation in {"tcp_listen", "tcp_connect"}:
        linux_tcp_open(c, label, connecting=operation == "tcp_connect")
    elif operation in {"tcp_port", "tcp_accept", "tcp_read", "tcp_write"}:
        linux_tcp_io(c, label, operation)
    elif operation == "tcp_write_pair":
        linux_tcp_pair(c, label)
    elif operation in STANDARD_STREAMS:
        linux_stream(c, label, operation, transfers)
    else:
        raise H0Error(f"Linux x64 does not implement host operation {operation!r}")
