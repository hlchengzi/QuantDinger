"""Explicit model routing for background research and workers, without HTTP globals."""
from contextlib import contextmanager
from contextvars import ContextVar

_selection = ContextVar('copilot_model_selection', default=None)


def selection():
    return _selection.get()


def resolve(model=None, channel_id=None, reasoning=None):
    from app.services.ai_token_catalog import enabled_channels, load_catalog
    from app.services.ai_model_selection import resolve_from_channels
    config = load_catalog()
    _, channels, primary = enabled_channels(config)
    chosen = resolve_from_channels(config, channels, primary, model, channel_id, reasoning)
    return {
        'model': chosen['model'],
        'channel': chosen['channel'],
        'catalog': config,
        'reasoning': chosen['reasoning'],
    }


@contextmanager
def model_context(model=None, channel_id=None, reasoning=None):
    token = _selection.set(resolve(model, channel_id, reasoning))
    try:
        yield
    finally:
        _selection.reset(token)
