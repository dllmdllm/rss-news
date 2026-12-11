"""Offline transport contract and degraded-build health coverage."""
import asyncio
import json

import pytest
from src import openai_client as client


class Response:
    def __init__(self, status, data):
        self.status, self.data = status, data
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass
    async def json(self, **kwargs):
        return self.data


class Session:
    def __init__(self, response):
        self.response = response
        self.calls = []
    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def call(session, **kwargs):
    return asyncio.run(client.post_messages(session, system='system', user_text='user',
        max_tokens=123, timeout=30, connect=7, thinking={'type': 'disabled'}, **kwargs))


def test_success_payload_plain_text_metadata_and_timeout_limits(monkeypatch):
    monkeypatch.setattr(client, 'OPENAI_API_KEY', 'fake-only')
    session = Session(Response(200, {'choices': [{'finish_reason': 'length',
        'message': {'content': '  {"ok":true}  '}}],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 20}}))
    metadata = {}
    assert call(session, metadata=metadata) == ('{"ok":true}', {}, 200)
    url, request = session.calls[0]
    assert url == 'https://api.openai.com/v1/chat/completions'
    assert request['headers']['Authorization'] == 'Bearer fake-only'
    assert request['json'] == {'model': client.OPENAI_MODEL, 'max_tokens': 123,
        'messages': [{'role': 'system', 'content': 'system'}, {'role': 'user', 'content': 'user'}]}
    assert request['timeout'].total == 30 and request['timeout'].connect == 7
    assert metadata == {'http_status': 200, 'stop_reason': 'max_tokens',
        'input_tokens': 10, 'output_tokens': 20, 'text_blocks': 1}


def test_response_format_is_sent_only_when_requested(monkeypatch):
    monkeypatch.setattr(client, 'OPENAI_API_KEY', 'fake-only')
    contract = {'type': 'json_schema', 'json_schema': {'name': 'x'}}
    session = Session(Response(200, {'choices': [{'message': {'content': 'ok'}}]}))
    call(session, response_format=contract)
    call(session)
    assert session.calls[0][1]['json']['response_format'] == contract
    assert 'response_format' not in session.calls[1][1]['json']


def test_http_401_is_non_retryable(monkeypatch):
    monkeypatch.setattr(client, 'OPENAI_API_KEY', 'fake-only')
    metadata = {}
    text, err, status = call(Session(Response(401, {'error': {
        'type': 'invalid_request_error', 'message': 'Invalid key'}})), metadata=metadata)
    assert text == '' and status == metadata['http_status'] == 401
    assert err['type'] == 'invalid_request_error' and not client.should_retry(err, status)


@pytest.mark.parametrize('status', [400, 401, 403, 429, 500, 503])
def test_retry_status_precedence(status):
    assert client.should_retry({'type': 'rate_limit_error'}, status) == (status >= 429)


@pytest.mark.parametrize('kind', ['rate_limit_exceeded', 'engine_overloaded', 'server_error'])
def test_retry_provider_error_types(kind):
    assert client.should_retry({'type': kind}, 200)


def test_timeout_propagates_for_existing_caller_budget_handling(monkeypatch):
    monkeypatch.setattr(client, 'OPENAI_API_KEY', 'fake-only')
    class TimeoutResponse(Response):
        async def __aenter__(self):
            raise asyncio.TimeoutError()
    with pytest.raises(asyncio.TimeoutError):
        call(Session(TimeoutResponse(0, {})))


def test_empty_key_never_requests(monkeypatch):
    monkeypatch.setattr(client, 'OPENAI_API_KEY', '')
    session = Session(None)
    raw, err, status = call(session)
    assert raw == '' and err['type'] == 'provider_disabled' and status == 0
    assert not client.should_retry(err, status) and session.calls == []


def test_empty_key_build_records_both_failed_steps_and_health(monkeypatch, tmp_path, capsys):
    import build
    from src import analyse, translate_content, source_health
    from test_build import _isolate_core
    _isolate_core(monkeypatch, tmp_path)
    monkeypatch.setattr(analyse, 'OPENAI_API_KEY', '')
    monkeypatch.setattr(translate_content, 'OPENAI_API_KEY', '')
    monkeypatch.setattr(build, 'analyse_all', analyse.analyse_all)
    monkeypatch.setattr(build, 'translate_english_content', translate_content.translate_english_content)
    async def noop(*args):
        pass
    monkeypatch.setattr(build, 'notify_pipeline_health', noop)
    asyncio.run(build.main())
    status = json.loads((build.DATA_DIR / 'build_status.json').read_text(encoding='utf-8'))
    assert status['steps']['translate']['ok'] is False
    assert status['steps']['analyse']['ok'] is False
    state = json.loads(source_health.PIPELINE_STATE_PATH.read_text(encoding='utf-8'))
    assert state['consecutive_failures']['translate'] == 1
    assert state['consecutive_failures']['analyse'] == 1
    assert (build.DATA_DIR / 'articles.json').exists()
    assert 'OPENAI_API_KEY' in capsys.readouterr().out
