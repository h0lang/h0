"""Import the arithmetic subset of Python into H0."""
import ast
from bisect import bisect_right

from h0_syntax import H0Error, INTRINSICS, MAX, Node, always_returns, pack, validate

OPERATORS = {
    ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.FloorDiv: "/", ast.Mod: "%",
    ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^", ast.LShift: "<<", ast.RShift: ">>",
    ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
    ast.USub: "-", ast.Invert: "~", ast.Not: "!",
}


def convert(source, path):
    tree = ast.parse(source, filename=str(path))
    declared = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    unit = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)
            and isinstance(node.returns, ast.Constant) and node.returns.value is None}
    returns_none = False
    lines = [0, *(i + 1 for i, char in enumerate(source) if char == "\n")]
    locals_ = set()

    def fail(node, message):
        raise H0Error(f"{path}:{node.lineno}:{node.col_offset + 1}: {message}")

    def make(node, kind, *args):
        return Node(kind, args, lines[node.lineno - 1] + node.col_offset)

    def name(node):
        value = node.arg if isinstance(node, ast.arg) else node.id
        if not value.isascii() or value in INTRINSICS.keys() | {"range"}:
            fail(node, f"unsupported identifier {value!r}")
        return value

    def operator(node, op):
        symbol = OPERATORS.get(type(op))
        if symbol is None:
            fail(node, f"unsupported operator {type(op).__name__}")
        return symbol

    def expr(node, discard=False):
        if isinstance(node, ast.Constant) and isinstance(node.value, bytes):
            return make(node, "bytes", node.value.hex())
        if isinstance(node, ast.Constant) and type(node.value) in (bool, int):
            if node.value > MAX:
                fail(node, "literal exceeds u64")
            return make(node, "num", int(node.value))
        if isinstance(node, ast.Name):
            return make(node, "var", name(node))
        if isinstance(node, ast.UnaryOp):
            return make(node, "un", operator(node, node.op), expr(node.operand))
        if isinstance(node, ast.BinOp):
            right = node.right
            if (isinstance(node.op, ast.Sub) and isinstance(node.left, ast.Constant)
                    and type(node.left.value) is int and node.left.value == 64
                    and isinstance(right, ast.Call) and not (right.args or right.keywords)
                    and isinstance(right.func, ast.Attribute) and right.func.attr == "bit_length"):
                return make(node, "call", "clz64", (expr(right.func.value),))
            return make(node, "bin", operator(node, node.op), expr(node.left), expr(node.right))
        if isinstance(node, ast.IfExp):
            return make(node, "call", "select", tuple(expr(part) for part in (node.test, node.body, node.orelse)))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            return make(node, "bin", operator(node, node.ops[0]), expr(node.left), expr(node.comparators[0]))
        if isinstance(node, ast.Subscript):
            index = node.slice
            if not isinstance(index, ast.Slice):
                return make(node, "load", expr(node.value), expr(index))
            if index.lower is not None and index.upper is not None and index.step is None:
                return make(node, "slice", expr(node.value), expr(index.lower), expr(index.upper))
        if isinstance(node, ast.Call) and not node.keywords:
            if isinstance(node.func, ast.Name):
                if node.func.id in locals_:
                    fail(node, "calls through local bindings are unsupported")
                if node.func.id == "len" and "len" not in declared and len(node.args) == 1:
                    return make(node, "len", expr(node.args[0]))
                if node.func.id == "bytearray" and "bytearray" not in declared and len(node.args) == 1:
                    return make(node, "alloc", expr(node.args[0]))
                if node.func.id in unit and not discard:
                    fail(node, "a None-returning call must be used as a statement")
                return make(node, "call", name(node.func), tuple(map(expr, node.args)))
            if isinstance(node.func, ast.Attribute) and node.func.attr == "bit_count" and not node.args:
                return make(node, "call", "pop", (expr(node.func.value),))
        fail(node, f"unsupported expression {type(node).__name__}")

    def block(body):
        return tuple(statement(node) for node in body)

    def integer_annotation(node):
        if node is not None and not (isinstance(node, ast.Name) and node.id in {"int", "u64"}):
            fail(node, "only int or u64 annotations are supported")

    def statement(node):
        if isinstance(node, (ast.Break, ast.Continue)):
            return make(node, "break" if isinstance(node, ast.Break) else "continue", 0)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            return make(node, "do", expr(node.value, discard=True))
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                return make(node, "set", name(target), "=", expr(node.value))
            if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and not isinstance(target.slice, ast.Slice):
                return make(node, "store", name(target.value), expr(target.slice), expr(node.value))
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            integer_annotation(node.annotation)
            return make(node, "set", name(node.target), "=", expr(node.value))
        if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            return make(node, "set", name(node.target), operator(node, node.op) + "=", expr(node.value))
        if isinstance(node, ast.Return):
            if returns_none:
                if node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None):
                    fail(node, "expected a None return")
                return make(node, "ret", make(node, "num", 0))
            if node.value is not None:
                return make(node, "ret", expr(node.value))
        if isinstance(node, ast.If):
            return make(node, "if", expr(node.test), block(node.body), block(node.orelse))
        if isinstance(node, ast.While) and not node.orelse:
            return make(node, "while", expr(node.test), block(node.body))
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and not node.orelse:
            seq = node.iter
            if (isinstance(seq, ast.Call) and isinstance(seq.func, ast.Name) and seq.func.id == "range"
                    and len(seq.args) == 1 and not seq.keywords):
                return make(node, "for", name(node.target), expr(seq.args[0]), block(node.body))
        fail(node, f"unsupported statement {type(node).__name__}")

    functions = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.decorator_list:
            fail(node, "expected an undecorated function definition")
        args = node.args
        if args.defaults or args.kwonlyargs or args.vararg or args.kwarg:
            fail(node, "only simple positional parameters are supported")
        parameters = args.posonlyargs + args.args
        spans = []
        mutable = []
        for i, arg in enumerate(parameters):
            if isinstance(arg.annotation, ast.Name) and arg.annotation.id in {"bytes", "bytearray"}:
                spans.append(i)
                if arg.annotation.id == "bytearray":
                    mutable.append(i)
            else:
                integer_annotation(arg.annotation)
        returns_none = node.name in unit
        if not returns_none:
            integer_annotation(node.returns)
        if not node.name.isascii() or node.name in INTRINSICS.keys() | {"range"}:
            fail(node, f"unsupported function name {node.name!r}")
        locals_ = {arg.arg for arg in parameters}
        locals_.update(child.id for child in ast.walk(node)
                       if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store))
        statements = block(node.body)
        if returns_none and not always_returns(statements):
            statements += (make(node, "ret", make(node, "num", 0)),)
        fn = make(node, "fn", node.name, tuple(map(name, parameters)), statements)
        functions.append(Node(fn.kind, fn.args, fn.pos, tuple(spans), tuple(mutable)))

    def validation_error(message, pos):
        line = bisect_right(lines, pos)
        raise H0Error(f"{path}:{line}:{pos - lines[line - 1] + 1}: {message}")

    if not functions:
        raise H0Error(f"{path}:1:1: expected a function")
    validate(functions, validation_error)
    return pack(functions)
