import pytest
from flask import Flask, jsonify

from app.services import ai_model_selection as selection, ai_token_catalog as catalog, llm


@pytest.fixture
def app(monkeypatch):
    channel = {'id': 'relay', 'enabled': True, 'provider': 'custom',
               'base_url': 'https://relay.example/v1', 'default_model': 'default',
               'models': [{'id': 'chosen', 'enabled': True, 'usage_verified': True},
                          {'id': 'disabled', 'enabled': False, 'usage_verified': True}]}
    monkeypatch.setattr(selection, 'available_models', lambda: ({'revision': 3}, channel))
    monkeypatch.setattr(catalog, 'load_catalog', lambda: {'revision': 3, 'channels': [], 'selected_channel': ''})
    monkeypatch.setenv('BILLING_ENABLED', 'false')
    monkeypatch.setenv('AI_CODE_GEN_MODEL', 'env-model')
    monkeypatch.setattr(llm, 'channel_key', lambda channel: 'test-key')
    app = Flask(__name__)
    selection.init_ai_model_selection(app)

    @app.post('/api/indicator/aiGenerate')
    def generate():
        service = llm.LLMService(provider='openai')
        return jsonify(model=selection.requested_model(),
                       default=service.get_default_model(), code=service.get_code_generation_model(),
                       provider=service.provider.value, metered=catalog.runtime_catalog() is not None)

    return app


def test_selection_overrides_code_env_without_enabling_billing(app):
    result = app.test_client().post('/api/indicator/aiGenerate', json={'model': 'chosen'})
    assert result.json == {'model': 'chosen', 'default': 'chosen', 'code': 'chosen',
                           'provider': 'custom', 'metered': False}
    with app.test_request_context('/'):
        assert selection.requested_model() is None
        assert catalog.selected_channel() is None


@pytest.mark.parametrize('model', ['disabled', 'unknown', {}, ['chosen'], 'x' * 201])
def test_invalid_selection_rejected_before_generation(app, model):
    response = app.test_client().post('/api/indicator/aiGenerate', json={'model': model})
    assert response.status_code == 400
    assert response.json['msg'] == 'ai_model_unavailable'


@pytest.mark.parametrize('stream', [False, True])
def test_call_and_stream_route_exact_selected_model(app, monkeypatch, stream):
    service = llm.LLMService(provider='openai')
    seen = []
    monkeypatch.setattr(service, 'is_configured', lambda *args: True)
    monkeypatch.setattr(llm, 'load_addon_config', lambda: {})
    def call(*args, **kwargs):
        seen.append((args, kwargs))
        return iter(['ok']) if stream else 'ok'
    monkeypatch.setattr(service, '_stream_openai_compatible' if stream else '_call_openai_compatible', call)
    with app.test_request_context('/api/indicator/aiGenerate', method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        if stream:
            assert list(service.stream_llm_api([], model='other')) == ['ok']
        else:
            assert service.call_llm_api([], model='other') == 'ok'
    assert seen and seen[0][0][1] == 'chosen'


def test_unsupported_route_does_not_accept_model_override(app):
    with app.test_request_context('/api/other', method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        assert selection.requested_model() is None


@pytest.mark.parametrize('billing', ['true', 'false'])
def test_default_routing_and_limits_do_not_depend_on_billing(monkeypatch, billing):
    channel = {'id': 'relay', 'enabled': True, 'provider': 'custom',
               'default_model': 'default', 'models': [{'id': 'default', 'max_output': 8192}]}
    monkeypatch.setattr(catalog, 'load_catalog', lambda: {'channels': [channel], 'selected_channel': 'relay'})
    monkeypatch.setenv('BILLING_ENABLED', billing)
    monkeypatch.setenv('AI_CODE_GEN_MODEL', 'obsolete-model')
    monkeypatch.setattr(llm, 'load_addon_config', lambda: {'llm': {'max_tokens': 100}})
    app = Flask(__name__)
    with app.test_request_context('/'):
        service = llm.LLMService()
        assert service.provider == llm.LLMProvider.CUSTOM
        assert service.get_default_model() == 'default'
        assert service.get_code_generation_model() == 'default'
        assert service.get_max_tokens() == 8192
        assert (catalog.runtime_catalog() is None) == (billing == 'false')


def test_settings_schema_has_only_advanced_ai_behavior():
    from app.routes.settings import _effective_schema
    items = _effective_schema({})['ai']['items']
    keys = {item['key'] for item in items}
    assert {'AI_ANALYSIS_CONSENSUS_TIMEFRAMES', 'JEV_ENABLED'} <= keys
    assert 'OPENROUTER_TEMPERATURE' not in keys
    assert not {'LLM_PROVIDER', 'AI_CODE_GEN_MODEL', 'LLM_MAX_TOKENS', 'ATLASCLOUD_MODEL', 'ATLASCLOUD_API_KEY'} & keys


@pytest.mark.parametrize('path', sorted(selection.MODEL_PATHS))
def test_all_interactive_paths_select_model(app, path):
    with app.test_request_context(path, method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        assert selection.requested_model() == 'chosen'


@pytest.mark.parametrize('path', ['/api/factors/custom/generate', '/api/strategies/review-report', '/api/community/indicators/42/share-draft'])
@pytest.mark.parametrize('model', ['chosen', 'disabled'])
def test_additional_authoring_paths_enforce_catalogue(app, path, model):
    with app.test_request_context(path, method='POST', json={'model': model}):
        result = app.preprocess_request()
        if model == 'chosen':
            assert result is None
            assert llm.LLMService().get_code_generation_model() == 'chosen'
        else:
            assert result[1] == 400
            assert selection.requested_model() is None


@pytest.mark.parametrize('path', ['/api/community/indicators/42/share-draft/other', '/api/community/indicators/42', '/api/community/indicators/x/share-draft'])
def test_share_model_route_match_is_narrow(app, path):
    with app.test_request_context(path, method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        assert selection.requested_model() is None


def test_multi_channel_catalog_exposes_and_routes_simultaneous_providers(monkeypatch):
    multi_config = {
        'revision': 7,
        'selected_channel': 'deepseek',
        'channels': [
            {
                'id': 'deepseek',
                'enabled': True,
                'provider': 'deepseek',
                'base_url': 'https://api.deepseek.com/v1',
                'default_model': 'deepseek-chat',
                'models': [
                    {'id': 'deepseek-chat', 'enabled': True, 'usage_verified': True, 'rates': {'input': '0', 'output': '0'}},
                    {'id': 'shared-model', 'enabled': True, 'usage_verified': True, 'rates': {'input': '1', 'output': '2'}},
                ],
            },
            {
                'id': 'minimax',
                'enabled': True,
                'provider': 'minimax',
                'base_url': 'https://api.minimax.io/v1',
                'default_model': 'MiniMax-M2.5',
                'models': [
                    {'id': 'MiniMax-M2.5', 'enabled': True, 'usage_verified': True, 'rates': {'input': '0', 'output': '0'}},
                    {'id': 'shared-model', 'enabled': True, 'usage_verified': True, 'rates': {'input': '3', 'output': '4'}},
                ],
            },
            {
                'id': 'google',
                'enabled': True,
                'provider': 'google',
                'base_url': 'https://generativelanguage.googleapis.com/v1beta',
                'default_model': 'gemini-2.5-flash',
                'models': [
                    {'id': 'gemini-2.5-flash', 'enabled': True, 'usage_verified': True, 'rates': {'input': '0', 'output': '0'}},
                ],
            },
            {
                'id': 'disabled-ch',
                'enabled': False,
                'provider': 'openai',
                'base_url': 'https://api.openai.com/v1',
                'default_model': 'gpt-5.4',
                'models': [
                    {'id': 'gpt-5.4', 'enabled': True, 'usage_verified': True, 'rates': {'input': '0', 'output': '0'}},
                ],
            },
        ],
    }
    monkeypatch.setattr(catalog, 'load_catalog', lambda: multi_config)
    monkeypatch.setattr(selection, 'load_catalog', lambda: multi_config)
    monkeypatch.setattr(llm, 'channel_key', lambda ch: f"key-{ch['id']}")

    serialized = selection.serialize_available_ai_models(billing_enabled=False)
    assert [c['id'] for c in serialized['channels']] == ['deepseek', 'minimax', 'google']
    assert serialized['default_channel'] == 'deepseek'
    assert serialized['default_selection'] == 'deepseek::deepseek-chat'
    values = {m['value'] for m in serialized['models']}
    assert {'deepseek::deepseek-chat', 'minimax::MiniMax-M2.5', 'google::gemini-2.5-flash',
            'deepseek::shared-model', 'minimax::shared-model'} <= values
    assert 'disabled-ch::gpt-5.4' not in values

    multi_app = Flask(__name__)
    selection.init_ai_model_selection(multi_app)

    @multi_app.post('/api/ai/chat/message')
    def chat():
        svc = llm.LLMService()
        return jsonify(
            provider=svc.provider.value,
            channel=catalog.selected_channel()['id'],
            model=svc.get_default_model(),
            base_url=svc.get_base_url(),
            key=svc.get_api_key(),
        )

    client = multi_app.test_client()
    # Qualified channel_id::model_id routes directly to MiniMax even for colliding model IDs
    res_mm = client.post('/api/ai/chat/message', json={'model': 'minimax::shared-model'})
    assert res_mm.status_code == 200
    assert res_mm.json == {
        'provider': 'minimax',
        'channel': 'minimax',
        'model': 'shared-model',
        'base_url': 'https://api.minimax.io/v1',
        'key': 'key-minimax',
    }

    # Explicit channel_id parameter also routes cleanly to Google
    res_gg = client.post('/api/ai/chat/message', json={'model': 'gemini-2.5-flash', 'channel_id': 'google'})
    assert res_gg.status_code == 200
    assert res_gg.json['provider'] == 'google'
    assert res_gg.json['channel'] == 'google'
    assert res_gg.json['model'] == 'gemini-2.5-flash'

    # Unqualified unique model resolves automatically across non-default enabled channels
    res_auto = client.post('/api/ai/chat/message', json={'model': 'MiniMax-M2.5'})
    assert res_auto.status_code == 200
    assert res_auto.json['channel'] == 'minimax'
    assert res_auto.json['model'] == 'MiniMax-M2.5'
