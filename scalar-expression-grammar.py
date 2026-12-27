"""Emit a signature-specific llama.cpp GBNF for pure u64 expression exports.

This is a bounded H0 subset, not the full Tape grammar. It permits the named
function's scalar arguments, optional read-only byte arguments, u64 literals,
operators and lazy selection. It cannot prevent arithmetic or bounds traps. Always
run the native source checker and independent behavior fixtures after generation.
"""
import argparse
import json
from pathlib import Path
import re
import sys

MAX = '18446744073709551615'
UNARY = ('N', '~', '!', 'P', '\\l', '\\t')
BINARY = ('+', '-', '*', '/', '%', '&', '^', '|', '<', '>', 'E', 'D', 'L', 'G', 'S', 'T', 'R', 'A', 'O')
PAIRS = ('min_u64', 'max_u64', 'sub_sat', 'add_sat', 'ceil_div', 'div_zero', 'mod_zero', 'distance')
ORDERS = {'both': ('little', 'big'), 'little': ('little',), 'big': ('big',)}


def quote(text):
    return json.dumps(text, ensure_ascii=True)


def bounded_twenty_digits():
    alternatives = []
    for index, digit in enumerate(MAX):
        low = 1 if index == 0 else 0
        high = int(digit) - 1
        if low > high:
            continue
        parts = [quote(MAX[:index])] if index else []
        parts.append(quote(str(low)) if low == high else '[' + str(low) + '-' + str(high) + ']')
        remaining = len(MAX) - index - 1
        if remaining:
            parts.append('[0-9]{' + str(remaining) + '}')
        alternatives.append(' '.join(parts))
    return ' | '.join(alternatives + [quote(MAX)])


def formula_rules(depth, scalar_helpers=False, *, shared='', scalars=True, trapping_reads=False,
                  orders=ORDERS['both'], names=(), tool=False, expression_only=False, helpers_only=False,
                  helpers=PAIRS, access='all'):
    """Bound the longest accepted spelling, including every optional space."""
    rules = {'space': '" "?',
             'unary': '"!" | "~" | "-"',
             'binary': ' | '.join(quote(op) for op in (
                 '+', '-', '*', '/', '%', '<<', '>>', '<', '<=', '>', '>=',
                 '==', '!=', '&', '^', '|', '&&', '||') if not tool or op not in ('/', '%'))}
    prefix = '|' + ','.join(names) + '|' if names else ''
    # Named registers can be longer than a small child expression. Admit
    # only the spellings which fit, and reserve the longest view spelling
    # in every byte read. Legacy positional rules stay byte-for-byte stable.
    extra = max(map(len, shared), default=1) - 1

    if scalar_helpers:
        rules['pair'] = ' | '.join(map(quote, helpers))

    if shared:
        rules['view'] = ' | '.join(map(quote, shared))
        if depth and access not in ('length', '8'):
            rules['read'] = ' | '.join(quote('.' + order[0] + 'e' + bits)
                                       for order in orders for bits in ('16', '32', '64')
                                       if access in ('all', bits))

    def expression(level, budget):
        key = f'formula-{level}-{budget}'
        if key in rules:
            return key
        if budget >= 20:
            literal = 'unsigned'
        else:
            literal = f'digits-{budget}'
            rest = ' [0-9]{0,' + str(budget-1) + '}' if budget > 1 else ''
            rules[literal] = '"0" | [1-9]' + rest
        if names and scalars and budget < max(map(len, scalars)):
            choices = [quote(s) for s in scalars if len(s) <= budget]
        else:
            choices = ['argument'] if scalars else []
        choices.append(literal)
        if shared:
            if budget >= 3:
                digits = min(16, budget-2)
                choices.append('"0x" [0-9a-fA-F]{1,' + str(digits) + '}')
            room_for_view = budget - extra
            if room_for_view >= 5:
                choices.append('view ".len"')
            if trapping_reads and level and room_for_view >= 4:
                offset = expression(level-1, room_for_view-3)
                choices.append(f'view "[" {offset} "]"')
            if trapping_reads and level and room_for_view >= 9:
                offset = expression(level-1, room_for_view-8)
                choices.append(f'view read "(" {offset} ")"')
            if access != 'length' and level and room_for_view >= 12:
                # Reserve ten punctuation/name bytes. A record offset often
                # needs two operators (row * stride + field) with no parens.
                default_size = max(1, (room_for_view-10)//3)
                room = room_for_view - 10 - default_size
                offset = expression(level-1, room)
                if level >= 2 and room >= 6:
                    index = f'offset-{level}-{room}'
                    ops = min(level-1, room//6, 2)
                    atom = expression(0, (room - 4*ops)//(ops+1))
                    rules[index] = f'{offset} | {atom} (space binary space {atom}){{1,{ops}}}'
                    offset = index
                fallback = expression(level-1, default_size)
                method = '(".get" | read)' if access == 'all' else ('".get"' if access == '8' else 'read')
                choices.append(f'view {method} "(" {offset} "," space {fallback} ")"')
        if not helpers_only and level and budget >= 2:
            choices.append('unary ' + expression(level-1, budget-1))
        if not helpers_only and level and budget >= 8:
            # Two parentheses, two spaces and up to two operator bytes.
            arg = expression(level-1, (budget-6)//2)
            choices.append(f'"(" {arg} space binary space {arg} ")"')
        if not helpers_only and level and budget >= 11:
            # Parentheses, ? and : plus up to four spaces.
            arg = expression(level-1, (budget-8)//3)
            choices.append(f'"(" {arg} space "?" space {arg} space ":" space {arg} ")"')
        if scalar_helpers and level and budget >= 13:
            # The longest label is 8 ASCII bytes. Reserve parentheses,
            # comma and, if possible, one optional space after the comma.
            gap = 'space ' if budget >= 14 else ''
            bound = (budget - 11 - bool(gap)) // 2
            atom = expression(level-1, bound)
            if not helpers_only and bound >= 6:
                part = expression(level-1, (bound-4)//2)
                key_arg = f'argument-{level}-{bound}'
                rules[key_arg] = f'{atom} | {part} space binary space {part}'
                atom = key_arg
            choices.append(f'pair "(" {atom} "," {gap}{atom} ")"')
        rules[key] = ' | '.join(choices)
        return key

    if helpers_only:
        start = expression(depth, 510 - len(prefix))
    elif depth:
        # The model can continue a completed term, e.g. (a*b)+c, without
        # guessing the final depth before emitting its first operand.
        ops = min(depth, 3)
        # Three chains, two outer spaces, six bytes for " ? " and " : ",
        # at most four bytes per spaced binary operator.
        limit = (512 - len(prefix) - 8 - 3 * ops * 4) // (3 * (ops + 1))
        term = expression(depth, limit)
        rules['chain'] = term + ' (space binary space ' + term + '){0,' + str(ops) + '}'
        start = 'chain (space "?" space chain space ":" space chain)?'
        if names:
            # A single formula or two large operands can use the budget
            # otherwise divided among twelve terms of a full ternary.
            wide = expression(depth, (512 - len(prefix) - 6) // 2)
            start = f'({start} | {wide} (space binary space {wide})?)'
    else:
        start = expression(0, 510-len(prefix))
    root = 'space ' + start + ' space'
    if not expression_only:
        root = quote('{' + prefix) + ' ' + root + ' "}"'
    return root, [name + ' ::= ' + body for name, body in rules.items()]


def tool_hint(names, slots, orders, helpers, only, depth, access):
    bindings = [name + (': UTF-8 bytes' if i in slots else ': uint64')
                for i, name in zip('abcdefgh', names)]
    parts = ['Write one expression. Inputs: ' + ', '.join(bindings) + '.',
             'Use the exact input names, preserve units and apply each requested operation once.']
    if slots:
        parts.append('For a byte view s, s.len is its number of bytes.')
        if depth and access != 'length':
            parts.append('Select the method by bit width. An incomplete read returns the fallback.')
            if access in ('all', '8'):
                parts.append('8 bits: s.get(offset, fallback)')
            for order in orders:
                for width in (16, 32, 64):
                    if access in ('all', str(width)):
                        parts.append(f'{order}-endian {width} bits: s.{order[0]}e{width}(offset, fallback)')
    if depth and helpers:
        parts.append('Use nested calls for multiple operations. Available functions:')
        meanings = dict(sub_sat='max(0, x-y)', add_sat='min(18446744073709551615, x+y)',
                        min_u64='smaller', max_u64='larger', distance='absolute difference',
                        mod_zero='x modulo y, 0 if y=0', div_zero='floor(x/y), round DOWN, 0 if y=0',
                        ceil_div='ceil(x/y), round UP, 0 if y=0')
        parts += [f'{key}(x,y) = {meanings[key]}' for key in helpers]
    if depth and not only:
        parts.append('C operators use unsigned wraparound. No / or % operator.')
    return '\n'.join(parts) + '\n'


def bind_tool(signature, expression, names, views, helpers, only, orders, access):
    """Frame an expression and check its vocabulary. The compiler parses it."""
    text = expression.strip(' \t\r\n')
    prefix = '|' + ','.join(names) + '|'
    if (not text or len(prefix) + len(text) > 512 or not text.isascii()
            or any(not (' ' <= c <= '~' or c == '\t') for c in text)):
        raise ValueError('expected one ASCII expression within the 512-byte formula limit')
    methods = {'len'}
    if access in ('all', '8'):
        methods.add('get')
    for order in orders:
        methods.update(f'{order[0]}e{bits}' for bits in ('16', '32', '64') if access in ('all', bits))
    symbols = ' \t(),' if only else ' \t(),+-*~!=<>&^|?:'
    i = 0
    while i < len(text):
        c = text[i]
        if c in symbols:
            i += 1
            continue
        if c.isdigit():
            if views and text[i:i+2] == '0x':
                i += 2
                while i < len(text) and text[i] in '0123456789abcdefABCDEF':
                    i += 1
            else:
                while i < len(text) and text[i].isdigit():
                    i += 1
            continue
        method = c == '.'
        i += int(method)
        start = i
        while i < len(text) and (text[i].isalnum() or text[i] == '_'):
            i += 1
        word = text[start:i]
        following = text[i:].lstrip(' \t')
        if method:
            valid = bool(views) and word in methods and following.startswith('(') == (word != 'len')
        elif following.startswith('('):
            valid = word in helpers
        else:
            valid = word in names and following.startswith('.') == (word in views)
        if not valid:
            raise ValueError('unexpected name or operator in bound tool expression')
    return signature + '{' + prefix + text + '}\n'


def grammar(name, arity, depth, *, formula=False, body_only=False, scalar_helpers=False, brief=False,
            shared='', trapping_reads=False, byte_order='both', names=(), tool=False,
            expression_only=False, helpers_only=False, bind=None, helpers=(), access='all', batch=False):
    if (not name and not body_only) or (name is not None and not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name)):
        raise ValueError('name must be an ASCII H0 export identifier')
    if type(arity) is not int or not 1 <= arity <= 8:
        raise ValueError('arity must be in 1..8 for the native scalar subset')
    if names:
        if (not formula or len(names) != arity or len(set(names)) != arity or
                any(not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,63}', n) for n in names)):
            raise ValueError('--names requires --formula and one distinct identifier per parameter')
        if len(','.join(names)) > 256:
            raise ValueError('the grammar reserves at most 256 bytes for the comma-separated names')
    if tool and (not names or body_only or trapping_reads or not name or len(name) > 64):
        raise ValueError('--tool requires --name, --formula, --names and checked byte reads')
    if batch and not tool:
        raise ValueError('--batch requires --tool')
    if (expression_only or helpers_only or bind is not None) and not tool:
        raise ValueError('--expression-only, --helpers-only and --bind require --tool')
    if helpers:
        if not tool or any(s not in PAIRS for s in helpers) or len(set(helpers)) != len(helpers):
            raise ValueError('--helpers requires a tool and a list of distinct standard binary helpers')
        scalar_helpers = True
    if access != 'all' and (not tool or not shared or access not in ('length', '8', '16', '32', '64')):
        raise ValueError('--view-access requires a tool with at least one byte argument')
    if access in ('length', '8') and byte_order != 'both':
        raise ValueError('--byte-order applies to wide reads only')
    if helpers_only:
        if shared:
            raise ValueError('--helpers-only is for scalar tools')
        scalar_helpers = True
    if type(depth) is not int or not 0 <= depth <= 8:
        raise ValueError('max-depth must be in 0..8')
    if scalar_helpers and not formula:
        raise ValueError('--scalar-helpers requires --formula and the >+S module in the caller')
    slots = 'abcdefgh'[:arity]
    if shared and (not formula or ''.join(s for s in slots if s in shared) != shared):
        raise ValueError('--shared needs --formula and ordered distinct slots within the arity, e.g. ac')
    if trapping_reads and not shared:
        raise ValueError('--allow-trapping-reads requires --shared')
    if byte_order not in ORDERS or (byte_order != 'both' and not shared):
        raise ValueError('--byte-order little or big requires --shared')
    if len(shared) + arity > 12:
        raise ValueError('shared views and scalars exceed the 12 argument slots')
    labels = dict(zip(slots, names or slots))
    scalars = [labels[s] for s in slots if s not in shared]
    signature = '' if body_only else str(arity) + name + ("'" + shared if shared else '') + ' '
    if tool:
        directive = '#tool[]\n' if batch else '#tool\n'
        signature = ('>+S\n' if scalar_helpers else '') + directive + signature
    enabled = (helpers or PAIRS) if scalar_helpers else ()
    if bind is not None and brief:
        raise ValueError('--bind and --brief are mutually exclusive')
    if brief and tool:
        hint = tool_hint(names, shared, ORDERS[byte_order], enabled, helpers_only, depth, access)
        if expression_only:
            return hint
        return ('Emit this tool with expression replaced:\n' + signature + '{|' + ','.join(names)
                + '| expression}\n' + hint)
    shared = [labels[s] for s in shared]
    if bind is not None:
        return bind_tool(signature, bind, names, shared, enabled, helpers_only, ORDERS[byte_order], access)
    if brief:
        registers = ','.join(scalars)
        slot = '{expression}' if formula else 'expression'
        if names:
            slot = '{|' + ','.join(names) + '| expression}'
        operands = f'u64 {registers} or decimals' if scalars else 'u64 decimals'
        text = f'Emit {signature}{slot} using {operands}.'
        if shared:
            v = shared[0]
            text += f' Hex 0x literals allowed. Byte views {",".join(shared)} support {v}.len.'
            if names:
                text += ' Lengths and offsets count UTF-8 bytes directly.'
            if depth:
                text += f' Use byte offset i, fallback x. For a single byte use {v}.get(i,x).'
                for order in ORDERS[byte_order]:
                    prefix = order[0] + 'e'
                    for bits in (16, 32, 64):
                        text += f' For {order}-endian unsigned {bits}-bit use {v}.{prefix}{bits}(i,x).'
                if trapping_reads:
                    text += f' {v}[i] and wide reads without x trap on bounds.'
        if depth and formula:
            text += ' Use C operators, parentheses and ?: with unsigned wraparound.'
            if scalar_helpers and names:
                text += (' Prefer the matching helper. sub_sat(x,y) subtracts with a floor of zero. '
                         'add_sat(x,y) adds with a ceiling of u64 max. div_zero(x,y) gives the whole '
                         'quotient rounded down. ceil_div(x,y) gives the quotient rounded up. '
                         'mod_zero(x,y) gives the remainder. All three return 0 for y=0. '
                         'min_u64(x,y), max_u64(x,y), distance(x,y) give minimum, maximum, absolute difference.')
            elif scalar_helpers:
                text += (' ' + ', '.join(PAIRS) + ' take (x,y). _sat clamps. '
                         'ceil_div rounds up. Division helpers return 0 for y=0.')
        elif depth:
            text += (' Use prefix operators with TAB between operands. E D L G S T A O mean '
                     '== != <= >= << >> && ||. \\i takes condition, yes, no.')
        return text + '\n'
    if formula:
        expr, rules = formula_rules(depth, scalar_helpers, shared=shared, scalars=scalars,
                                    trapping_reads=trapping_reads, orders=ORDERS[byte_order],
                                    names=names, tool=tool, expression_only=expression_only, helpers_only=helpers_only,
                                    helpers=helpers or PAIRS, access=access)
    else:
        expr, rules = 'expr-' + str(depth), []
    root = expr if body_only or expression_only else quote(signature) + ' ' + expr + ' "\\n"?'
    lines = ['# Pure u64 expression subset; source and behavior checks remain required.',
             'root ::= ' + root,
             *(['argument ::= ' + ' | '.join(map(quote, scalars))] if scalars else []),
             'unsigned ::= "0" | [1-9] [0-9]{0,18} | u64-twenty',
             'u64-twenty ::= ' + bounded_twenty_digits()]
    if formula:
        return '\n'.join(lines + rules) + '\n'
    lines += ['unary ::= ' + ' | '.join(quote(op) for op in UNARY),
              'binary ::= ' + ' | '.join(quote(op) for op in BINARY),
              'expr-0 ::= argument | unsigned']
    for level in range(1, depth+1):
        child = 'expr-' + str(level-1)
        lines.append('expr-' + str(level) + ' ::= argument | unsigned | unary ' + child
                     + ' | binary ' + child + ' "\\t" ' + child
                     + ' | "\\\\i" ' + child + ' "\\t" ' + child + ' "\\t" ' + child)
    return '\n'.join(lines) + '\n'


def read_candidate(path):
    with path.open('rb') as stream:
        data = stream.read(1025)
    if len(data) > 1024:
        raise ValueError('expected a candidate file of at most 1024 bytes including whitespace')
    return data.decode('utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', help='Export identifier, required unless using --body-only')
    parser.add_argument('--body-only', action='store_true', help='Generate only a body for h0_propose')
    parser.add_argument('--formula', action='store_true', help='Use bounded braced infix expressions')
    parser.add_argument('--names', help='Formula parameter names in slot order, separated by commas')
    parser.add_argument('--tool', action='store_true', help='Generate a full #tool library with named inputs')
    parser.add_argument('--batch', action='store_true', help='Export the --tool formula for a batch of argument objects')
    parser.add_argument('--expression-only', action='store_true', help='Decode only the inside of a named tool formula')
    parser.add_argument('--helpers-only', action='store_true', help='Restrict a scalar tool to literals, names and helper calls')
    parser.add_argument('--helpers', help='Comma-separated subset of standard binary functions for a tool')
    parser.add_argument('--view-access', choices=('all', 'length', '8', '16', '32', '64'), default='all',
                        help='Limit a tool to byte lengths or lengths and one read width in bits')
    parser.add_argument('--bind', type=Path, help='Frame one expression from a UTF-8 file in a #tool library')
    parser.add_argument('--shared', default='', metavar='SLOTS',
                        help='Read-only byte arguments in --formula, e.g. ac for slots a and c')
    parser.add_argument('--allow-trapping-reads', action='store_true',
                        help='Allow indexing and wide reads without a fallback in --shared formulas')
    parser.add_argument('--byte-order', choices=tuple(ORDERS), default='both',
                        help='Limit wide byte view reads to the specified byte order')
    parser.add_argument('--scalar-helpers', action='store_true', help='Allow named binary helpers from >+S')
    parser.add_argument('--brief', action='store_true', help='Emit matching model instructions in place of GBNF')
    parser.add_argument('--arity', type=int, choices=range(1,9), help='Inferred when --names is provided')
    parser.add_argument('--max-depth', type=int, choices=range(9), default=4)
    parser.add_argument('--output', type=Path, help='New file in an existing directory; default stdout')
    args = parser.parse_args()
    try:
        names = args.names.split(',') if args.names is not None else ()
        text = grammar(args.name, args.arity or len(names), args.max_depth, formula=args.formula, body_only=args.body_only,
                       scalar_helpers=args.scalar_helpers, brief=args.brief, shared=args.shared,
                       trapping_reads=args.allow_trapping_reads, byte_order=args.byte_order, names=names, tool=args.tool,
                       expression_only=args.expression_only, helpers_only=args.helpers_only, batch=args.batch,
                       helpers=args.helpers.split(',') if args.helpers is not None else (), access=args.view_access,
                       bind=read_candidate(args.bind) if args.bind is not None else None)
        if args.output is None:
            sys.stdout.write(text)
        else:
            args.output.parent.resolve(strict=True)
            with args.output.open('x', encoding='utf-8', newline='\n') as handle:
                handle.write(text)
    except (ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
