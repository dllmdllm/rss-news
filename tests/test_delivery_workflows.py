"""Execute guardian's actual shell with local mocks: no network or notifications."""
import json
import os
from pathlib import Path
import subprocess
import sys
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _guardian(tmp_path, *, stale, response, initial=None, dispatch_ok=True, curl_code=0, wedged=False, cancel_ok=True, fetch_stale=False):
    workflow = (ROOT / '.github/workflows/guardian.yml').read_text(encoding="utf-8")
    script = workflow.split('- name: Inspect, heal, alert', 1)[1].split('        run: |\n', 1)[1].split('\n      - name:', 1)[0]
    script = '\n'.join(line[10:] for line in script.splitlines())
    bindir = tmp_path / 'bin'
    bindir.mkdir(exist_ok=True)
    # Guardian runs on Ubuntu with GNU date. Mock its clock as well as its
    # network tools so delivery transitions also run deterministically on macOS.
    last_commit = '2026-10-10T10:00:00Z' if stale else '2026-10-10T11:59:00Z'
    import base64
    health = base64.b64encode(json.dumps({'steps': {'pipeline_health': {
        'last_successful_fetch_at': '2026-10-10T10:00:00Z' if fetch_stale else last_commit}}}).encode()).decode()
    (bindir / 'gh').write_text('#!/bin/bash\n'
        'if [ "$1" = api ] && [ "${2:-}" = -X ]; then [ "$CANCEL_OK" = 1 ]; exit $?; fi\n'
        'if [ "$1" = api ]; then\n'
        '  if [[ "$2" == *contents* ]]; then echo "' + health + '"; else echo "' + last_commit + '"; fi\n'
        'elif [ "$1 $2" = "run list" ]; then [ "$WEDGED" = 1 ] && echo 123; exit 0;\n'
        'elif [ "$1 $2" = "run cancel" ]; then [ "$CANCEL_OK" = 1 ];\n'
        'else [ "$DISPATCH_OK" = 1 ]; fi\n')
    (bindir / 'date').write_text('#!' + sys.executable + '\n'
        'import sys\nfrom datetime import datetime, timezone\n'
        'args = sys.argv[1:]\n'
        'value = args[args.index("-d") + 1] if "-d" in args else "2026-10-10T12:00:00Z"\n'
        'dt = datetime.fromtimestamp(int(value[1:]), timezone.utc) if value.startswith("@") else datetime.fromisoformat(value.replace("Z", "+00:00"))\n'
        'print(int(dt.timestamp()) if args[-1] == "+%s" else dt.strftime(args[-1][1:]))\n')
    (bindir / 'curl').write_text('#!/bin/bash\nprintf \'%s\\n\' "$@" > "$MOCK_CURL_ARGS"\nprintf \'%s\' \' ' + response + '\'\nexit "$CURL_CODE"\n')
    for item in bindir.iterdir():
        item.chmod(0o755)
    if initial is not None:
        (tmp_path / 'state.json').write_text(json.dumps(initial))
    env = dict(os.environ, PATH=str(bindir) + ':' + os.environ['PATH'], NTFY_TOKEN='mock', NTFY_URL='https://ntfy.invalid', NTFY_TOPIC='news-rss', GITHUB_REPOSITORY='mock/repo', STALE_MIN='75', WEDGE_MIN='40', REALERT_SEC='21600', DISPATCH_OK='1' if dispatch_ok else '0', MOCK_CURL_ARGS=str(tmp_path/'curl-args.txt'), CURL_CODE=str(curl_code), WEDGED='1' if wedged else '0', CANCEL_OK='1' if cancel_ok else '0')
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script], cwd=tmp_path, env=env, capture_output=True)
    assert (result.returncode != 0) == (response == '{}' or not dispatch_ok or curl_code != 0 or not cancel_ok), result.stderr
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
    assert source.index('response=$(curl -fsS --connect-timeout 5 --max-time 20 --retry 2 --retry-delay 5 --retry-max-time 75 -X POST "$NTFY_URL"') < source.index('json.load(sys.stdin).get("id")') < source.index("printf 'failure\\n' > \"$status_file\"")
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
    assert heartbeat.index('response=$(curl -fsS --connect-timeout 5 --max-time 20 --retry 2 --retry-delay 5 --retry-max-time 75 -X POST "$NTFY_URL"') < heartbeat.index('json.load(sys.stdin).get("id")') < heartbeat.index("printf '%s\\n' \"$today\" > \"$heartbeat_file\"")


@pytest.mark.parametrize('workflow', ['update','guardian','fast-watch'])
def test_empty_token_workflow_gate_is_red_without_network(tmp_path, workflow):
    source = (ROOT/f'.github/workflows/{workflow}.yml').read_text(encoding='utf-8')
    section = source.split('- name: Require notification token', 1)[1].split('\n      - ', 1)[0]
    script = '\n'.join(line[10:] for line in section.split('        run: |\n', 1)[1].splitlines())
    result = subprocess.run(['bash','-e','-o','pipefail','-c',script], cwd=tmp_path,
                            env=dict(os.environ, NTFY_TOKEN=''), capture_output=True, text=True)
    assert result.returncode != 0 and 'NTFY_TOKEN missing' in result.stdout


def test_guardian_http_auth_failure_is_red_and_pending(tmp_path):
    state = _guardian(tmp_path, stale=True, response='{}', curl_code=22)
    assert state['pending_delivery'] and state['last_alert'] == 0


def test_guardian_cancel_failure_never_claims_success_and_keeps_failed_notice(tmp_path):
    state = _guardian(tmp_path, stale=False, response='{}', curl_code=22, wedged=True, cancel_ok=False)
    assert state['pending_delivery'] and state['pending_notices']
    notices = '\n'.join(state['pending_notices'])
    assert '失敗' in notices and '已請求取消' not in notices


def test_guardian_checks_fetch_age_even_if_commit_is_recent(tmp_path):
    state = _guardian(tmp_path, stale=False, response='{"id":"message"}', fetch_stale=True)
    assert state['status'] == 'stale'
    assert '抓取 120 分鐘' in (tmp_path/'curl-args.txt').read_text(encoding='utf-8')


@pytest.mark.parametrize('name', ['Daily heartbeat', 'Notify ntfy on failure'])
@pytest.mark.parametrize('token', ['', 'dummy-fixture-token'])
def test_update_actual_notification_steps_fail_closed(tmp_path, name, token):
    source = (ROOT/'.github/workflows/update.yml').read_text(encoding='utf-8')
    section = source.split('- name: '+name, 1)[1].split('\n      - name:', 1)[0]
    script = '\n'.join(line[10:] for line in section.split('        run: |\n', 1)[1].splitlines())
    bindir = tmp_path/'bin'; bindir.mkdir()
    # Simulate curl --fail on HTTP 401/403, never access any network.
    (bindir/'curl').write_text('#!/bin/sh\nexit 22\n', encoding='utf-8')
    (bindir/'curl').chmod(0o755)
    (bindir/'python').symlink_to(sys.executable)
    env = dict(os.environ, HOME=str(tmp_path), PATH=str(bindir)+os.pathsep+os.environ['PATH'],
               NTFY_TOKEN=token, NTFY_URL='https://fixture.invalid', NTFY_TOPIC='fixture',
               GITHUB_REPOSITORY='fixture/repo', GITHUB_RUN_ID='1', GITHUB_RUN_NUMBER='1', GITHUB_REF_NAME='fixture')
    result = subprocess.run(['bash','-e','-o','pipefail','-c',script], env=env,
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0 and '::error::' in result.stdout
    state = tmp_path/'rss-news-state'
    assert not (state/'rss_news_heartbeat_state.txt').exists()
    if token and name == 'Notify ntfy on failure':
        assert (state/'rss_news_build_status.txt.pending').exists()
        assert not (state/'rss_news_build_status.txt').exists()
