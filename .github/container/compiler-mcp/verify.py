"""Actual SDK replay against the built Linux amd64 compiler-MCP image."""
import asyncio
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[3]
RUN = ['docker','run','--rm','-i','--pull=never','--platform','linux/amd64',
       '--network','none','--read-only','--cap-drop=ALL','--security-opt','no-new-privileges']
SEED_SHA = '569a72b7a4f0b21627e65046e581712e4b5a2cd2e6a4436dec6679be99d64cae'


def invoke(args):
    run = subprocess.run(args,capture_output=True,text=True,encoding='utf-8',timeout=90)
    assert run.returncode == 0, (args,run.stderr)
    return run.stdout


async def main():
    if len(sys.argv) != 2:
        raise SystemExit('Usage: verify.py IMAGE')
    image = sys.argv[1]
    nonce = secrets.token_hex(6)
    report_path = Path(os.environ.get('H0_CONTAINER_MCP_REPORT',str(ROOT/('compiler-mcp-container-'+nonce+'.json'))))
    if report_path.exists():
        raise FileExistsError('Report path already exists: '+str(report_path))
    assert importlib.metadata.version('mcp') == '2.3.0'
    config = json.loads(invoke(['docker','image','inspect',image]))[0]
    assert config['Architecture']=='amd64' and config['Os']=='linux'
    assert config['Config']['User']=='65532:65532' and config['Config']['WorkingDir']=='/opt/h0'
    assert not config['Config'].get('ExposedPorts')
    assert invoke(RUN+['--entrypoint','/usr/bin/id',image,'-u']).strip()=='65532'
    probe = '''import hashlib,importlib.metadata,json,platform,sys
from pathlib import Path
import os
root=Path('/opt/h0')
status=dict(line.split(':',1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
files={str(p.relative_to(root)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((root/'std').rglob('*')) if p.is_file()}
print(json.dumps({'python':sys.version,'machine':platform.machine(),'uid':os.getuid(),
 'seed_sha256':hashlib.sha256((root/'bootstrap/seed/h0-linux-x64').read_bytes()).hexdigest(),
 'helper_sha256':hashlib.sha256(Path('/opt/h0-mcp/mcp-compiler.py').read_bytes()).hexdigest(),
 'root_readonly':bool(os.statvfs('/').f_flag & os.ST_RDONLY),'cap_eff':status['CapEff'].strip(),
 'no_new_privileges':status['NoNewPrivs'].strip(),'network_interfaces':sorted(os.listdir('/sys/class/net')),
 'stdlib_files':files,'dependencies':{d.metadata['Name'].lower().replace('_','-'):d.version for d in importlib.metadata.distributions()}}))
'''
    payload = json.loads(invoke(RUN+['--entrypoint','/usr/local/bin/python',image,'-B','-c',probe]))
    assert payload['seed_sha256']==SEED_SHA and payload['uid']==65532
    assert payload['root_readonly'] and int(payload['cap_eff'],16)==0
    assert payload['no_new_privileges']=='1' and payload['network_interfaces']==['lo']
    revision = invoke(['git','-C',str(ROOT),'rev-parse','HEAD']).strip()
    assert config['Config']['Labels']['org.opencontainers.image.revision']==revision
    assert config['Config']['Labels']['io.h0.compiler-mcp.helper-sha256']==payload['helper_sha256']
    assert payload['helper_sha256']==hashlib.sha256((ROOT/'mcp-compiler.py').read_bytes()).hexdigest()
    expected_std = {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted((ROOT/'std').rglob('*')) if p.is_file()}
    assert payload['stdlib_files']==expected_std
    lock = ROOT/'.github/container/compiler-mcp/requirements.lock'
    expected_packages = {}
    for line in lock.read_text(encoding='utf-8').splitlines():
        if not line or line.startswith('#'):
            continue
        name,version = line.split()[0].split('==')
        expected_packages[name.split('[',1)[0]]=version
    for name,version in expected_packages.items():
        assert payload['dependencies'][name]==version,(name,payload['dependencies'].get(name),version)
    sessions = []
    for repetition in range(2):
        for mode in ('legacy','auto'):
            params = StdioServerParameters(command='docker',args=RUN[1:]+[image])
            with (ROOT/('compiler-mcp-'+mode+'-'+str(repetition)+'-'+nonce+'.stderr')).open('x',encoding='utf-8') as log:
                async with Client(stdio_client(params,errlog=log),mode=mode,cache=None,
                                  read_timeout_seconds=30) as client:
                    listing = await client.list_tools()
                    assert [x.name for x in listing.tools]==['h0_check_source', 'h0_replace_and_check']
                    assert listing.tools[0].annotations.read_only_hint is True
                    assert listing.tools[0].output_schema
                    assert 'diagnostic_info' in listing.tools[0].output_schema['properties']
                    assert listing.tools[0].output_schema['properties']['diagnostic_truncated']['type']=='boolean'
                    assert client.server_info.name=='h0-compiler-check' and client.server_info.version=='0.3.0'
                    calls = []
                    recoveries = []

                    async def recover():
                        result = await client.call_tool('h0_check_source',{'source':'0 .42\n'})
                        assert not result.is_error and result.structured_content['valid'] is True
                        assert result.structured_content['diagnostic_info'] is None
                        assert result.structured_content['diagnostic_truncated'] is False
                        recoveries.append(result.structured_content)

                    for target in ('windows','linux','rv64'):
                        result = await client.call_tool('h0_check_source',{'source':'0 .42\n','target':target})
                        assert not result.is_error and result.structured_content['valid'] is True
                        assert result.structured_content['target']==target
                        assert result.structured_content['compiler_sha256']==SEED_SHA
                        assert result.structured_content['check_only'] is True
                        assert result.structured_content['diagnostic_info'] is None
                        assert result.structured_content['diagnostic_truncated'] is False
                        calls.append({'case':'valid-'+target,'result':result.structured_content})
                    rejected = [('E102','0 ???\n','E102',1,1,3),
                                ('E103','0 :missing\n','E103',1,1,3),
                                ('E101-header','not a header\n','E101',None,1,1),
                                ('E101-empty','','E101',None,None,None),
                                ('unicode-location','# 한글 comment\n\n0 :missing\n','E103',1,3,3),
                                ('unicode-column','0 a\\b"😀" :missing\n','E103',1,1,10),
                                ('second-section','0 .42\n1bad ???\n','E102',2,2,6)]
                    for case,source,diagnostic,section,line,column in rejected:
                        result = await client.call_tool('h0_check_source',{'source':source})
                        assert not result.is_error and result.structured_content['valid'] is False
                        assert diagnostic in result.structured_content['diagnostic']
                        info=result.structured_content['diagnostic_info']
                        assert (info['code'],info['section'],info['line'],info['column'])==(diagnostic,section,line,column)
                        assert info['message'] in result.structured_content['diagnostic']
                        assert '[hint: '+info['hint']+']' in result.structured_content['diagnostic']
                        assert result.structured_content['diagnostic_truncated'] is False
                        calls.append({'case':case,'result':result.structured_content})
                        await recover()
                    for arguments in [{'source':'0 .42\n','target':'macos'},{'source':False},{'source':'한'*22000}]:
                        result = await client.call_tool('h0_check_source',arguments)
                        assert result.is_error
                        calls.append({'case':'invalid-arguments','is_error':True})
                        await recover()
                    result = await client.call_tool('h0_check_source',{'source':'>+5\n0 .42\n'})
                    assert not result.is_error and result.structured_content['valid'] is True
                    calls.append({'case':'standard-import','result':result.structured_content})
                    await recover()
                    edit_cases = [
                        ('repair-label','0 .0\n2sat_pair c:bounded_ad\tab c\n2bounded_add c+ab ?<ca.18446744073709551615 c\n',':bounded_ad\t',':bounded_add\t',True),
                        ('repair-register','0 .0\n2max_pair ?<ab.b c\n','?<ab.b c','?<ab.b a',True),
                        ('repair-entry','0entry .0\n2min_pair ?<ab.a b\n','0entry','0',True),
                        ('unicode-crlf','# 한글 😀\r\n0 .42\r\n','.42','.0',True),
                        ('rejected-candidate','0 .42\n','.42','???',False)]
                    for case,source,old,new,valid in edit_cases:
                        base=hashlib.sha256(source.encode('utf-8')).hexdigest()
                        result=await client.call_tool('h0_replace_and_check',{'source':source,
                            'expected_source_sha256':base,'old':old,'new':new})
                        assert not result.is_error
                        value=result.structured_content
                        expected=source.replace(old,new,1)
                        assert value['source']==expected and value['base_source_sha256']==base
                        assert value['source_sha256']==hashlib.sha256(expected.encode('utf-8')).hexdigest()
                        assert value['check']['source_sha256']==value['source_sha256']
                        assert value['check']['valid'] is valid and value['check']['check_only'] is True
                        calls.append({'case':case,'tool':'h0_replace_and_check','result':value})
                        await recover()
                    source='0 .42\n'
                    base=hashlib.sha256(source.encode()).hexdigest()
                    arguments={'source':source,'expected_source_sha256':base,'old':'.42','new':'.0'}
                    for case,change in [('stale-hash',{'expected_source_sha256':'0'*64}),
                                        ('ambiguous',{'source':'0 .0\n','expected_source_sha256':hashlib.sha256(b'0 .0\n').hexdigest(),'old':'0'}),
                                        ('missing',{'old':'missing'}),('no-op',{'new':'.42'}),
                                        ('utf8-limit',{'new':'한'*22000}),('empty-match',{'old':''})]:
                        result=await client.call_tool('h0_replace_and_check',arguments|change)
                        assert result.is_error
                        calls.append({'case':case,'tool':'h0_replace_and_check','is_error':True})
                        await recover()
                    sessions.append({'repetition':repetition,'mode':mode,'protocol_version':client.protocol_version,
                                     'calls':calls,'recoveries':recoveries})
    count = sum(len(x['calls'])+len(x['recoveries']) for x in sessions)
    assert count==188
    report = {'image':image,'image_id':config['Id'],'image_labels':config['Config']['Labels'],
              'runtime_args':RUN[1:],'payload':payload,'host_python':sys.version,
              'host_sdk':importlib.metadata.version('mcp'),'source_revision':revision,
              'lock_sha256':hashlib.sha256(lock.read_bytes()).hexdigest(),'locked_packages':expected_packages,
              'sessions':sessions,'tool_calls':count,'model_calls':0,
              'scope':'Linux amd64 Docker/SDK/compiler checks; not model-task accuracy or program behavior proof.'}
    with report_path.open('x',encoding='utf-8') as handle:
        json.dump(report,handle,ensure_ascii=False,indent=2)
    print('H0_COMPILER_MCP_CONTAINER_VERIFIED '+json.dumps({'image_id':config['Id'],'tool_calls':count,
          'uid':payload['uid'],'locked_packages':len(expected_packages),'stdlib_files':len(expected_std),
          'protocols':sorted({x['protocol_version'] for x in sessions}),'report':str(report_path)}),flush=True)


if __name__ == '__main__':
    asyncio.run(main())
