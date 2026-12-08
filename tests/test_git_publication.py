"""Execute the actual publisher shell with offline command mocks."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _publisher(tmp_path, failure=''):
    source = (ROOT / '.github/workflows/update.yml').read_text(encoding='utf-8')
    section = source.split('- name: Commit & push if changed', 1)[1].split('\n      - name:', 1)[0]
    script = section.split('        run: |\n', 1)[1]
    script = '\n'.join(line[10:] for line in script.splitlines())
    bindir = tmp_path / 'bin'; bindir.mkdir()
    record = tmp_path / 'calls.jsonl'
    checkout = tmp_path / 'checkout with space'
    checkout.mkdir()
    # The ported step resolves its own checkout with `pwd -P` instead of
    # asking cygpath to translate a path, so the trusted identity is the
    # physical directory the script actually runs in.
    selected = str(checkout.resolve())
    mock = '''import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name; args=sys.argv[1:]
with open(os.environ['CALLS'],'a',encoding='utf-8') as f:f.write(json.dumps([name,args])+'\\n')
if name=='cygpath': print(os.environ['SELECTED']);sys.exit(0)
if name=='sleep':sys.exit(0)
if name=='python':sys.exit(1 if os.environ['FAIL']=='source' else 0)
while args and args[0]=='-c':args=args[2:]
cmd=args[0]
fail=os.environ['FAIL']
if cmd=='rev-parse':
    state=Path(os.environ['HEAD_STATE'])
    print((state.read_text(encoding='utf-8') if state.exists() else 'a'*40) if args[-1]=='HEAD' else os.environ['SELECTED'])
if cmd=='diff':
    if '--cached' not in args:sys.exit(0 if fail!='diff' else 128)
    count=sum('--cached' in json.loads(line)[1] for line in Path(os.environ['CALLS']).read_text(encoding='utf-8').splitlines())
    sys.exit(128 if fail=='diff' else 0 if fail=='no-change' or (fail=='resync-no-change' and count>1) else 1)
if cmd=='reset' and fail=='reset':sys.exit(128)
if cmd=='reset':Path(os.environ['HEAD_STATE']).write_text('d'*40,encoding='utf-8')
if cmd=='commit':
    count=sum('commit' in json.loads(line)[1] for line in Path(os.environ['CALLS']).read_text(encoding='utf-8').splitlines())
    Path(os.environ['HEAD_STATE']).write_text(('b' if count==1 else 'c')*40,encoding='utf-8')
if cmd=='add' and fail=='stage':sys.exit(128)
if cmd=='push' and fail=='push':sys.exit(1)
'''
    for name in ['git','cygpath','python','sleep']:
        path = bindir / name
        path.write_text('#!' + sys.executable + '\n' + mock, encoding='utf-8'); path.chmod(0o755)
    env = dict(os.environ, PATH=str(bindir)+os.pathsep+os.environ['PATH'], CALLS=str(record), SELECTED=selected, FAIL=failure,
               HEAD_STATE=str(tmp_path / 'head-state.txt'), GITHUB_OUTPUT=str(tmp_path / 'publication-output.txt'))
    result = subprocess.run(['bash','-c',script],cwd=checkout,env=env,capture_output=True,text=True)
    calls = [json.loads(line) for line in record.read_text(encoding='utf-8').splitlines()]
    return result, calls, selected


def _commands(calls):
    result=[]
    for name,args in calls:
        if name!='git':continue
        rest=args[:]
        while rest and rest[0]=='-c':rest=rest[2:]
        result.append(rest[0])
    return result


@pytest.mark.skipif(os.name=='nt', reason='Publisher uses Git Bash; shell mocks run in hosted POSIX CI')
def test_publisher_trust_scope_identity_and_order(tmp_path):
    result,calls,selected = _publisher(tmp_path)
    assert result.returncode==0,result.stderr
    git_calls=[args for name,args in calls if name=='git']
    assert all(args[:4]==['-c','safe.directory=','-c','safe.directory='+selected] for args in git_calls)
    commands=_commands(calls)
    assert 'config' not in commands and 'push' in commands
    assert all('--force' not in args and '-f' not in args for args in git_calls)
    for args in git_calls:
        if 'commit' in args:
            assert 'user.name=github-actions[bot]' in args
            assert 'user.email=github-actions[bot]@users.noreply.github.com' in args
    guard=next(i for i,(name,args) in enumerate(calls) if name=='python')
    reset=next(i for i,(name,args) in enumerate(calls) if 'reset' in args)
    assert guard<reset


@pytest.mark.skipif(os.name=='nt', reason='Hosted POSIX shell mocks')
@pytest.mark.parametrize('failure',['diff','reset','stage','source'])
def test_publisher_errors_cannot_report_success_or_push(tmp_path,failure):
    result,calls,_=_publisher(tmp_path,failure)
    assert result.returncode!=0
    assert 'push' not in _commands(calls)
    if failure=='source':assert 'reset' not in _commands(calls)


@pytest.mark.skipif(os.name=='nt', reason='Hosted POSIX shell mocks')
def test_publisher_push_retries_are_bounded_without_force(tmp_path):
    result,calls,_=_publisher(tmp_path,'push')
    assert result.returncode!=0
    assert _commands(calls).count('push')==3
    assert not (tmp_path / 'publication-output.txt').exists()


@pytest.mark.skipif(os.name=='nt', reason='Hosted POSIX shell mocks')
@pytest.mark.parametrize('path',['','no-change','resync-no-change'])
def test_successful_publisher_records_actual_revision_for_live_check(tmp_path,path):
    result,calls,_ = _publisher(tmp_path,path)
    assert result.returncode==0,result.stderr
    final_head = {'': 'c', 'no-change': 'a', 'resync-no-change': 'd'}[path] * 40
    assert (tmp_path / 'publication-output.txt').read_text(encoding='utf-8') == 'revision=' + final_head + '\n'
    if path:
        assert 'push' not in _commands(calls)
