"""Request-local, administrator-approved multi-channel model selection for interactive AI."""
import re
from flask import g, has_request_context, jsonify, request

from app.services.ai_token_catalog import enabled_channels, load_catalog
from app.services.ai_reasoning import normalize_reasoning


MODEL_PATHS = frozenset({
    '/api/backtest/review',
    '/api/ai/chat/message', '/api/ai/chat/message/stream',
    '/api/ai/agent/intent', '/api/indicator/aiGenerate', '/api/indicator/saveIndicator',
    '/api/strategies/ai-workspace/turn', '/api/strategies/generate', '/api/fast-analysis/analyze',
    '/api/factors/custom/generate', '/api/strategies/review-report',
    '/api/strategy-evolution/run', '/api/agent/v1/research/evolution',
})


def parse_model_selection(raw_model, raw_channel_id=None):
    """Split an explicit channel_id or ``channel_id::model_id`` wire identifier."""
    if raw_model not in (None, '') and not isinstance(raw_model, str):
        raise ValueError('ai_model_unavailable')
    if raw_channel_id not in (None, '') and not isinstance(raw_channel_id, str):
        raise ValueError('ai_model_unavailable')

    channel_id = (raw_channel_id or '').strip() or None
    model_str = (raw_model or '').strip()

    if '::' in model_str:
        prefix, rest = model_str.split('::', 1)
        prefix = prefix.strip()
        rest = rest.strip()
        if not prefix or not rest or len(prefix) > 60 or len(rest) > 200:
            raise ValueError('ai_model_unavailable')
        if channel_id and channel_id != prefix:
            raise ValueError('ai_model_unavailable')
        channel_id = prefix
        model_str = rest
    elif len(model_str) > 200:
        raise ValueError('ai_model_unavailable')

    if channel_id and not re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', channel_id):
        raise ValueError('ai_model_unavailable')
    return channel_id, model_str


def available_models():
    config = load_catalog()
    _, _, primary = enabled_channels(config)
    return config, (primary or {})


def available_channels():
    config, primary = available_models()
    if isinstance(config, dict) and isinstance(config.get('channels'), list):
        _, channels, resolved_primary = enabled_channels(config)
        primary = primary or resolved_primary or {}
    else:
        channels = [primary] if primary else []
    return config, channels, (primary or {})


def resolve_from_channels(config, channels, primary, raw_model=None, raw_channel_id=None, raw_reasoning=None):
    channel_id, model_id = parse_model_selection(raw_model, raw_channel_id)
    primary = primary or {}

    def _find_verified_model(ch, target_id):
        if not ch or not target_id:
            return None
        return next(
            (m for m in ch.get('models', [])
             if m.get('id') == target_id and m.get('enabled') and m.get('usage_verified')),
            None,
        )

    chosen_channel = None
    chosen_item = None
    resolved_model = model_id

    if channel_id:
        chosen_channel = next((c for c in channels if c.get('id') == channel_id and c.get('enabled', True)), None)
        if not chosen_channel:
            raise ValueError('ai_model_unavailable')
        resolved_model = model_id or chosen_channel.get('default_model') or ''
        chosen_item = _find_verified_model(chosen_channel, resolved_model)
    elif model_id:
        ordered = []
        if primary:
            ordered.append(primary)
        for ch in channels:
            if ch is not primary and (not primary.get('id') or ch.get('id') != primary.get('id')):
                ordered.append(ch)
        for ch in ordered:
            item = _find_verified_model(ch, model_id)
            if item:
                chosen_channel = ch
                chosen_item = item
                break
    else:
        ordered = []
        if primary:
            ordered.append(primary)
        for ch in channels:
            if ch is not primary and (not primary.get('id') or ch.get('id') != primary.get('id')):
                ordered.append(ch)
        for ch in ordered:
            candidate_default = ch.get('default_model') or ''
            item = _find_verified_model(ch, candidate_default)
            if not item:
                item = next(
                    (m for m in ch.get('models', []) if m.get('enabled') and m.get('usage_verified')),
                    None,
                )
            if item:
                chosen_channel = ch
                chosen_item = item
                resolved_model = item['id']
                break

    if not chosen_channel or not chosen_item or not resolved_model:
        raise ValueError('ai_model_unavailable')

    reasoning_choice = None
    if raw_reasoning not in (None, ''):
        capability = normalize_reasoning(chosen_item.get('reasoning'), chosen_channel.get('provider'))
        if not isinstance(raw_reasoning, str) or not capability or raw_reasoning not in capability['options']:
            raise ValueError('ai_reasoning_unavailable')
        reasoning_choice = raw_reasoning

    return {
        'model': resolved_model,
        'channel': chosen_channel,
        'item': chosen_item,
        'catalog': config,
        'reasoning': reasoning_choice,
    }


def serialize_available_ai_models(*, billing_enabled: bool) -> dict:
    config, channels, primary = available_channels()
    serialized_models = []
    serialized_channels = []

    for ch in channels:
        if not isinstance(ch, dict):
            continue
        cid = ch.get('id')
        provider = ch.get('provider')
        ch_models = []
        for m in ch.get('models', []):
            if not (m.get('enabled') and m.get('usage_verified')):
                continue
            entry = {
                'id': m['id'],
                'rates': m.get('rates', {}),
                'reasoning': normalize_reasoning(m.get('reasoning'), provider),
            }
            if cid:
                entry['channel_id'] = cid
                entry['provider'] = provider or ''
                entry['value'] = f"{cid}::{m['id']}"
            ch_models.append(entry)
            serialized_models.append(entry)
        if cid and ch_models:
            ch_default = ch.get('default_model') or ''
            if not any(item['id'] == ch_default for item in ch_models):
                ch_default = ch_models[0]['id']
            serialized_channels.append({
                'id': cid,
                'provider': provider or '',
                'default_model': ch_default,
                'is_default': cid == primary.get('id'),
            })

    default_channel = ''
    default_model = primary.get('default_model', '')
    if serialized_channels:
        default_ch_entry = next((c for c in serialized_channels if c['is_default']), serialized_channels[0])
        default_channel = default_ch_entry['id']
        default_model = default_ch_entry['default_model']

    payload = {
        'default_model': default_model,
        'billing_enabled': bool(billing_enabled),
        'revision': config.get('revision', 0),
        'models': serialized_models,
    }
    if serialized_channels:
        payload['default_channel'] = default_channel
        payload['default_selection'] = f"{default_channel}::{default_model}" if (default_channel and default_model) else default_model
        payload['channels'] = serialized_channels
    return payload


def requested_model():
    from app.services.copilot_agent.model_context import selection
    if selection():
        return selection()['model']
    return getattr(g, 'ai_selected_model', None) if has_request_context() else None


def requested_channel_id():
    from app.services.copilot_agent.model_context import selection
    if selection():
        return (selection().get('channel') or {}).get('id')
    if not has_request_context():
        return None
    channel = getattr(g, 'ai_selected_channel', None)
    return channel.get('id') if isinstance(channel, dict) else None


def requested_reasoning():
    from app.services.copilot_agent.model_context import selection
    if selection():
        return selection().get('reasoning')
    return getattr(g, 'ai_reasoning_choice', None) if has_request_context() else None


def init_ai_model_selection(app):
    @app.before_request
    def select_model():
        share_draft = re.fullmatch(r'/api/community/indicators/[0-9]+/share-draft', request.path)
        monitor_route = re.fullmatch(r'/api/portfolio/monitors(?:/[0-9]+(?:/run)?)?', request.path)
        is_monitor_write = bool(monitor_route and request.method in ('POST', 'PUT'))
        is_interactive_post = request.method == 'POST' and (request.path in MODEL_PATHS or bool(share_draft))
        if not is_interactive_post and not is_monitor_write:
            return None
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return None
        # For portfolio monitor create/update, model may also reside inside data['config'].
        nested_cfg = data.get('config') if (is_monitor_write and isinstance(data.get('config'), dict)) else {}
        model = data.get('model') if 'model' in data else nested_cfg.get('model')
        channel_id = (
            data.get('channel_id')
            or data.get('channelId')
            or nested_cfg.get('channel_id')
            or nested_cfg.get('channelId')
        )
        reasoning = data.get('reasoning_choice') if 'reasoning_choice' in data else nested_cfg.get('reasoning_choice')
        if model in (None, '') and channel_id in (None, ''):
            if reasoning not in (None, ''):
                return jsonify(code=0, msg='ai_reasoning_unavailable', data=None), 400
            return None
        try:
            config, channels, primary = available_channels()
            chosen = resolve_from_channels(config, channels, primary, model, channel_id, reasoning)
        except ValueError as exc:
            msg = str(exc) if str(exc) in {'ai_model_unavailable', 'ai_reasoning_unavailable'} else 'ai_model_unavailable'
            return jsonify(code=0, msg=msg, data=None), 400
        if chosen['reasoning']:
            g.ai_reasoning_choice = chosen['reasoning']
        # Share the exact configuration snapshot with billing. Routing remains
        # available when billing is off, without re-enabling metering.
        g.ai_selected_model = chosen['model']
        g.ai_selected_channel = chosen['channel']
        g.ai_meter_catalog = chosen['catalog']
        return None
