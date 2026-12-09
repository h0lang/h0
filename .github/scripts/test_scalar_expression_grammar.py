"""Check emitted numeric rules and native behavior of independently built ASTs."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import re
import secrets
import subprocess

OUT = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[2]
MASK = (1 << 64) - 1


def numeric_regex(name, rules, active=()):
    # Resolve the actual emitted regular numeric rules, including references.
    assert name not in active, 'Cyclic numeric grammar reference'
    rule = rules[name]
    tokens = re.findall(r'"(?:[^"\\]|\\.)*"|\[[^\]]+\](?:\{[0-9]+(?:,[0-9]*)?\})?|[a-z][a-z0-9-]*|\|', rule)
    assert ''.join(tokens) == re.sub(r'\s+', '', rule)
    parts = []
    for token in tokens:
        if token.startswith('"'):
            parts.append(re.escape(json.loads(token)))
        elif token.startswith('[') or token == '|':
            parts.append(token)
        else:
            parts.append('(?:' + numeric_regex(token, rules, active+(name,)) + ')')
    return ''.join(parts)


def render(ast):
    if isinstance(ast, (int, str)):
        return str(ast)
    op, *children = ast
    return op + '\t'.join(render(c) for c in children)


def evaluate(ast, arguments):
    if isinstance(ast, int):
        return ast
    if isinstance(ast, str):
        return arguments[ord(ast)-97]
    op, *children = ast
    a = evaluate(children[0], arguments)
    if op == '\\i':
        return evaluate(children[1 if a else 2], arguments)
    if op == 'A':
        return int(bool(a) and bool(evaluate(children[1], arguments)))
    if op == 'O':
        return int(bool(a) or bool(evaluate(children[1], arguments)))
    if len(children) == 1:
        return {'N': lambda: (-a) & MASK, '~': lambda: a ^ MASK, '!': lambda: int(not a),
                'P': lambda: a.bit_count(), '\\l': lambda: 64-a.bit_length(),
                '\\t': lambda: (a & -a).bit_length()-1 if a else 64}[op]()
    b = evaluate(children[1], arguments)
    operations = {'+': lambda: (a+b)&MASK, '-': lambda: (a-b)&MASK, '*': lambda: (a*b)&MASK,
                  '/': lambda: a//b, '%': lambda: a%b, '&': lambda: a&b, '^': lambda: a^b,
                  '|': lambda: a|b, '<': lambda: int(a<b), '>': lambda: int(a>b),
                  'E': lambda: int(a==b), 'D': lambda: int(a!=b), 'L': lambda: int(a<=b),
                  'G': lambda: int(a>=b), 'S': lambda: (a << (b%64))&MASK,
                  'T': lambda: a >> (b%64),
                  'R': lambda: ((a << (b%64)) | (a >> ((-b)%64)))&MASK}
    return operations[op]()


def main():
    grammar_path = Path(os.environ.get('H0_EXPRESSION_GRAMMAR', str(ROOT/'scalar-expression-grammar.py')))
    spec = importlib.util.spec_from_file_location('expression_grammar', grammar_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = Path(os.environ.get('H0_TEST_OUTPUT_DIR', str(ROOT))).resolve(strict=True)
    assert output.is_dir()
    mode = 0 if os.name == 'nt' else 1
    seed = Path(os.environ.get('H0_TEST_NATIVE_SEED', str(ROOT/'bootstrap/seed'/
                         ('h0-windows-x64.exe' if mode == 0 else 'h0-linux-x64')))).resolve(strict=True)
    grammar = module.grammar('sample', 3, 3)
    rules = dict(line.split(' ::= ', 1) for line in grammar.splitlines() if ' ::= ' in line)
    number = re.compile('(?:' + numeric_regex('unsigned', rules) + ')')
    rng = random.Random(2026120907)
    positives = [0,1,9,10,10**18,10**19-1,10**19,MASK-1,MASK]
    positives += [rng.randrange(MASK+1) for _ in range(1000)]
    negatives = [str(MASK+1),str(10**20-1),str(10**20),'00','01','-1','+1','1.0','1e3','']
    negatives += [str(rng.randrange(MASK+1,10**20)) for _ in range(1000)]
    assert all(number.fullmatch(str(n)) for n in positives)
    assert not any(number.fullmatch(n) for n in negatives)
    # These mutations must invalidate the numeric check itself.
    mutations = ['"0" | [0-9]{1,20}', '"0" | [1-9] [0-9]{0,18}']
    for replacement_rule in mutations:
        changed = dict(rules, unsigned=replacement_rule)
        pattern = re.compile('(?:' + numeric_regex('unsigned', changed) + ')')
        assert not (all(pattern.fullmatch(str(n)) for n in positives)
                    and not any(pattern.fullmatch(n) for n in negatives)), 'Numeric mutation escaped detection'
    assert len(module.grammar('eight',8,8)) < 8192
    for name, arity, depth in [('bad-name',3,3), ('ok',0,3), ('ok',9,3), ('ok',3,-1), ('ok',3,9)]:
        try:
            module.grammar(name,arity,depth)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid signature/depth accepted')
    unary = ('N','~','!','P','\\l','\\t')
    binary = ('+','-','*','/','%','&','^','|','<','>','E','D','L','G','S','T','R','A','O')
    assert set(unary) == set(module.UNARY) and set(binary) == set(module.BINARY)

    def random_ast(depth):
        if not depth or rng.randrange(4) == 0:
            return rng.choice(['a','b','c',0,1,63,64,65,1<<63,MASK])
        op = rng.choice(unary + binary + ('\\i',))
        if op in unary:
            return (op, random_ast(depth-1))
        if op == '\\i':
            return (op,random_ast(depth-1),random_ast(depth-1),random_ast(depth-1))
        return (op,random_ast(depth-1),rng.randrange(1,66) if op in ('/','%') else random_ast(depth-1))

    asts = [0,1,10**19,MASK,'a','b','c']
    asts += [(op,'a') for op in unary]
    asts += [(op,'a',3 if op in ('/','%') else 'b') for op in binary]
    asts += [('\\i','a','b','c')]
    asts += [random_ast(3) for _ in range(64)]
    args = [(0,0,0),(0,1,MASK),(1,0,42),(MASK,MASK,64),(1<<63,65,0),(64,63,1)]
    args += [tuple(rng.getrandbits(64) for _ in range(3)) for _ in range(2)]
    functions = [('sample_'+str(i),ast) for i,ast in enumerate(asts)]
    source = ''.join('3'+name+' '+render(ast)+'\n' for name,ast in functions)
    cases = [(name,a,evaluate(ast,a)) for name,ast in functions for a in args]
    # Verify every advertised argument count with full-width ABI values.
    for arity in range(1,9):
        name = 'abi_' + str(arity)
        source += str(arity) + name + ' ' + chr(96+arity) + '\n'
        arguments = tuple(MASK-i for i in range(arity))
        cases.append((name, arguments, arguments[-1]))
    env = os.environ.copy()
    env.update(TEMP=str(output),TMP=str(output),TMPDIR=str(output),PYTHONDONTWRITEBYTECODE='1')
    prefix = 'scalar-expression-native-' + secrets.token_hex(8)
    runs = []

    def native(batch, label, wrong=False):
        assertions = []
        for i,(name,a,expected) in enumerate(batch):
            if wrong and i == 0:
                expected ^= 1
            assertions.append('?D:'+name+'\t'+'\t'.join(map(str,a))+'\t'+str(expected)+'.'+str(i+1))
        tape = ('0 '+' '.join(assertions)+' 0\n'+source).encode('utf-8')
        file = output/(prefix+'-'+label+'.h0')
        with file.open('xb') as handle:
            handle.write(tape)
        check = subprocess.run([str(seed),str(5+mode)],input=tape,capture_output=True,env=env,timeout=30)
        assert check.returncode == 0, check.stdout+check.stderr
        build = subprocess.run([str(seed),str(mode)],input=tape,capture_output=True,env=env,timeout=30)
        assert build.returncode == 0, build.stdout+build.stderr
        binary_file = output/(prefix+'-'+label+('.exe' if mode == 0 else ''))
        with binary_file.open('xb') as handle:
            handle.write(build.stdout)
        if mode:
            binary_file.chmod(0o700)
        result = subprocess.run([str(binary_file)],capture_output=True,env=env,timeout=15)
        assert result.returncode == (1 if wrong else 0), (label,result.returncode)
        runs.append({'label':label,'cases':len(batch),'native_exit':result.returncode,
                     'source_sha256':hashlib.sha256(tape).hexdigest()})

    for start in range(0,len(cases),128):
        native(cases[start:start+128],str(start))
    native(cases[:128],'wrong-expected-control',True)
    report = {'platform':'windows-x64' if mode == 0 else 'linux-x64',
              'seed_sha256':hashlib.sha256(seed.read_bytes()).hexdigest(),
              'grammar_generator_sha256':hashlib.sha256(grammar_path.read_bytes()).hexdigest(),
              'numeric_positive_cases':len(positives),'numeric_negative_cases':len(negatives),
              'numeric_mutation_controls_rejected':len(mutations),
              'expression_exports':len(functions),'signature_exports':8,'arities_verified':list(range(1,9)),
              'native_behavior_cases':len(cases),
              'runs':runs,'new_directories_created':False}
    destination = os.environ.get('H0_EXPRESSION_REPORT')
    if destination:
        with Path(destination).open('x',encoding='utf-8') as handle:
            json.dump(report,handle,indent=2)
    print(json.dumps(report,indent=2),flush=True)


if __name__ == '__main__':
    main()
