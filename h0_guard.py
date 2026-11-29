"""Private callbacks for scoped access to a mutex-protected byte buffer."""

from h0_syntax import Node


PROTECT = "_h0_mutex_protect"
WITH_PREFIX = "_h0_mutex_with__"
PARALLEL_PREFIX = "_h0_mutex_parallel__"
CALLBACK_PREFIXES = (WITH_PREFIX, PARALLEL_PREFIX)


def uses_mutex(functions):
    return any(fn.args[0] == PROTECT or fn.args[0].startswith(CALLBACK_PREFIXES) for fn in functions)


def uses_parallel_mutex(functions):
    return any(fn.args[0].startswith(PARALLEL_PREFIX) for fn in functions)


def calls(tree):
    if isinstance(tree, Node):
        if tree.kind == "call":
            yield tree
        yield from calls(tree.args)
    elif isinstance(tree, tuple):
        for child in tree:
            yield from calls(child)


def guarded_callbacks(functions, fail):
    names = {fn.args[0]: fn for fn in functions}
    wrappers = {}
    for name, fn in names.items():
        if name != PROTECT and not name.startswith(CALLBACK_PREFIXES):
            continue
        arity = len(fn.args[1])
        if (fn.kind != "extern" or not arity or fn.byte_params != (0,) or fn.mut_params != (0,)
                or fn.owns_signature or fn.tagged_signature):
            fail("mutex operations require an extern with a first mutable buffer and a scalar result", fn.pos)
        if name == PROTECT:
            if arity != 1:
                fail("mutex protection takes exactly one owned buffer", fn.pos)
            continue
        prefix = next(prefix for prefix in CALLBACK_PREFIXES if name.startswith(prefix))
        if prefix == PARALLEL_PREFIX and arity != 4:
            fail("parallel mutex operations take a buffer, worker count, iteration count, and scalar input", fn.pos)
        target = name[len(prefix):]
        body = names.get(target)
        if (body is None or body.kind != "fn" or not body.internal or len(body.args[1]) != arity
                or body.byte_params != (0,) or body.mut_params != (0,)
                or body.owns_signature or body.tagged_signature):
            fail("mutex callback must be private and match its guarded call signature", fn.pos)
        wrappers[name] = target

    targets = frozenset(wrappers.values())
    if targets:
        for fn in functions:
            for call in calls(fn.args[2]):
                if call.args[0] in targets:
                    fail("mutex callback can only be called through its guarded operation", call.pos)
    return wrappers


def guarded_scope(functions, wrappers, fail):
    """Keep protected loans inside checked H0 functions."""
    if not wrappers:
        return
    from h0_host import operation_name

    names = {fn.args[0]: fn for fn in functions}
    pending = list(wrappers.values())
    checked = set()
    while pending:
        name = pending.pop()
        if name in checked:
            continue
        checked.add(name)
        for call in calls(names[name].args[2]):
            callee = call.args[0]
            fn = names.get(callee)
            if fn is None or callee == PROTECT or callee in wrappers:
                continue
            if fn.kind == "fn":
                pending.append(callee)
            elif not operation_name(fn):
                fail("guarded callback cannot call an unchecked external function", call.pos)
