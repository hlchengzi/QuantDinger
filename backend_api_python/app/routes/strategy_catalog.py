"""Unified Indicator & Strategy Catalog routes."""
from __future__ import annotations

from flask import g, jsonify, request

from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.services.strategy_catalog import StrategyCatalogService
from app.utils.auth import login_required
from app.utils.logger import get_logger

logger = get_logger(__name__)
strategy_catalog_blp = Blueprint("strategy_catalog", __name__)
service = StrategyCatalogService()


def _user_id() -> int:
    direct = getattr(g, "user_id", None)
    if direct:
        return int(direct)
    user = getattr(g, "user", None)
    if isinstance(user, dict):
        return int(user.get("id") or 1)
    return 1


@strategy_catalog_blp.route("/items", methods=["GET"])
@login_required
def list_catalog_items():
    try:
        data = service.list_catalog(
            _user_id(),
            item_type=request.args.get("type", "all"),
            category=request.args.get("category", ""),
            tag=request.args.get("tag", ""),
            favorite_only=str(request.args.get("favorite", "")).lower() in {"1", "true", "yes"},
            keyword=request.args.get("q", ""),
        )
        return jsonify({"code": 1, "msg": "success", "data": data})
    except Exception as exc:
        logger.exception("list catalog items failed")
        return jsonify({"code": 0, "msg": str(exc), "data": None}), 500


@strategy_catalog_blp.route("/meta", methods=["PUT"])
@login_required
def save_catalog_meta():
    try:
        payload = request.get_json(silent=True) or {}
        res = service.save_meta(
            _user_id(),
            item_type=payload.get("item_type") or "",
            item_id=str(payload.get("item_id") or ""),
            category=payload.get("category") if "category" in payload else None,
            tags=payload.get("tags") if "tags" in payload else None,
            is_favorite=payload.get("is_favorite") if "is_favorite" in payload else None,
            note=payload.get("note") if "note" in payload else None,
        )
        return jsonify({"code": 1, "msg": "success", "data": res})
    except ValueError as exc:
        return jsonify({"code": 0, "msg": str(exc), "data": None}), 400
    except Exception as exc:
        logger.exception("save catalog meta failed")
        return jsonify({"code": 0, "msg": str(exc), "data": None}), 500


@strategy_catalog_blp.route("/batch-meta", methods=["POST"])
@login_required
def batch_save_catalog_meta():
    try:
        payload = request.get_json(silent=True) or {}
        count = service.batch_update_meta(
            _user_id(),
            items=payload.get("items") or [],
            category=payload.get("category") if payload.get("category") else None,
            add_tags=payload.get("add_tags") if payload.get("add_tags") else None,
        )
        return jsonify({"code": 1, "msg": "success", "data": {"updated": count}})
    except Exception as exc:
        logger.exception("batch save catalog meta failed")
        return jsonify({"code": 0, "msg": str(exc), "data": None}), 500
