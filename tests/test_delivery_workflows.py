"""Execute guardian's actual shell with local mocks: no network or notifications."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _guardian(tmp_path, *, stale, response, initial=None, dispatch_ok=True,
              now='2026-10-10T12:00:00Z', last_commit=None, raw=False):
    workflow = (ROOT / '.github/workflows/guardian.yml').read_text(encoding="utf-8")
    script = workflow.split('        run: |\n', 1)[1].split('\n      - name:', 1)[0]
    script = '\n'.join(line[10:] for line in script.splitlines())
    bindir = tmp_path / 'bin'
    bindir.mkdir(exist_ok=True)
    # Guardian runs on Ubuntu with GNU date. Mock its clock as well as its
    # network tools so delivery transitions also run deterministically on macOS.
    if last_commit is None:
        last_commit = '2026-10-10T10:00:00Z' if stale else '2026-10-10T11:59:00Z'
    (bindir / 'gh').write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$MOCK_GH_LOG"\n'
                               'if [ "$1" = api ]; then printf "%s\\n" "' + last_commit + '"; else [ "$DISPATCH_OK" = 1 ]; fi\n')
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
    env = dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'], NTFY_TOKEN='mock', NTFY_URL='https://ntfy.invalid', NTFY_TOPIC='news-rss', GITHUB_REPOSITORY='mock/repo', STALE_MIN='75', STALE_MIN_NIGHT='150', WEDGE_MIN='40', REALERT_SEC='21600', DISPATCH_OK='1' if dispatch_ok else '0', MOCK_CURL_ARGS=str(tmp_path/'curl-args.txt'), MOCK_GH_LOG=str(tmp_path/'gh-calls.txt'))
    result = subprocess.run(['bash', '-c', script], cwd=tmp_path, env=env, check=not raw, capture_output=True, text=True)
    if raw:
        return result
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
    source = _failure_step()
    assert source.index('response=$(curl -s --connect-timeout 10 --max-time 30 -X POST "$NTFY_URL"') < source.index("*'\"id\":\"'*)") < source.index("printf 'failure\\n' > \"$status_file\"")
    assert source.count("printf 'failure\\n' > \"$status_file\"") == 1


def _failure_step():
    workflow = (ROOT / '.github/workflows/update.yml').read_text(encoding='utf-8')
    step = workflow.split('      - name: Notify ntfy on failure\n', 1)[1].split('\n      - name:', 1)[0]
    script = step.split('        run: |\n', 1)[1]
    return '\n'.join(line[10:] for line in script.splitlines())


def _notify_without_python(tmp_path, *, ref='main', response='{"id":"m1","event":"message"}', prior=None):
    """Run the real failure step with python trapped on PATH (a run that died
    before "Pin Python interpreter" has none under launchd's narrow PATH)."""
    bindir = tmp_path / 'bin'
    bindir.mkdir(exist_ok=True)
    trap = '#!/bin/sh\necho called >> "$MOCK_PY_LOG"\nexit 127\n'
    (bindir / 'python').write_text(trap)
    (bindir / 'python3').write_text(trap)
    (bindir / 'curl').write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$MOCK_CURL_ARGS"\nprintf "%s" "$MOCK_RESPONSE"\n')
    for name in ('python', 'python3', 'curl'):
        (bindir / name).chmod(0o755)
    state_dir = tmp_path / 'home' / 'rss-news-state'
    if prior is not None:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / 'rss_news_build_status.txt').write_text(prior + '\n')
    env = dict(PATH=str(bindir) + os.pathsep + os.environ['PATH'], HOME=str(tmp_path / 'home'), NTFY_URL='https://ntfy.invalid',
               NTFY_TOKEN='mock', NTFY_TOPIC='news-rss', GITHUB_REPOSITORY='mock/repo',
               GITHUB_RUN_ID='99', GITHUB_RUN_NUMBER='7', GITHUB_REF_NAME=ref,
               MOCK_CURL_ARGS=str(tmp_path / 'curl-args.txt'), MOCK_RESPONSE=response,
               MOCK_PY_LOG=str(tmp_path / 'python-called.txt'))
    # GitHub's default step shell: bash -e -o pipefail.
    result = subprocess.run([shutil.which('bash'), '-eo', 'pipefail', '-c', _failure_step()],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / 'python-called.txt').exists(), 'the failure alert must not need python'
    return state_dir


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell')
@pytest.mark.parametrize('ref,shown', [('main', 'main'), ('feat"x y\\z', 'feat_x_y_z')])
def test_failure_alert_goes_out_without_python(tmp_path, ref, shown):
    state_dir = _notify_without_python(tmp_path, ref=ref)
    args = (tmp_path / 'curl-args.txt').read_text(encoding='utf-8').splitlines()
    assert '--max-time' in args and '--connect-timeout' in args
    assert json.loads(args[args.index('-d') + 1]) == {
        'topic': 'news-rss', 'title': 'rss-news build failed', 'priority': 4,
        'message': f'\u274c rss-news build failed\nrun #7 on {shown}\nhttps://github.com/mock/repo/actions/runs/99'}
    assert (state_dir / 'rss_news_build_status.txt').read_text(encoding='utf-8') == 'failure\n'
    assert not (state_dir / 'rss_news_build_status.txt.pending').exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell')
def test_failure_alert_rejected_by_ntfy_stays_pending(tmp_path):
    state_dir = _notify_without_python(tmp_path, response='{"code":40101,"http":401,"error":"unauthorized"}')
    assert not (state_dir / 'rss_news_build_status.txt').exists()
    assert (state_dir / 'rss_news_build_status.txt.pending').exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell')
def test_failure_alert_only_on_the_green_to_red_transition(tmp_path):
    _notify_without_python(tmp_path, prior='failure')
    assert not (tmp_path / 'curl-args.txt').exists()


def test_every_workflow_curl_has_a_time_limit():
    # A hung ntfy request must not eat the job (audit 2026-12-14).
    for path in sorted((ROOT / '.github/workflows').glob('*.yml')):
        for line in path.read_text(encoding='utf-8').splitlines():
            if 'curl ' in line and not line.strip().startswith('#'):
                assert '--max-time' in line, f'{path.name}: {line.strip()}'


@pytest.mark.parametrize('base_url,expected', [
    ('', ('api.openai.com', 443)),
    ('https://api.example.com/v1', ('api.example.com', 443)),
    ('http://proxy.lan/v1', ('proxy.lan', 80)),
    ('http://proxy.lan:8080/v1', ('proxy.lan', 8080)),
])
def test_preflight_probes_the_port_the_scheme_implies(monkeypatch, base_url, expected):
    workflow = (ROOT / '.github/workflows/update.yml').read_text(encoding='utf-8')
    line = next(l for l in workflow.splitlines() if 'socket.create_connection' in l)
    code = line.strip().split('python -c "', 1)[1].rsplit('"', 1)[0]
    probed = []

    class _Sock:
        def close(self):
            pass

    monkeypatch.setattr(socket, 'create_connection', lambda addr, timeout: probed.append(addr) or _Sock())
    monkeypatch.setenv('OPENAI_BASE_URL', base_url)
    exec(code, {})
    assert probed == [expected]


@pytest.mark.skipif(os.name == 'nt', reason='Hosted POSIX shell mocks')
def test_guardian_dispatch_failure_does_not_claim_success(tmp_path):
    _guardian(tmp_path, stale=True, response='{"id":"mock-message"}', dispatch_ok=False)
    alert = (tmp_path / 'curl-args.txt').read_text(encoding='utf-8')
    assert '補 dispatch 失敗' in alert
    assert '已補 dispatch' not in alert


def test_heartbeat_acknowledgement_precedes_sent_state():
    source = (ROOT / '.github/workflows/update.yml').read_text(encoding='utf-8')
    heartbeat = source.split('- name: Daily heartbeat',1)[1].split('- name:',1)[0]
    assert heartbeat.index('response=$(curl -s --connect-timeout 10 --max-time 30 -X POST "$NTFY_URL"') < heartbeat.index('json.load(sys.stdin).get("id")') < heartbeat.index("printf '%s\\n' \"$today\" > \"$heartbeat_file\"")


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


@pytest.mark.skipif(os.name == 'nt', reason='Hosted POSIX shell mocks')
@pytest.mark.parametrize('answer', ['', 'null', 'not-a-date'])
def test_guardian_unreadable_commit_time_is_red_not_stale(tmp_path, answer):
    # GNU `date -d ""` is today's midnight: an empty API answer used to read
    # as a many-hour outage, alert 斷更 and dispatch a build (audit 2026-12-14).
    initial = dict(status='ok', delivered_status='ok', pending_delivery=False, last_alert=0)
    result = _guardian(tmp_path, stale=False, response='{"id":"mock-message"}', initial=initial,
                       last_commit=answer, raw=True)
    assert result.returncode == 1
    assert '::error::cannot read the last data commit time' in result.stdout
    assert json.loads((tmp_path / 'state.json').read_text(encoding='utf-8')) == initial
    assert not (tmp_path / 'curl-args.txt').exists()
    assert 'workflow run' not in (tmp_path / 'gh-calls.txt').read_text(encoding='utf-8')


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
