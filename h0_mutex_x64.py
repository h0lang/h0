"""Platform thread creation for checked, scoped mutex callbacks."""

from h0_x64 import ABOVE, BELOW, EQ, NE, MODULE, RAX, RCX, RDX, RSP, RSI, RDI, R8, R9, R10, R11


MAX_WORKERS = 8
CONTEXT_SIZE = 48
THREAD_HANDLE = 40


def emit_parallel_mutex(c, label, callback, thread_library):
    worker = object()
    spawn, spawn_failed, join, done, invalid, wait_failed = (object() for _ in range(6))
    buffer, length, workers, iterations, scalar, result, contexts = range(48, 104, 8)
    frame = contexts + CONTEXT_SIZE * MAX_WORKERS + 8
    count, context = 12, 13
    saved = c.function(label, frame, (RSI, RDI, count, context))
    c.compare_immediate(RDX, 8)
    c.jump(invalid, BELOW)
    c.compare_immediate(R8, MAX_WORKERS)
    c.jump(invalid, ABOVE)
    c.test(R8)
    c.jump(invalid, EQ)
    c.save(buffer, RCX)
    c.save(length, RDX)
    c.save(workers, R8)
    c.save(iterations, R9)
    c.load(RAX, frame + 4 * 8 + 5 * 8)
    c.save(scalar)
    c.immediate(RAX, 0)
    c.save(result)
    c.mov(count, RAX)
    c.mem(b"\x8d", context, RSP, contexts)

    c.mark(spawn)
    for field, source in ((0, buffer), (8, length), (24, iterations), (32, scalar)):
        c.load(RAX, source)
        c.mem(b"\x89", RAX, context, field)
    c.mem(b"\x89", count, context, 16)
    if thread_library:
        c.mem(b"\x8d", RDI, context, THREAD_HANDLE)
        c.immediate(RSI, 0)
        c.rel(b"\x48\x8d\x15", worker)
        c.mov(RCX, context)
        c.call_import(thread_library, "pthread_create")
        c.regs(b"\x85", RAX, RAX, wide=False)
        c.jump(spawn_failed, NE)
    else:
        c.immediate(RCX, 0)
        c.immediate(RDX, 0)
        c.rel(b"\x4c\x8d\x05", worker)
        c.mov(R9, context)
        c.save(32, RCX)
        c.save(40, RCX)
        c.call_import(MODULE, "CreateThread")
        c.test(RAX)
        c.jump(spawn_failed, EQ)
        c.mem(b"\x89", RAX, context, THREAD_HANDLE)
    c.imm8(count, 0, 1)
    c.imm8(context, 0, CONTEXT_SIZE)
    c.load(RAX, workers)
    c.compare(count, RAX)
    c.jump(spawn, BELOW)
    c.jump(join)

    c.mark(spawn_failed)
    c.immediate(RAX, 1)
    c.save(result)
    c.mark(join)
    c.test(count)
    c.jump(done, EQ)
    c.imm8(context, 5, CONTEXT_SIZE)
    if thread_library:
        c.mem(b"\x8b", RDI, context, THREAD_HANDLE)
        c.immediate(RSI, 0)
        c.call_import(thread_library, "pthread_join")
        c.regs(b"\x85", RAX, RAX, wide=False)
        c.jump(wait_failed, NE)
    else:
        c.mem(b"\x8b", RCX, context, THREAD_HANDLE)
        c.immediate(RDX, 0xffffffff)
        c.call_import(MODULE, "WaitForSingleObject")
        c.regs(b"\x85", RAX, RAX, wide=False)
        c.jump(wait_failed, NE)
        c.mem(b"\x8b", RCX, context, THREAD_HANDLE)
        c.call_import(MODULE, "CloseHandle")
        c.regs(b"\x85", RAX, RAX, wide=False)
        closed = object()
        c.jump(closed, NE)
        c.immediate(RAX, 1)
        c.save(result)
        c.mark(closed)
    c.imm8(count, 5, 1)
    c.jump(join)
    c.mark(invalid)
    c.immediate(RAX, 1)
    c.epilogue(frame, saved)
    c.mark(done)
    c.load(RAX, result)
    c.epilogue(frame, saved)
    c.mark(wait_failed)
    c.emit(b"\x0f\x0b")  # A live worker may still use the caller's context.
    c.end_function(label, frame, saved)

    emit_worker(c, worker, callback, thread_library is not None)


def emit_worker(c, worker, callback, linux):
    mutex, length, index, limit, iteration = 3, 12, 13, 14, 15
    scalar = RSI
    loop, retry, busy, acquired, finished = (object() for _ in range(5))
    worker_frame = 40
    saved = c.function(worker, worker_frame, (mutex, length, index, limit, iteration, scalar))
    context = RDI if linux else RCX
    for field, register in enumerate((mutex, length, index, limit, scalar)):
        c.mem(b"\x8b", register, context, field * 8)
    c.imm8(length, 5, 8)
    c.immediate(iteration, 0)
    c.mark(loop)
    c.compare(iteration, limit)
    c.jump(finished, EQ)
    c.immediate(R10, 1)
    c.immediate(R11, 128)
    c.mark(retry)
    c.test_immediate(mutex, 8, 1, offset=0)
    c.jump(busy, NE)
    c.immediate(RAX, 0)
    c.emit(b"\xf0")
    c.mem(b"\x0f\xb1", R10, mutex, 0)  # lock cmpxchg
    c.jump(acquired, EQ)
    c.mark(busy)
    c.emit(b"\xf3\x90")  # pause
    c.imm8(R11, 5, 1)
    c.jump(retry, NE)
    if linux:
        from h0_linux_x64 import syscall
        syscall(c, 24)  # sched_yield
    else:
        c.call_import(MODULE, "SwitchToThread")
    c.immediate(R10, 1)
    c.immediate(R11, 128)
    c.jump(retry)
    c.mark(acquired)
    c.mem(b"\x8d", RCX, mutex, 8)
    c.mov(RDX, length)
    c.mov(R8, index)
    c.mov(R9, iteration)
    c.save(32, scalar)
    c.rel(b"\xe8", callback)
    c.mem(b"\xc7", 0, mutex, 0)
    c.emit(bytes(4))  # aligned release store on x64
    c.imm8(iteration, 0, 1)
    c.jump(loop)
    c.mark(finished)
    c.immediate(RAX, 0)
    c.epilogue(worker_frame, saved)
    c.end_function(worker, worker_frame, saved)
