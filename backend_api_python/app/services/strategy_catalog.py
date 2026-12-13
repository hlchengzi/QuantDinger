"""Unified Indicator & Strategy Catalog with custom categories, tags, and favorites."""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

from app.services.strategy_assets import get_strategy_asset_service
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False

DEFAULT_CATEGORIES = [
    "趋势跟踪",
    "均值回归",
    "动量突破",
    "量价指标",
    "波动率",
    "多因子",
    "风控辅助",
    "未分类",
]


def _json_loads(raw: Any, fallback: Any) -> Any:
    if raw is None:
        return fallback
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return fallback


def _clean_tags(raw: Any) -> List[str]:
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("，", ",").split(",")]
    elif isinstance(raw, list):
        parts = [str(p or "").strip() for p in raw]
    else:
        parts = []
    seen = set()
    out: List[str] = []
    for p in parts:
        if not p:
            continue
        short = p[:32]
        key = short.lower()
        if key not in seen:
            seen.add(key)
            out.append(short)
        if len(out) >= 12:
            break
    return out


def ensure_catalog_schema() -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _SCHEMA_LOCK:
        if _SCHEMA_READY:
            return
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS qd_asset_catalog_meta (
                    user_id INTEGER NOT NULL DEFAULT 1,
                    item_type VARCHAR(32) NOT NULL,
                    item_id VARCHAR(64) NOT NULL,
                    category VARCHAR(64) NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    is_favorite BOOLEAN NOT NULL DEFAULT FALSE,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMP DEFAULT NOW(),
                    PRIMARY KEY (user_id, item_type, item_id)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_catalog_meta_user ON qd_asset_catalog_meta(user_id)"
            )
            db.commit()
            cur.close()
        _SCHEMA_READY = True


class StrategyCatalogService:
    """Aggregates indicators & strategies with user-defined categories and tags."""

    def _load_meta_map(self, user_id: int) -> Dict[str, Dict[str, Any]]:
        ensure_catalog_schema()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT item_type, item_id, category, tags_json, is_favorite, note, updated_at
                FROM qd_asset_catalog_meta
                WHERE user_id = ?
                """,
                (int(user_id),),
            )
            rows = cur.fetchall() or []
            cur.close()
        meta_map: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            key = f"{r.get('item_type')}:{r.get('item_id')}"
            meta_map[key] = {
                "category": str(r.get("category") or "").strip(),
                "tags": _clean_tags(_json_loads(r.get("tags_json"), [])),
                "is_favorite": bool(r.get("is_favorite", False)),
                "note": str(r.get("note") or ""),
            }
        return meta_map

    def _list_indicators(self, user_id: int) -> List[Dict[str, Any]]:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id, name, description, COALESCE(asset_type, 'indicator') AS asset_type,
                       code, updated_at, created_at
                FROM qd_indicator_codes
                WHERE user_id = ?
                ORDER BY updated_at DESC NULLS LAST, id DESC
                """,
                (int(user_id),),
            )
            rows = cur.fetchall() or []
            cur.close()

        items: List[Dict[str, Any]] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            raw_type = str(r.get("asset_type") or "indicator").strip().lower()
            code = str(r.get("code") or "")
            # Filter out strategy scripts that also live in qd_indicator_codes if strategy_assets already lists them
            is_strategy_code = raw_type in {"script", "strategy", "portfolio_strategy"} or (
                "def initialize(" in code and "def handle_data(" in code
            )
            if is_strategy_code:
                continue
            item_id = str(r.get("id"))
            items.append({
                "key": f"indicator:{item_id}",
                "item_type": "indicator",
                "sub_type": "indicator",
                "item_id": item_id,
                "numeric_id": int(r.get("id") or 0),
                "name": str(r.get("name") or f"指标 #{item_id}"),
                "description": str(r.get("description") or ""),
                "updated_at": r.get("updated_at") or r.get("created_at"),
                "edit_route": "/indicator-ide",
            })
        return items

    def _list_strategies(self, user_id: int) -> List[Dict[str, Any]]:
        try:
            assets = get_strategy_asset_service().list_assets(int(user_id)) or []
        except Exception as exc:
            logger.warning("catalog list strategy assets failed: %s", exc)
            assets = []

        items: List[Dict[str, Any]] = []
        seen = set()
        for a in assets:
            if not isinstance(a, dict):
                continue
            sub_type = str(a.get("asset_type") or "script").strip().lower()
            raw_id = a.get("id") or a.get("asset_id") or a.get("source_id")
            if raw_id is None:
                continue
            item_id = str(raw_id)
            if item_id in seen:
                continue
            seen.add(item_id)
            items.append({
                "key": f"strategy:{item_id}",
                "item_type": "strategy",
                "sub_type": sub_type,
                "item_id": item_id,
                "numeric_id": int(raw_id) if str(raw_id).isdigit() else 0,
                "name": str(a.get("name") or f"策略 #{item_id}"),
                "description": str(a.get("description") or ""),
                "market": str(a.get("market") or ""),
                "symbol": str(a.get("symbol") or ""),
                "timeframe": str(a.get("timeframe") or ""),
                "status": str(a.get("status") or ""),
                "updated_at": a.get("updated_at") or a.get("created_at"),
                "edit_route": "/strategy-ide" if sub_type != "bot" else "/strategy-center",
            })
        return items

    def list_catalog(
        self,
        user_id: int,
        *,
        item_type: str = "all",
        category: str = "",
        tag: str = "",
        favorite_only: bool = False,
        keyword: str = "",
    ) -> Dict[str, Any]:
        ensure_catalog_schema()
        meta_map = self._load_meta_map(user_id)
        all_items = self._list_indicators(user_id) + self._list_strategies(user_id)

        category_counts: Dict[str, int] = {}
        tag_counts: Dict[str, int] = {}
        enriched: List[Dict[str, Any]] = []

        for item in all_items:
            m = meta_map.get(item["key"]) or {}
            cat = m.get("category") or "未分类"
            tags = m.get("tags") or []
            fav = bool(m.get("is_favorite", False))
            note = m.get("note") or ""
            entry = {
                **item,
                "category": cat,
                "tags": tags,
                "is_favorite": fav,
                "note": note,
            }
            enriched.append(entry)
            category_counts[cat] = category_counts.get(cat, 0) + 1
            for t in tags:
                tag_counts[t] = tag_counts.get(t, 0) + 1

        # Sort: favorites first, then updated_at desc
        enriched.sort(
            key=lambda x: (
                0 if x["is_favorite"] else 1,
                str(x.get("updated_at") or ""),
            ),
            reverse=False,
        )
        # Keep favorites first and newest first within each group
        enriched.sort(
            key=lambda x: (
                1 if x["is_favorite"] else 0,
                str(x.get("updated_at") or ""),
            ),
            reverse=True,
        )

        # Apply filters
        filtered = enriched
        itype = (item_type or "all").strip().lower()
        if itype in {"indicator", "strategy"}:
            filtered = [x for x in filtered if x["item_type"] == itype]
        if favorite_only:
            filtered = [x for x in filtered if x["is_favorite"]]
        cat_filter = (category or "").strip()
        if cat_filter and cat_filter != "ALL":
            filtered = [x for x in filtered if x["category"] == cat_filter]
        tag_filter = (tag or "").strip().lower()
        if tag_filter:
            filtered = [
                x for x in filtered
                if any(t.lower() == tag_filter for t in x["tags"])
            ]
        kw = (keyword or "").strip().lower()
        if kw:
            filtered = [
                x for x in filtered
                if kw in x["name"].lower()
                or kw in x["description"].lower()
                or kw in x["note"].lower()
                or kw in x["category"].lower()
                or any(kw in t.lower() for t in x["tags"])
            ]

        all_categories = list(dict.fromkeys([*DEFAULT_CATEGORIES, *sorted(category_counts.keys())]))
        return {
            "items": filtered,
            "counts": {
                "all": len(enriched),
                "indicator": sum(1 for x in enriched if x["item_type"] == "indicator"),
                "strategy": sum(1 for x in enriched if x["item_type"] == "strategy"),
                "favorite": sum(1 for x in enriched if x["is_favorite"]),
            },
            "categories": [
                {"name": c, "count": category_counts.get(c, 0)}
                for c in all_categories
            ],
            "tags": [
                {"name": t, "count": cnt}
                for t, cnt in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
        }

    def save_meta(
        self,
        user_id: int,
        *,
        item_type: str,
        item_id: str,
        category: Optional[str] = None,
        tags: Optional[Any] = None,
        is_favorite: Optional[bool] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        ensure_catalog_schema()
        itype = (item_type or "").strip().lower()
        if itype not in {"indicator", "strategy"}:
            raise ValueError("item_type must be indicator or strategy")
        iid = str(item_id or "").strip()
        if not iid:
            raise ValueError("item_id is required")

        existing = self._load_meta_map(user_id).get(f"{itype}:{iid}") or {
            "category": "",
            "tags": [],
            "is_favorite": False,
            "note": "",
        }
        new_cat = str(category).strip()[:64] if category is not None else existing["category"]
        if new_cat == "未分类":
            new_cat = ""
        new_tags = _clean_tags(tags) if tags is not None else existing["tags"]
        new_fav = bool(is_favorite) if is_favorite is not None else existing["is_favorite"]
        new_note = str(note)[:500] if note is not None else existing["note"]

        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                INSERT INTO qd_asset_catalog_meta (
                    user_id, item_type, item_id, category, tags_json, is_favorite, note, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, NOW())
                ON CONFLICT (user_id, item_type, item_id)
                DO UPDATE SET
                    category = EXCLUDED.category,
                    tags_json = EXCLUDED.tags_json,
                    is_favorite = EXCLUDED.is_favorite,
                    note = EXCLUDED.note,
                    updated_at = NOW()
                """,
                (
                    int(user_id),
                    itype,
                    iid,
                    new_cat,
                    json.dumps(new_tags, ensure_ascii=False),
                    new_fav,
                    new_note,
                ),
            )
            db.commit()
            cur.close()

        return {
            "item_type": itype,
            "item_id": iid,
            "category": new_cat or "未分类",
            "tags": new_tags,
            "is_favorite": new_fav,
            "note": new_note,
        }

    def batch_update_meta(
        self,
        user_id: int,
        *,
        items: List[Dict[str, Any]],
        category: Optional[str] = None,
        add_tags: Optional[Any] = None,
    ) -> int:
        ensure_catalog_schema()
        meta_map = self._load_meta_map(user_id)
        extra_tags = _clean_tags(add_tags) if add_tags is not None else []
        updated = 0
        for it in items or []:
            itype = str(it.get("item_type") or "").strip().lower()
            iid = str(it.get("item_id") or "").strip()
            if itype not in {"indicator", "strategy"} or not iid:
                continue
            existing = meta_map.get(f"{itype}:{iid}") or {"tags": []}
            merged_tags = _clean_tags([*(existing.get("tags") or []), *extra_tags]) if extra_tags else None
            self.save_meta(
                user_id,
                item_type=itype,
                item_id=iid,
                category=category,
                tags=merged_tags,
            )
            updated += 1
        return updated
