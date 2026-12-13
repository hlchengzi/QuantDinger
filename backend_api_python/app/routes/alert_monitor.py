"""Alert monitor task & notification channel routes."""
from __future__ import annotations

from flask import g, jsonify, request

from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.services.alert_monitor import AlertMonitorService
from app.utils.auth import login_required
from app.utils.logger import get_logger

logger = get_logger(__name__)
alert_monitor_blp = Blueprint("alert_monitor", __name__)
service = AlertMonitorService()


def _ok(data=None, msg: str = "success"):
    return jsonify({"code": 1, "msg": msg, "data": data})


def _fail(msg: str, status: int = 400):
    return jsonify({"code": 0, "msg": msg, "data": None}), status


def _user_id() -> int:
    direct = getattr(g, "user_id", None)
    if direct:
        return int(direct)
    user = getattr(g, "user", None)
    if isinstance(user, dict):
        return int(user.get("id") or 1)
    return 1


@alert_monitor_blp.route("/tasks", methods=["GET"])
@login_required
def list_alert_tasks():
    try:
        tasks = service.list_tasks(_user_id())
        running = sum(1 for t in tasks if t.get("status") == "running")
        total_triggers = sum(int(t.get("trigger_count") or 0) for t in tasks)
        return _ok({
            "items": tasks,
            "summary": {
                "total": len(tasks),
                "running": running,
                "paused": len(tasks) - running,
                "total_triggers": total_triggers,
            },
        })
    except Exception as exc:
        logger.exception("list alert tasks failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/tasks", methods=["POST"])
@login_required
def create_alert_task():
    try:
        payload = request.get_json(silent=True) or {}
        return _ok(service.create_task(_user_id(), payload))
    except ValueError as exc:
        return _fail(str(exc), 400)
    except Exception as exc:
        logger.exception("create alert task failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/tasks/<int:task_id>", methods=["PUT"])
@login_required
def update_alert_task(task_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        return _ok(service.update_task(_user_id(), task_id, payload))
    except ValueError as exc:
        return _fail(str(exc), 400)
    except Exception as exc:
        logger.exception("update alert task failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/tasks/<int:task_id>", methods=["DELETE"])
@login_required
def delete_alert_task(task_id: int):
    try:
        service.delete_task(_user_id(), task_id)
        return _ok(True)
    except Exception as exc:
        logger.exception("delete alert task failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/tasks/<int:task_id>/toggle", methods=["POST"])
@login_required
def toggle_alert_task(task_id: int):
    try:
        payload = request.get_json(silent=True) or {}
        existing = service.get_task(_user_id(), task_id)
        if not existing:
            return _fail("监控任务不存在", 404)
        desired = str(payload.get("status") or "").strip().lower()
        if desired not in {"running", "paused"}:
            desired = "paused" if existing.get("status") == "running" else "running"
        return _ok(service.set_status(_user_id(), task_id, desired))
    except ValueError as exc:
        return _fail(str(exc), 404)
    except Exception as exc:
        logger.exception("toggle alert task failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/tasks/<int:task_id>/check", methods=["POST"])
@login_required
def check_alert_task_now(task_id: int):
    try:
        existing = service.get_task(_user_id(), task_id)
        if not existing:
            return _fail("监控任务不存在", 404)
        payload = request.get_json(silent=True) or {}
        force_notify = bool(payload.get("force_notify", False))
        return _ok(service.evaluate_task(task_id, manual=True, force_notify=force_notify))
    except Exception as exc:
        logger.exception("check alert task failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/logs", methods=["GET"])
@login_required
def list_alert_logs():
    try:
        task_id = request.args.get("task_id", type=int)
        source = (request.args.get("source") or "all").strip().lower()
        limit = request.args.get("limit", default=80, type=int)
        return _ok(service.list_logs(_user_id(), task_id=task_id, source=source, limit=limit))
    except Exception as exc:
        logger.exception("list alert logs failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/channels", methods=["GET"])
@login_required
def get_alert_channels():
    try:
        return _ok(service.get_channel_profile(_user_id()))
    except Exception as exc:
        logger.exception("get alert channels failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/channels", methods=["PUT"])
@login_required
def save_alert_channels():
    try:
        payload = request.get_json(silent=True) or {}
        return _ok(service.save_channel_profile(_user_id(), payload))
    except Exception as exc:
        logger.exception("save alert channels failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/channels/test", methods=["POST"])
@login_required
def test_alert_channels():
    try:
        payload = request.get_json(silent=True) or {}
        return _ok(service.test_channels(_user_id(), payload))
    except Exception as exc:
        logger.exception("test alert channels failed")
        return _fail(str(exc), 500)


@alert_monitor_blp.route("/indicators", methods=["GET"])
@login_required
def list_alert_indicators():
    try:
        return _ok(service.list_custom_indicators(_user_id()))
    except Exception as exc:
        logger.exception("list alert indicators failed")
        return _fail(str(exc), 500)
