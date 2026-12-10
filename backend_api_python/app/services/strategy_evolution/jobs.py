"""Shared durable evolution runner for browser and Agent submissions."""
from contextlib import nullcontext
from .service import StrategyEvolutionService


def run_evolution_job(payload, on_progress=None, *, service=None):
    if payload.get("researchKey"):
        from app.services.backtest_research import run_experiment
        return run_experiment(payload, on_progress)
    request_payload = dict(payload)
    user_id = int(request_payload.pop("__userId"))
    model = request_payload.get("model")
    channel_id = request_payload.get("channelId") or request_payload.get("channel_id")
    reasoning = request_payload.get("reasoningChoice") or request_payload.get("reasoning_choice")
    config = request_payload.get("config") if isinstance(request_payload.get("config"), dict) else {}
    routing_ctx = nullcontext()
    if config.get("method") == "ai" and (model or channel_id):
        from app.services.copilot_agent.model_context import model_context
        routing_ctx = model_context(model or None, channel_id or None, reasoning or None)
    with routing_ctx:
        return (service or StrategyEvolutionService()).run(
            user_id=user_id, payload=request_payload, on_progress=on_progress,
        )
