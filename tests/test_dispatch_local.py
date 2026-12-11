"""Run the Mac-only dispatcher with fake HOME/gh/sleep, never production ntfy."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path.home()/'rss-news-dispatch/dispatch.sh'
pytestmark = pytest.mark.skipif(not SCRIPT.exists() or os.name == 'nt', reason='Mac local dispatcher is outside the repo')


def dispatcher(tmp_path, *, active='old', success=False, token_mode=None):
    bindir = tmp_path/'bin'; bindir.mkdir(exist_ok=True)
    home = tmp_path/'home'; home.mkdir(exist_ok=True)
    state = home/'rss-news-state'; state.mkdir(exist_ok=True)
    if token_mode is not None:
        token = state/'gh_token'; token.write_text('dummy-fixture-token', encoding='utf-8'); token.chmod(token_mode)
    (bindir/'sleep').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    (bindir/'gh').write_text('#!'+sys.executable+'\n'+'''import json,os,sys
from datetime import datetime,timedelta,timezone
from pathlib import Path
args=sys.argv[1:]
if args[:2]==['workflow','run']:
    Path(os.environ['ATTEMPT']).touch();sys.exit(0)
if '--status' in args:
    st=args[args.index('--status')+1]
    if st!='queued': print('[]');sys.exit(0)
    old=(datetime.now(timezone.utc)-timedelta(hours=20)).isoformat()
    recent=(datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat()
    rows=[dict(databaseId=30082,createdAt=old)]
    if os.environ['ACTIVE']=='recent': rows.append(dict(databaseId=30083,createdAt=recent))
    print(json.dumps(rows));sys.exit(0)
print('2' if os.environ['SUCCESS']=='1' and Path(os.environ['ATTEMPT']).exists() else '1')
''', encoding='utf-8')
    for path in bindir.iterdir(): path.chmod(0o755)
    env = dict(os.environ, HOME=str(home), RSS_NEWS_DISPATCH_PATH=str(bindir)+os.pathsep+os.environ['PATH'],
               RSS_NEWS_DISPATCH_PYTHON=sys.executable, ATTEMPT=str(tmp_path/'attempt'), ACTIVE=active,
               SUCCESS='1' if success else '0', GH_TOKEN='', NTFY_TOKEN='')
    result = subprocess.run(['bash', str(SCRIPT), 'fast-watch.yml'], env=env, capture_output=True, text=True)
    log = (home/'rss-news-dispatch/logs/dispatch-fast-watch.log').read_text(encoding='utf-8')
    return result, log, state


def test_old_queue_does_not_block_verified_dispatch(tmp_path):
    result, log, state = dispatcher(tmp_path, success=True)
    assert result.returncode == 0
    assert 'ignoring old queued run 30082' in log and 'new run 2' in log
    assert (state/'.dispatch-outcome-fast-watch').read_text(encoding='utf-8').strip() == 'ok'


def test_recent_run_after_old_entry_still_blocks_duplicate(tmp_path):
    result, log, _ = dispatcher(tmp_path, active='recent')
    assert result.returncode == 0 and 'recent run' in log
    assert not (tmp_path/'attempt').exists()


def test_three_failures_leave_loud_pending_alert_when_channel_unconfigured(tmp_path):
    for _ in range(3): result, log, state = dispatcher(tmp_path)
    assert result.returncode != 0 and 'CRITICAL: DISPATCH FAILED 3' in log
    assert json.loads((state/'.dispatch-alert-fast-watch.json').read_text(encoding='utf-8')) == {'failures':3,'pending':True}
    assert 'ALERT DELIVERY FAILED' in log
    assert 'dummy-fixture-token' not in log


def test_token_permissions_warn_without_disclosing_value(tmp_path):
    _, log, _ = dispatcher(tmp_path, token_mode=0o644, success=True)
    assert 'expected 600' in log and 'dummy-fixture-token' not in log


def test_success_resets_streak_without_suppressing_future_failure_alert(tmp_path):
    result, _, _ = dispatcher(tmp_path, success=True)
    assert result.returncode == 0
    (tmp_path/'attempt').unlink()
    for _ in range(3): result, log, state = dispatcher(tmp_path)
    assert result.returncode != 0 and 'DISPATCH FAILED 3' in log
    assert json.loads((state/'.dispatch-alert-fast-watch.json').read_text(encoding='utf-8'))['pending']
