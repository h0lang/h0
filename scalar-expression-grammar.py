"""Emit a signature-specific llama.cpp GBNF for pure u64 expression exports.

This is a bounded H0 subset, not the full Tape grammar. It permits the named
function's scalar arguments, canonical u64 literals, unary/binary operations and
lazy selection. It does not prove behavior or prevent arithmetic traps. Always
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


def formula_rules(depth, scalar_helpers=False):
    """Bound the longest accepted spelling, including every optional space."""
    rules = {'space': '" "?',
             'unary': '"!" | "~" | "-"',
             'binary': ' | '.join(quote(op) for op in (
                 '+', '-', '*', '/', '%', '<<', '>>', '<', '<=', '>', '>=',
                 '==', '!=', '&', '^', '|', '&&', '||'))}

    if scalar_helpers:
        rules['pair'] = ' | '.join(map(quote, PAIRS))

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
        choices = ['argument', literal]
        if level and budget >= 2:
            choices.append('unary ' + expression(level-1, budget-1))
        if level and budget >= 8:
            # Two parentheses, two spaces and up to two operator bytes.
            arg = expression(level-1, (budget-6)//2)
            choices.append(f'"(" {arg} space binary space {arg} ")"')
        if level and budget >= 11:
            # Parentheses, ? and : plus up to four spaces.
            arg = expression(level-1, (budget-8)//3)
            choices.append(f'"(" {arg} space "?" space {arg} space ":" space {arg} ")"')
        if scalar_helpers and level and budget >= 13:
            # The longest label is 8 ASCII bytes. Reserve parentheses,
            # comma and, if possible, one optional space after the comma.
            gap = 'space ' if budget >= 14 else ''
            bound = (budget - 11 - bool(gap)) // 2
            atom = expression(level-1, bound)
            if bound >= 6:
                part = expression(level-1, (bound-4)//2)
                key_arg = f'argument-{level}-{bound}'
                rules[key_arg] = f'{atom} | {part} space binary space {part}'
                atom = key_arg
            choices.append(f'pair "(" {atom} "," {gap}{atom} ")"')
        rules[key] = ' | '.join(choices)
        return key

    if depth:
        # The model can continue a completed term, e.g. (a*b)+c, without
        # guessing the final depth before emitting its first operand.
        ops = min(depth, 3)
        # Three chains, two outer spaces, six bytes for " ? " and " : ",
        # at most four bytes per spaced binary operator.
        limit = (512 - 8 - 3 * ops * 4) // (3 * (ops + 1))
        term = expression(depth, limit)
        rules['chain'] = term + ' (space binary space ' + term + '){0,' + str(ops) + '}'
        start = 'chain (space "?" space chain space ":" space chain)?'
    else:
        start = expression(0, 510)
    return '"{" space ' + start + ' space "}"', [name + ' ::= ' + body for name, body in rules.items()]


def grammar(name, arity, depth, *, formula=False, body_only=False, scalar_helpers=False, brief=False):
    if (not name and not body_only) or (name is not None and not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name)):
        raise ValueError('name must be an ASCII H0 export identifier')
    if type(arity) is not int or not 1 <= arity <= 8:
        raise ValueError('arity must be in 1..8 for the native scalar subset')
    if type(depth) is not int or not 0 <= depth <= 8:
        raise ValueError('max-depth must be in 0..8')
    if scalar_helpers and not formula:
        raise ValueError('--scalar-helpers requires --formula and the >+S module in the caller')
    if brief:
        registers = ','.join(chr(97 + i) for i in range(arity))
        header = '' if body_only else str(arity) + name + ' '
        slot = '{expression}' if formula else 'expression'
        text = f'Emit {header}{slot} using u64 {registers} or decimals.'
        if depth and formula:
            text += ' Use C operators, parentheses and ?: with unsigned wraparound.'
            if scalar_helpers:
                text += (' ' + ', '.join(PAIRS) + ' take (x,y). _sat clamps. '
                         'ceil_div rounds up. Division helpers return 0 for y=0.')
        elif depth:
            text += (' Use prefix operators with TAB between operands. E D L G S T A O mean '
                     '== != <= >= << >> && ||. \\i takes condition, yes, no.')
        return text + '\n'
    expr, rules = formula_rules(depth, scalar_helpers) if formula else ('expr-' + str(depth), [])
    root = expr if body_only else quote(str(arity) + name + ' ') + ' ' + expr + ' "\\n"?'
    lines = ['# Pure u64 expression subset; source and behavior checks remain required.',
             'root ::= ' + root,
             'argument ::= ' + ' | '.join(quote(chr(97+i)) for i in range(arity)),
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--name', help='Export identifier, required unless using --body-only')
    parser.add_argument('--body-only', action='store_true', help='Generate only a body for h0_propose')
    parser.add_argument('--formula', action='store_true', help='Use bounded braced infix expressions')
    parser.add_argument('--scalar-helpers', action='store_true', help='Allow named binary helpers from >+S')
    parser.add_argument('--brief', action='store_true', help='Emit matching model instructions in place of GBNF')
    parser.add_argument('--arity', required=True, type=int, choices=range(1,9))
    parser.add_argument('--max-depth', type=int, choices=range(9), default=4)
    parser.add_argument('--output', type=Path, help='New file in an existing directory; default stdout')
    args = parser.parse_args()
    try:
        text = grammar(args.name, args.arity, args.max_depth, formula=args.formula, body_only=args.body_only,
                       scalar_helpers=args.scalar_helpers, brief=args.brief)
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
