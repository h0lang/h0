"""Real MCP Python SDK stdio replay in legacy and auto modes. No model/API."""
import asyncio
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import secrets
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(os.environ.get('H0_TEST_OUTPUT_DIR', str(ROOT))).resolve(strict=True)
HELPER = Path(os.environ.get('H0_MCP_COMPILER_HELPER',str(ROOT/'mcp-compiler.py'))).resolve(strict=True)
ROOT = Path(os.environ.get('H0_TEST_TOOLCHAIN_ROOT',str(ROOT))).resolve(strict=True)
SEED = Path(os.environ.get('H0_TEST_NATIVE_SEED',str(ROOT/'bootstrap/seed'/
            ('h0-windows-x64.exe' if os.name == 'nt' else 'h0-linux-x64')))).resolve(strict=True)


async def main():
    digest = hashlib.sha256(SEED.read_bytes()).hexdigest()
    results = []
    run_label = secrets.token_hex(6)
    path = Path(os.environ.get('H0_MCP_SDK_REPORT',str(OUT/('mcp-compiler-sdk-'+run_label+'-verification.json'))))
    if path.exists():
        raise FileExistsError('Explicit SDK report path already exists: '+str(path))
    for mode in ('legacy','auto'):
        params = StdioServerParameters(command=sys.executable,
                 args=['-B',str(HELPER),'--compiler',str(SEED),'--toolchain-root',str(ROOT),
                       '--compiler-sha256',digest],
                 env={'TEMP':str(OUT),'TMP':str(OUT),'TMPDIR':str(OUT),
                      'PYTHONDONTWRITEBYTECODE':'1','PYTHONUTF8':'1'},cwd=str(ROOT))
        log_path = OUT/('mcp-compiler-'+mode+'-'+run_label+'.stderr')
        with log_path.open('x',encoding='utf-8') as log:
            async with Client(stdio_client(params,errlog=log),mode=mode,cache=None,
                              read_timeout_seconds=30) as client:
                listing = await client.list_tools()
                assert [tool.name for tool in listing.tools] == ['h0_check_source', 'h0_replace_and_check']
                tool = listing.tools[0]
                assert 'source' in tool.input_schema['properties'] and tool.output_schema
                assert client.server_info.name == 'h0-compiler-check'
                assert client.server_info.version == '0.3.0'
                assert 'diagnostic_info' in tool.output_schema['properties']
                assert tool.output_schema['properties']['diagnostic_truncated']['type'] == 'boolean'
                assert tool.annotations.read_only_hint is True
                calls = []
                recoveries = []

                async def recover():
                    # Modern MCP has no ping; recheck real source in either era.
                    result = await client.call_tool('h0_check_source',{'source':'0 .42\n'})
                    assert not result.is_error and result.structured_content['valid'] is True
                    assert result.structured_content['diagnostic_info'] is None
                    assert result.structured_content['diagnostic_truncated'] is False
                    recoveries.append(result.structured_content)
                for target in ('windows','linux','rv64'):
                    result = await client.call_tool('h0_check_source',{'source':'0 .42\n','target':target})
                    assert not result.is_error and result.structured_content['valid'] is True
                    assert result.structured_content['compiler_sha256'] == digest
                    assert result.structured_content['target'] == target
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
                    info = result.structured_content['diagnostic_info']
                    assert (info['code'],info['section'],info['line'],info['column']) == (diagnostic,section,line,column)
                    assert info['message'] in result.structured_content['diagnostic']
                    assert '[hint: '+info['hint']+']' in result.structured_content['diagnostic']
                    assert result.structured_content['diagnostic_truncated'] is False
                    calls.append({'case':case,'result':result.structured_content})
                    await recover()
                for arguments in [{'source':'0 .42\n','target':'macos'},
                                  {'source':False},{'source':'한'*22000}]:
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
                results.append({'mode':mode,'protocol_version':client.protocol_version,
                                'server_info':client.server_info.model_dump(by_alias=True,exclude_none=True),
                                'tool':tool.model_dump(by_alias=True,exclude_none=True),'calls':calls,
                                'recovery_checks':recoveries,'stderr_log':str(log_path)})
    report = {'mcp_sdk':importlib.metadata.version('mcp'),'python':sys.version,
              'compiler_sha256':digest,'helper_sha256':hashlib.sha256(HELPER.read_bytes()).hexdigest(),
              'sessions':results,'model_calls':0,'new_directories_created':False}
    with path.open('x',encoding='utf-8') as handle:
        json.dump(report,handle,ensure_ascii=False,indent=2)
    print(json.dumps({'mcp_sdk':report['mcp_sdk'],'sessions':len(results),
                      'protocols':[x['protocol_version'] for x in results],
                      'tool_calls':sum(len(x['calls'])+len(x['recovery_checks']) for x in results),
                      'report_path':str(path),'model_calls':0}),flush=True)


if __name__ == '__main__':
    asyncio.run(main())
