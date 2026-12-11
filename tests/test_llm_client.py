"""OpenAI Chat Completions client: request shape, error handling, circuit."""
import asyncio

import aiohttp

import pytest

from src import llm_client


class Response:
    def __init__(self, status, body):
        self.status, self.body = status, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self, **kwargs):
        return self.body


class Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append({'url': url, **kwargs})
        return self.responses.pop(0)


def call(session, **kwargs):
    return asyncio.run(llm_client.post_messages(
        session, system='SYS', user_text='USER', max_tokens=900, timeout=30, **kwargs))


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    llm_client.reset_circuit()
    monkeypatch.setattr(llm_client, 'LLM_API_KEY', 'offline-test-key')
    monkeypatch.setattr(llm_client, 'LLM_MODEL', 'gpt-6-luna')
    monkeypatch.setattr(llm_client, 'REASONING_EFFORT', 'none')
    monkeypatch.setitem(llm_client._unsupported_reasoning, 'model', None)
    yield
    llm_client.reset_circuit()


def ok(text='[]'):
    return Response(200, {'choices': [{'finish_reason': 'stop', 'message': {'content': text}}],
                          'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})


def test_request_uses_chat_completions_with_bearer_key_and_no_reasoning():
    session = Session(ok('[{"idx":1}]'))
    assert call(session) == ('[{"idx":1}]', {}, 200)
    sent = session.calls[0]
    assert sent['url'] == 'https://api.openai.com/v1/chat/completions'
    assert sent['headers']['Authorization'] == 'Bearer offline-test-key'
    assert sent['json'] == {
        'model': 'gpt-6-luna',
        'messages': [{'role': 'system', 'content': 'SYS'}, {'role': 'user', 'content': 'USER'}],
        'max_completion_tokens': 900,
        'reasoning_effort': 'none',
    }


def test_quota_429_opens_circuit_without_retry_and_later_calls_send_nothing():
    quota = {'error': {'message': 'PRIVATE billing detail', 'type': 'insufficient_quota',
                       'code': 'insufficient_quota'}}
    session = Session(Response(429, quota))
    raw, err, status = call(session)
    assert (raw, status) == ('', 429)
    assert llm_client.should_retry(err, status) is False
    assert llm_client.circuit_open() and llm_client.circuit_reason() == 'insufficient_quota'
    raw, err, status = call(session)
    assert (raw, status, err['type']) == ('', 0, 'circuit_open')
    assert llm_client.should_retry(err, status) is False
    assert len(session.calls) == 1


@pytest.mark.parametrize('status,body', [
    (401, {'error': {'type': 'invalid_request_error', 'code': 'invalid_api_key'}}),
    (403, {'error': {'type': 'request_forbidden', 'code': 'unsupported_country_region_territory'}}),
    (404, {'error': {'type': 'invalid_request_error', 'code': 'model_not_found'}}),
    (429, {'error': {'type': 'requests', 'code': 'credit_balance_exhausted'}}),
])
def test_auth_model_and_billing_errors_are_fatal(status, body):
    raw, err, got = call(Session(Response(status, body)))
    assert got == status and llm_client.circuit_open()
    assert not llm_client.should_retry(err, got)


def test_rate_limit_and_server_errors_stay_retryable():
    raw, err, status = call(Session(Response(429, {'error': {'type': 'requests', 'code': 'rate_limit_exceeded'}})))
    assert llm_client.should_retry(err, status) and not llm_client.circuit_open()
    raw, err, status = call(Session(Response(503, {'error': {'type': 'server_error'}})))
    assert llm_client.should_retry(err, status) and not llm_client.circuit_open()


def test_model_without_reasoning_support_is_retried_once_without_the_parameter():
    rejected = Response(400, {'error': {'type': 'invalid_request_error', 'param': 'reasoning_effort',
                                        'code': 'unsupported_parameter'}})
    session = Session(rejected, ok('done'), ok('again'))
    assert call(session) == ('done', {}, 200)
    assert 'reasoning_effort' in session.calls[0]['json']
    assert 'reasoning_effort' not in session.calls[1]['json']
    assert call(session)[0] == 'again'
    assert 'reasoning_effort' not in session.calls[2]['json'] and len(session.calls) == 3


def test_metadata_maps_finish_reason_and_usage():
    metadata = {}
    body = {'choices': [{'finish_reason': 'length', 'message': {'content': ''}}],
            'usage': {'prompt_tokens': 7, 'completion_tokens': 900}}
    assert call(Session(Response(200, body)), metadata=metadata) == ('', {}, 200)
    assert metadata == {'http_status': 200, 'stop_reason': 'max_tokens', 'input_tokens': 7,
                        'output_tokens': 900, 'text_blocks': 0}


def test_circuit_reason_is_a_short_code_never_provider_text():
    body = {'error': {'type': 'insufficient_quota', 'code': 'insufficient_quota; PRIVATE sk-secret'}}
    call(Session(Response(429, body)))
    assert llm_client.circuit_reason().isascii()
    assert ' ' not in llm_client.circuit_reason() and 'sk-secret' not in llm_client.circuit_reason()


def test_region_refusal_is_reported_by_its_code():
    body = {'error': {'type': 'request_forbidden', 'code': 'unsupported_country_region_territory',
                      'message': 'Country, region, or territory not supported'}}
    call(Session(Response(403, body)))
    assert llm_client.circuit_reason() == 'unsupported_country_region_territory'


def test_gate_can_preopen_the_circuit_and_fingerprint_hides_the_key(monkeypatch):
    llm_client.open_circuit('insufficient_quota')
    session = Session()
    assert call(session)[1] == {'type': 'circuit_open', 'code': 'insufficient_quota'}
    assert session.calls == []
    first = llm_client.provider_fingerprint()
    monkeypatch.setattr(llm_client, 'LLM_API_KEY', 'another-key')
    assert llm_client.provider_fingerprint() == first and len(first) == 12
    monkeypatch.setattr(llm_client, 'LLM_MODEL', 'other-model')
    assert llm_client.provider_fingerprint() != first


def test_empty_reasoning_setting_omits_the_parameter(monkeypatch):
    monkeypatch.setattr(llm_client, 'REASONING_EFFORT', '')
    session = Session(ok('x'))
    call(session)
    assert 'reasoning_effort' not in session.calls[0]['json']


def test_only_real_provider_answers_are_counted():
    session = Session(ok('x'), Response(503, {'error': {'type': 'server_error'}}))
    call(session)
    call(session)
    assert llm_client.response_counts() == (1, 1)
    llm_client.open_circuit('insufficient_quota')
    call(Session())
    assert llm_client.response_counts() == (1, 1), 'a skipped call is not an answer'


class HtmlResponse(Response):
    async def json(self, **kwargs):
        raise ValueError('Expecting value: line 1 column 1 (char 0)')


@pytest.mark.parametrize('status', [401, 403])
def test_non_json_auth_refusal_still_trips_the_circuit_and_is_counted(status):
    raw, err, got = call(Session(HtmlResponse(status, None)))
    assert (raw, got) == ('', status)
    assert llm_client.circuit_open() and llm_client.circuit_reason() == f'http_{status}'
    assert llm_client.response_counts() == (0, 1)


def test_a_200_without_choices_is_not_counted_as_an_answer():
    call(Session(HtmlResponse(200, None)))
    assert llm_client.response_counts() == (0, 1) and not llm_client.circuit_open()


class FailingSession:
    def __init__(self, error):
        self.error, self.calls = error, 0

    def post(self, url, **kwargs):
        self.calls += 1
        raise self.error


@pytest.mark.parametrize('error', [
    asyncio.TimeoutError(),
    aiohttp.ClientConnectionError('connection reset'),
])
def test_transport_failures_count_as_failed_answers(error):
    # A provider that never answers must still start the outage clock.
    session = FailingSession(error)
    for _ in range(3):
        with pytest.raises(type(error)):
            call(session)
    assert llm_client.response_counts() == (0, 3) and not llm_client.circuit_open()
    from src import ai_health
    observed = ai_health.observe(configured=True, circuit_reason='', succeeded=0, failed=3)
    assert observed['reason'] == 'requests_failed'


def test_our_own_cancellation_is_not_a_provider_failure():
    with pytest.raises(asyncio.CancelledError):
        call(FailingSession(asyncio.CancelledError()))
    assert llm_client.response_counts() == (0, 0)
