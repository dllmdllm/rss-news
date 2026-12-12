"""Execute guardian's actual shell with local mocks: no network or notifications."""
import json
import os
from pathlib import Path
import subprocess
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _guardian(tmp_path, *, stale, response, initial=None, dispatch_ok=True,
              now='2026-10-10T12:00:00Z', last_commit=None):
    workflow = (ROOT / '.github/workflows/guardian.yml').read_text(encoding="utf-8")
    script = workflow.split('        run: |\n', 1)[1].split('\n      - name:', 1)[0]
    script = '\n'.join(line[10:] for line in script.splitlines())
    bindir = tmp_path / 'bin'
    bindir.mkdir(exist_ok=True)
    # Guardian runs on Ubuntu with GNU date. Mock its clock as well as its
    # network tools so delivery transitions also run deterministically on macOS.
    last_commit = last_commit or ('2026-10-10T10:00:00Z' if stale else '2026-10-10T11:59:00Z')
    (bindir / 'gh').write_text('#!/bin/bash\nif [ "$1" = api ]; then printf "%s\\n" "' + last_commit + '"; else [ "$DISPATCH_OK" = 1 ]; fi\n')
    (bindir / 'date').write_text('#!' + sys.executable + '\n'
        'import sys\nfrom datetime import datetime, timezone\n'
        'args = sys.argv[1:]\n'
        'value = args[args.index("-d") + 1] if "-d" in args else "' + now + '"\n'
        'dt = datetime.fromtimestamp(int(value[1:]), timezone.utc) if value.startswith("@") else datetime.fromisoformat(value.replace("Z", "+00:00"))\n'
        'print(int(dt.timestamp()) if args[-1] == "+%s" else dt.strftime(args[-1][1:]))\n')
    (bindir / 'curl').write_text('#!/bin/bash\nprintf \'%s\\n\' "$@" > "$MOCK_CURL_ARGS"\nprintf \'%s\' \' ' + response + '\'\n')
    for item in bindir.iterdir():
        item.chmod(0o755)
    if initial is not None:
        (tmp_path / 'state.json').write_text(json.dumps(initial))
    env = dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'], NTFY_TOKEN='mock', NTFY_URL='https://ntfy.invalid', NTFY_TOPIC='news-rss', GITHUB_REPOSITORY='mock/repo', STALE_MIN='75', STALE_MIN_NIGHT='150', WEDGE_MIN='40', REALERT_SEC='21600', DISPATCH_OK='1' if dispatch_ok else '0', MOCK_CURL_ARGS=str(tmp_path/'curl-args.txt'))
    subprocess.run(['bash', '-c', script], cwd=tmp_path, env=env, check=True, capture_output=True)
    return json.loads((tmp_path / 'state.json').read_text(encoding="utf-8"))


@pytest.mark.skipif(os.name == "nt", reason="Guardian runs on Ubuntu; POSIX shell mocks are exercised by hosted CI")
def test_guardian_failed_alert_retries_until_acknowledged(tmp_path):
    failed = _guardian(tmp_path, stale=True, response='{}')
    assert failed == dict(status='stale', delivered_status='ok', pending_delivery=True, last_alert=0)
    success = _guardian(tmp_path, stale=True, response='{"id":"mock-message"}')
    assert success['delivered_status'] == 'stale'
    assert success['last_alert'] > 0
    assert not success['pending_delivery']


@pytest.mark.skipif(os.name == "nt", reason="Guardian runs on Ubuntu; POSIX shell mocks are exercised by hosted CI")
def test_guardian_failed_recovery_retries(tmp_path):
    initial = dict(status='stale', delivered_status='stale', last_alert=123)
    failed = _guardian(tmp_path, stale=False, response='{}', initial=initial)
    assert failed['status'] == 'ok' and failed['delivered_status'] == 'stale'
    assert failed['pending_delivery']
    recovered = _guardian(tmp_path, stale=False, response='{"id":"mock-message"}')
    assert recovered['delivered_status'] == 'ok'


def test_update_failure_state_written_only_after_api_ack():
    # The step is asserted as shell text: its ordering contract lives in the
    # script itself (API call -> ack check -> acknowledged state write).
    source = (ROOT / '.github/workflows/update.yml').read_text(encoding="utf-8").split('- name: Notify ntfy on failure', 1)[1]
    assert source.index('response=$(curl -s -X POST "$NTFY_URL"') < source.index('json.load(sys.stdin).get("id")') < source.index("printf 'failure\\n' > \"$status_file\"")
    assert source.count("printf 'failure\\n' > \"$status_file\"") == 1


@pytest.mark.skipif(os.name == 'nt', reason='Hosted POSIX shell mocks')
def test_guardian_dispatch_failure_does_not_claim_success(tmp_path):
    _guardian(tmp_path, stale=True, response='{"id":"mock-message"}', dispatch_ok=False)
    alert = (tmp_path / 'curl-args.txt').read_text(encoding='utf-8')
    assert '補 dispatch 失敗' in alert
    assert '已補 dispatch' not in alert


def test_heartbeat_acknowledgement_precedes_sent_state():
    source = (ROOT / '.github/workflows/update.yml').read_text(encoding='utf-8')
    heartbeat = source.split('- name: Daily heartbeat',1)[1].split('- name:',1)[0]
    assert heartbeat.index('response=$(curl -s -X POST "$NTFY_URL"') < heartbeat.index('json.load(sys.stdin).get("id")') < heartbeat.index("printf '%s\\n' \"$today\" > \"$heartbeat_file\"")


@pytest.mark.skipif(os.name == 'nt', reason='Hosted POSIX shell mocks')
@pytest.mark.parametrize('now,last_commit,expected', [
    # HKT 02:00: update.yml runs hourly, so an 80-minute gap is normal.
    ('2026-10-10T18:00:00Z', '2026-10-10T16:40:00Z', 'ok'),
    ('2026-10-10T18:00:00Z', '2026-10-10T15:20:00Z', 'stale'),
    # HKT 20:00: the 30-minute day schedule keeps the 75-minute threshold.
    ('2026-10-10T12:00:00Z', '2026-10-10T10:40:00Z', 'stale'),
])
def test_guardian_allows_the_hourly_night_schedule(tmp_path, now, last_commit, expected):
    state = _guardian(tmp_path, stale=expected == 'stale', response='{"id":"mock-message"}',
                      now=now, last_commit=last_commit)
    assert state['status'] == expected


def _site_step():
    workflow = (ROOT / '.github/workflows/update.yml').read_text(encoding='utf-8')
    step = workflow.split('      - name: Publish site branch\n', 1)[1].split('\n      - name:', 1)[0]
    script = step.split('        run: |\n', 1)[1]
    return '\n'.join(line[10:] for line in script.splitlines())


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell')
def test_site_branch_is_one_parentless_snapshot_replaced_each_build(tmp_path):
    remote, work = tmp_path / 'remote.git', tmp_path / 'work'
    _git(tmp_path, 'init', '--bare', '-q', str(remote))
    _git(tmp_path, 'init', '-q', '-b', 'main', str(work))
    for name, text in (('docs/index.html', '<p>site</p>'), ('docs/data/articles.json', '{}'),
                       ('config/watch_keywords.txt', 'k'), ('src/build.py', 'code')):
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding='utf-8')
    _git(work, 'add', '.')
    _git(work, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'one')
    _git(work, 'remote', 'add', 'origin', str(remote))
    script = _site_step()
    for build in (1, 2):
        if build == 2:
            (work / 'docs/data/articles.json').write_text('{"n": 2}', encoding='utf-8')
            _git(work, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', 'two')
        revision = _git(work, 'rev-parse', 'HEAD')
        result = subprocess.run(['bash', '-c', script], cwd=work, capture_output=True, text=True,
                                env=dict(os.environ, REVISION=revision))
        assert result.returncode == 0 and '::warning::' not in result.stdout, result.stdout + result.stderr
        site = _git(remote, 'rev-parse', 'refs/heads/site')
        assert _git(remote, 'rev-list', '--count', site) == '1', 'site must stay a single parentless commit'
        assert _git(remote, 'ls-tree', '--name-only', site) == 'config\ndocs'
        assert _git(remote, 'rev-parse', f'{site}:docs') == _git(work, 'rev-parse', f'{revision}:docs')
    assert _git(remote, 'show', f'{site}:docs/data/articles.json') == '{"n": 2}'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell')
def test_site_branch_failure_only_warns(tmp_path):
    work = tmp_path / 'work'
    _git(tmp_path, 'init', '-q', '-b', 'main', str(work))
    (work / 'README').write_text('x', encoding='utf-8')
    _git(work, 'add', '.')
    _git(work, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'no docs')
    result = subprocess.run(['bash', '-c', _site_step()], cwd=work, capture_output=True, text=True,
                            env=dict(os.environ, REVISION=_git(work, 'rev-parse', 'HEAD')))
    assert result.returncode == 0 and '::warning::site branch: no docs tree' in result.stdout
