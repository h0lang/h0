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


def grammar(name, arity, depth):
    if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', name):
        raise ValueError('name must be an ASCII H0 export identifier')
    if type(arity) is not int or not 1 <= arity <= 8:
        raise ValueError('arity must be in 1..8 for the native scalar subset')
    if type(depth) is not int or not 0 <= depth <= 8:
        raise ValueError('max-depth must be in 0..8')
    lines = ['# Pure u64 expression subset; source and behavior checks remain required.',
             'root ::= ' + quote(str(arity) + name + ' ') + ' expr-' + str(depth) + ' "\\n"?',
             'argument ::= ' + ' | '.join(quote(chr(97+i)) for i in range(arity)),
             'unsigned ::= "0" | [1-9] [0-9]{0,18} | u64-twenty',
             'u64-twenty ::= ' + bounded_twenty_digits(),
             'unary ::= ' + ' | '.join(quote(op) for op in UNARY),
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
    parser.add_argument('--name', required=True)
    parser.add_argument('--arity', required=True, type=int, choices=range(1,9))
    parser.add_argument('--max-depth', type=int, choices=range(9), default=4)
    parser.add_argument('--output', type=Path, help='New file in an existing directory; default stdout')
    args = parser.parse_args()
    try:
        text = grammar(args.name, args.arity, args.max_depth)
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
