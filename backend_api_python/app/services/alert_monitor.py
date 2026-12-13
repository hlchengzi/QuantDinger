"""Multi-symbol market alert & strategy monitoring service.

Supports:
- Price conditions (above/below target, % change, volume spike)
- Built-in technical indicators (RSI, MACD, MA/EMA cross, Bollinger Bands)
- User custom indicator / strategy scripts (from ``qd_indicator_codes``)
- Multi-channel delivery: Feishu bot, WeCom bot (WeChat plugin), ServerChan / PushPlus (personal WeChat), browser in-app, webhook
- Background scheduler worker that evaluates due tasks and logs every trigger.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from app.services.kline import KlineService
from app.services.signal_notifier import SignalNotifier
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.safe_exec import safe_exec_indicator_isolated

logger = get_logger(__name__)

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = False
_WORKER_LOCK = threading.Lock()
_WORKER_STARTED = False

VALID_TIMEFRAMES = {"1m", "5m", "15m", "30m", "1H", "4H", "1D", "1W"}
VALID_CHANNELS = {"feishu", "wecom", "wechat_push", "browser", "webhook"}

# How often (seconds) each timeframe should be checked by the background worker
CHECK_INTERVAL_SECONDS = {
    "1m": 30,
    "5m": 45,
    "15m": 60,
    "30m": 90,
    "1H": 120,
    "4H": 300,
    "1D": 300,
    "1W": 600,
}


def _now_utc() -> datetime:
    return datetime.utcnow()


def _now_bjt_str() -> str:
    bjt = datetime.now(timezone(timedelta(hours=8)))
    return bjt.strftime("%Y-%m-%d %H:%M:%S")


def _json_loads(raw: Any, fallback: Any) -> Any:
    if raw is None:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except Exception:
        return fallback


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def _fmt_num(val: Any, decimals: int = 4) -> str:
    f = _safe_float(val, float("nan"))
    if not math.isfinite(f):
        return "-"
    if abs(f) >= 1000:
        return f"{f:,.2f}"
    if abs(f) >= 1:
        return f"{f:.{min(decimals, 4)}f}".rstrip("0").rstrip(".")
    return f"{f:.6f}".rstrip("0").rstrip(".")


def ensure_alert_monitor_schema() -> None:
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
                CREATE TABLE IF NOT EXISTS qd_alert_monitors (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL DEFAULT 1,
                    name VARCHAR(160) NOT NULL DEFAULT '',
                    market VARCHAR(32) NOT NULL DEFAULT 'USStock',
                    symbol VARCHAR(64) NOT NULL,
                    symbol_name VARCHAR(160) NOT NULL DEFAULT '',
                    timeframe VARCHAR(16) NOT NULL DEFAULT '15m',
                    extended_hours BOOLEAN NOT NULL DEFAULT TRUE,
                    condition_type VARCHAR(32) NOT NULL DEFAULT 'price',
                    condition_config TEXT NOT NULL DEFAULT '{}',
                    channels TEXT NOT NULL DEFAULT '["browser"]',
                    targets_json TEXT NOT NULL DEFAULT '{}',
                    cooldown_minutes INTEGER NOT NULL DEFAULT 30,
                    trigger_once BOOLEAN NOT NULL DEFAULT FALSE,
                    status VARCHAR(16) NOT NULL DEFAULT 'running',
                    last_checked_at TIMESTAMP NULL,
                    next_check_at TIMESTAMP NULL,
                    last_triggered_at TIMESTAMP NULL,
                    last_trigger_bar VARCHAR(64) NOT NULL DEFAULT '',
                    last_value_summary TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    trigger_count INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT NOW(),
                    updated_at TIMESTAMP DEFAULT NOW()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_monitors_user ON qd_alert_monitors(user_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_monitors_status_next ON qd_alert_monitors(status, next_check_at)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS qd_alert_monitor_logs (
                    id SERIAL PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 1,
                    task_name VARCHAR(160) NOT NULL DEFAULT '',
                    market VARCHAR(32) NOT NULL DEFAULT '',
                    symbol VARCHAR(64) NOT NULL DEFAULT '',
                    timeframe VARCHAR(16) NOT NULL DEFAULT '',
                    trigger_price DOUBLE PRECISION DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    delivery_json TEXT NOT NULL DEFAULT '{}',
                    triggered_at TIMESTAMP DEFAULT NOW()
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_logs_user_time ON qd_alert_monitor_logs(user_id, triggered_at DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_alert_logs_task ON qd_alert_monitor_logs(task_id)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS qd_alert_channel_profiles (
                    user_id INTEGER PRIMARY KEY,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TIMESTAMP DEFAULT NOW()
                )
                """
            )
            db.commit()
            cur.close()
        _SCHEMA_READY = True


def _normalize_timeframe(tf: str) -> str:
    raw = str(tf or "15m").strip()
    aliases = {
        "1h": "1H",
        "4h": "4H",
        "1d": "1D",
        "1w": "1W",
        "60m": "1H",
    }
    norm = aliases.get(raw.lower(), raw)
    return norm if norm in VALID_TIMEFRAMES else "15m"


def _compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / max(1, period), adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / max(1, period), adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def _compute_macd(
    close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    ema_fast = close.ewm(span=max(1, fast), adjust=False).mean()
    ema_slow = close.ewm(span=max(2, slow), adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=max(1, signal), adjust=False).mean()
    hist = (dif - dea) * 2.0
    return dif, dea, hist


class AlertMonitorService:
    """CRUD, condition evaluation, channel delivery, and history for alert monitors."""

    def __init__(self) -> None:
        self.kline = KlineService()
        self.notifier = SignalNotifier()

    # ------------------------------------------------------------------
    # Channel Profile (default Feishu / WeCom / WeChat Push / Webhook)
    # ------------------------------------------------------------------
    def get_channel_profile(self, user_id: int) -> Dict[str, Any]:
        ensure_alert_monitor_schema()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT config_json FROM qd_alert_channel_profiles WHERE user_id = ?",
                (int(user_id),),
            )
            row = cur.fetchone()
            cur.close()
        cfg = _json_loads(row.get("config_json") if isinstance(row, dict) else (row[0] if row else "{}"), {})
        if not isinstance(cfg, dict):
            cfg = {}
        return {
            "default_channels": cfg.get("default_channels") if isinstance(cfg.get("default_channels"), list) else ["browser"],
            "feishu_webhook": str(cfg.get("feishu_webhook") or "").strip(),
            "feishu_secret": str(cfg.get("feishu_secret") or "").strip(),
            "wecom_webhook": str(cfg.get("wecom_webhook") or "").strip(),
            "wechat_push_provider": str(cfg.get("wechat_push_provider") or "serverchan").strip().lower(),
            "wechat_push_token": str(cfg.get("wechat_push_token") or "").strip(),
            "webhook_url": str(cfg.get("webhook_url") or "").strip(),
            "webhook_secret": str(cfg.get("webhook_secret") or "").strip(),
        }

    def save_channel_profile(self, user_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        ensure_alert_monitor_schema()
        existing = self.get_channel_profile(user_id)
        channels = payload.get("default_channels", existing["default_channels"])
        if not isinstance(channels, list):
            channels = ["browser"]
        clean_channels = [str(c).strip().lower() for c in channels if str(c).strip().lower() in VALID_CHANNELS]
        if not clean_channels:
            clean_channels = ["browser"]

        def _keep_or_set(key: str) -> str:
            if key not in payload:
                return existing.get(key, "")
            return str(payload.get(key) or "").strip()

        provider = _keep_or_set("wechat_push_provider").lower()
        if provider not in {"serverchan", "pushplus"}:
            provider = "serverchan"

        cfg = {
            "default_channels": clean_channels,
            "feishu_webhook": _keep_or_set("feishu_webhook"),
            "feishu_secret": _keep_or_set("feishu_secret"),
            "wecom_webhook": _keep_or_set("wecom_webhook"),
            "wechat_push_provider": provider,
            "wechat_push_token": _keep_or_set("wechat_push_token"),
            "webhook_url": _keep_or_set("webhook_url"),
            "webhook_secret": _keep_or_set("webhook_secret"),
        }
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                INSERT INTO qd_alert_channel_profiles (user_id, config_json, updated_at)
                VALUES (?, ?, NOW())
                ON CONFLICT (user_id)
                DO UPDATE SET config_json = EXCLUDED.config_json, updated_at = NOW()
                """,
                (int(user_id), _json_dumps(cfg)),
            )
            db.commit()
            cur.close()
        return cfg

    def test_channels(self, user_id: int, payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        profile = self.get_channel_profile(user_id)
        merged = {**profile, **(payload.get("targets") or {})}
        for key in (
            "feishu_webhook",
            "feishu_secret",
            "wecom_webhook",
            "wechat_push_provider",
            "wechat_push_token",
            "webhook_url",
            "webhook_secret",
        ):
            if key in payload and payload.get(key) is not None:
                merged[key] = str(payload.get(key) or "").strip()

        channels = payload.get("channels") or merged.get("default_channels") or ["browser"]
        if isinstance(channels, str):
            channels = [channels]
        clean_channels = [str(c).strip().lower() for c in channels if str(c).strip().lower() in VALID_CHANNELS]
        if not clean_channels:
            clean_channels = ["browser"]

        now_str = _now_bjt_str()
        title = "QuantDinger 提醒通道测试"
        md = (
            f"**状态**：推送通道配置成功\n"
            f"**时间**：{now_str} (北京时间)\n"
            f"**说明**：当您创建的股票或加密货币监控任务达到触发条件时，系统将通过此通道实时提醒。"
        )
        return self._deliver_all(
            user_id=user_id,
            channels=clean_channels,
            targets=merged,
            title=title,
            markdown_content=md,
            plain_content=f"{title}\n时间: {now_str}\n推送通道配置成功，监控条件触发时将自动推送到这里。",
            header_color="green",
            symbol="TEST",
            extra_payload={"event": "qd.alert_monitor.test", "time": now_str},
        )

    # ------------------------------------------------------------------
    # Custom Indicator List Helper
    # ------------------------------------------------------------------
    def list_custom_indicators(self, user_id: int) -> List[Dict[str, Any]]:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id, name, description, COALESCE(asset_type, 'indicator') AS asset_type, code, updated_at
                FROM qd_indicator_codes
                WHERE user_id = ?
                ORDER BY updated_at DESC NULLS LAST, id DESC
                LIMIT 100
                """,
                (int(user_id),),
            )
            rows = cur.fetchall() or []
            cur.close()
        items = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            raw_type = str(r.get("asset_type") or "indicator").strip().lower()
            code = str(r.get("code") or "")
            if raw_type in {"script", "strategy", "portfolio_strategy"} or ("def initialize(" in code and "def handle_data(" in code):
                continue
            items.append({
                "id": int(r.get("id") or 0),
                "name": str(r.get("name") or ""),
                "description": str(r.get("description") or ""),
            })
        return items

    # ------------------------------------------------------------------
    # Task CRUD
    # ------------------------------------------------------------------
    def _row_to_dict(self, row: Any) -> Dict[str, Any]:
        if not row:
            return {}
        d = dict(row) if isinstance(row, dict) else {}
        return {
            "id": int(d.get("id") or 0),
            "user_id": int(d.get("user_id") or 1),
            "name": str(d.get("name") or ""),
            "market": str(d.get("market") or "USStock"),
            "symbol": str(d.get("symbol") or ""),
            "symbol_name": str(d.get("symbol_name") or ""),
            "timeframe": str(d.get("timeframe") or "15m"),
            "extended_hours": bool(d.get("extended_hours", True)),
            "condition_type": str(d.get("condition_type") or "price"),
            "condition_config": _json_loads(d.get("condition_config"), {}),
            "channels": _json_loads(d.get("channels"), ["browser"]),
            "targets": _json_loads(d.get("targets_json"), {}),
            "cooldown_minutes": int(d.get("cooldown_minutes") or 30),
            "trigger_once": bool(d.get("trigger_once", False)),
            "status": str(d.get("status") or "running"),
            "last_checked_at": d.get("last_checked_at"),
            "next_check_at": d.get("next_check_at"),
            "last_triggered_at": d.get("last_triggered_at"),
            "last_trigger_bar": str(d.get("last_trigger_bar") or ""),
            "last_value_summary": str(d.get("last_value_summary") or ""),
            "last_error": str(d.get("last_error") or ""),
            "trigger_count": int(d.get("trigger_count") or 0),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
        }

    def _sanitize_task_payload(self, user_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        market = str(payload.get("market") or "USStock").strip() or "USStock"
        symbol = str(payload.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError("标的 Symbol 不能为空")
        symbol_name = str(payload.get("symbol_name") or "").strip()
        timeframe = _normalize_timeframe(payload.get("timeframe") or "15m")
        extended_hours = bool(payload.get("extended_hours", market == "USStock"))

        condition_type = str(payload.get("condition_type") or "price").strip().lower()
        if condition_type not in {"price", "builtin_indicator", "custom_indicator"}:
            raise ValueError("不支持的监控条件类型")

        cfg = payload.get("condition_config")
        if not isinstance(cfg, dict):
            cfg = {}
        cfg = self._validate_condition_config(condition_type, cfg)

        name = str(payload.get("name") or "").strip()
        if not name:
            name = f"{symbol} {self._describe_condition(condition_type, cfg)}"

        raw_channels = payload.get("channels")
        if not isinstance(raw_channels, list) or not raw_channels:
            profile = self.get_channel_profile(user_id)
            raw_channels = profile.get("default_channels") or ["browser"]
        channels = [str(c).strip().lower() for c in raw_channels if str(c).strip().lower() in VALID_CHANNELS]
        if not channels:
            channels = ["browser"]

        targets = payload.get("targets") if isinstance(payload.get("targets"), dict) else {}
        cooldown = max(1, min(1440, int(payload.get("cooldown_minutes") or 30)))
        trigger_once = bool(payload.get("trigger_once", False))
        status = str(payload.get("status") or "running").strip().lower()
        if status not in {"running", "paused"}:
            status = "running"

        return {
            "name": name[:160],
            "market": market,
            "symbol": symbol,
            "symbol_name": symbol_name[:160],
            "timeframe": timeframe,
            "extended_hours": extended_hours,
            "condition_type": condition_type,
            "condition_config": cfg,
            "channels": channels,
            "targets": targets,
            "cooldown_minutes": cooldown,
            "trigger_once": trigger_once,
            "status": status,
        }

    def _validate_condition_config(self, condition_type: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        if condition_type == "price":
            rule = str(cfg.get("rule") or "price_above").strip().lower()
            if rule not in {"price_above", "price_below", "pct_change_up", "pct_change_down", "volume_spike"}:
                raise ValueError(f"不支持的价格规则: {rule}")
            if rule in {"price_above", "price_below"}:
                target = _safe_float(cfg.get("target_price"), 0.0)
                if target <= 0:
                    raise ValueError("目标价格必须大于 0")
                return {"rule": rule, "target_price": target}
            if rule in {"pct_change_up", "pct_change_down"}:
                pct = _safe_float(cfg.get("threshold_pct"), 0.0)
                if pct <= 0:
                    raise ValueError("涨跌幅阈值必须大于 0")
                return {"rule": rule, "threshold_pct": pct}
            mult = max(1.1, _safe_float(cfg.get("volume_multiplier"), 2.0))
            period = max(3, min(120, int(cfg.get("volume_period") or 20)))
            return {"rule": rule, "volume_multiplier": mult, "volume_period": period}

        if condition_type == "builtin_indicator":
            rule = str(cfg.get("rule") or "rsi_oversold").strip().lower()
            valid = {
                "rsi_overbought",
                "rsi_oversold",
                "macd_golden_cross",
                "macd_death_cross",
                "ma_golden_cross",
                "ma_death_cross",
                "boll_upper_break",
                "boll_lower_break",
            }
            if rule not in valid:
                raise ValueError(f"不支持的指标规则: {rule}")
            if rule in {"rsi_overbought", "rsi_oversold"}:
                period = max(2, min(100, int(cfg.get("period") or 14)))
                default_th = 70.0 if rule == "rsi_overbought" else 30.0
                threshold = _safe_float(cfg.get("threshold"), default_th)
                return {"rule": rule, "period": period, "threshold": threshold}
            if rule in {"macd_golden_cross", "macd_death_cross"}:
                fast = max(2, min(100, int(cfg.get("fast") or 12)))
                slow = max(fast + 1, min(200, int(cfg.get("slow") or 26)))
                signal = max(2, min(60, int(cfg.get("signal") or 9)))
                return {"rule": rule, "fast": fast, "slow": slow, "signal": signal}
            if rule in {"ma_golden_cross", "ma_death_cross"}:
                ma_type = str(cfg.get("ma_type") or "EMA").strip().upper()
                if ma_type not in {"MA", "EMA"}:
                    ma_type = "EMA"
                fast = max(2, min(120, int(cfg.get("fast") or 5)))
                slow = max(fast + 1, min(300, int(cfg.get("slow") or 20)))
                return {"rule": rule, "ma_type": ma_type, "fast": fast, "slow": slow}
            period = max(5, min(120, int(cfg.get("period") or 20)))
            std_dev = max(0.5, min(5.0, _safe_float(cfg.get("std_dev"), 2.0)))
            return {"rule": rule, "period": period, "std_dev": std_dev}

        # custom_indicator
        indicator_id = int(cfg.get("indicator_id") or 0)
        if indicator_id <= 0:
            raise ValueError("请选择一个自定义指标或策略脚本")
        return {
            "indicator_id": indicator_id,
            "indicator_name": str(cfg.get("indicator_name") or "").strip(),
            "signal_filter": str(cfg.get("signal_filter") or "all").strip().lower(),  # all | buy | sell
        }

    def _describe_condition(self, condition_type: str, cfg: Dict[str, Any]) -> str:
        if condition_type == "price":
            rule = cfg.get("rule")
            if rule == "price_above":
                return f"价格上穿 {_fmt_num(cfg.get('target_price'))}"
            if rule == "price_below":
                return f"价格跌破 {_fmt_num(cfg.get('target_price'))}"
            if rule == "pct_change_up":
                return f"单根涨幅 ≥ {cfg.get('threshold_pct')}%"
            if rule == "pct_change_down":
                return f"单根跌幅 ≥ {cfg.get('threshold_pct')}%"
            if rule == "volume_spike":
                return f"放量 ≥ {cfg.get('volume_multiplier')}x 均量"
        if condition_type == "builtin_indicator":
            rule = cfg.get("rule")
            if rule == "rsi_overbought":
                return f"RSI({cfg.get('period', 14)}) 超买 ≥ {cfg.get('threshold', 70)}"
            if rule == "rsi_oversold":
                return f"RSI({cfg.get('period', 14)}) 超卖 ≤ {cfg.get('threshold', 30)}"
            if rule == "macd_golden_cross":
                return f"MACD({cfg.get('fast', 12)},{cfg.get('slow', 26)},{cfg.get('signal', 9)}) 金叉"
            if rule == "macd_death_cross":
                return f"MACD({cfg.get('fast', 12)},{cfg.get('slow', 26)},{cfg.get('signal', 9)}) 死叉"
            if rule == "ma_golden_cross":
                return f"{cfg.get('ma_type', 'EMA')}({cfg.get('fast', 5)}/{cfg.get('slow', 20)}) 金叉"
            if rule == "ma_death_cross":
                return f"{cfg.get('ma_type', 'EMA')}({cfg.get('fast', 5)}/{cfg.get('slow', 20)}) 死叉"
            if rule == "boll_upper_break":
                return f"布林带({cfg.get('period', 20)}) 突破上轨"
            if rule == "boll_lower_break":
                return f"布林带({cfg.get('period', 20)}) 跌破下轨"
        if condition_type == "custom_indicator":
            ind_name = cfg.get("indicator_name") or f"指标#{cfg.get('indicator_id')}"
            sf = cfg.get("signal_filter") or "all"
            sf_text = {"buy": "买入信号", "sell": "卖出信号"}.get(sf, "任意信号")
            return f"{ind_name} ({sf_text})"
        return "监控条件"

    def list_tasks(self, user_id: int) -> List[Dict[str, Any]]:
        ensure_alert_monitor_schema()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT * FROM qd_alert_monitors
                WHERE user_id = ?
                ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, id DESC
                """,
                (int(user_id),),
            )
            rows = cur.fetchall() or []
            cur.close()
        return [self._row_to_dict(r) for r in rows]

    def get_task(self, user_id: int, task_id: int) -> Optional[Dict[str, Any]]:
        ensure_alert_monitor_schema()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT * FROM qd_alert_monitors WHERE id = ? AND user_id = ?",
                (int(task_id), int(user_id)),
            )
            row = cur.fetchone()
            cur.close()
        return self._row_to_dict(row) if row else None

    def create_task(self, user_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        ensure_alert_monitor_schema()
        data = self._sanitize_task_payload(user_id, payload)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                INSERT INTO qd_alert_monitors (
                    user_id, name, market, symbol, symbol_name, timeframe, extended_hours,
                    condition_type, condition_config, channels, targets_json,
                    cooldown_minutes, trigger_once, status, next_check_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW(), NOW(), NOW())
                RETURNING *
                """,
                (
                    int(user_id),
                    data["name"],
                    data["market"],
                    data["symbol"],
                    data["symbol_name"],
                    data["timeframe"],
                    data["extended_hours"],
                    data["condition_type"],
                    _json_dumps(data["condition_config"]),
                    _json_dumps(data["channels"]),
                    _json_dumps(data["targets"]),
                    data["cooldown_minutes"],
                    data["trigger_once"],
                    data["status"],
                ),
            )
            row = cur.fetchone()
            db.commit()
            cur.close()
        return self._row_to_dict(row)

    def update_task(self, user_id: int, task_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        ensure_alert_monitor_schema()
        existing = self.get_task(user_id, task_id)
        if not existing:
            raise ValueError("监控任务不存在")
        data = self._sanitize_task_payload(user_id, payload)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                UPDATE qd_alert_monitors
                SET name = ?, market = ?, symbol = ?, symbol_name = ?, timeframe = ?,
                    extended_hours = ?, condition_type = ?, condition_config = ?,
                    channels = ?, targets_json = ?, cooldown_minutes = ?, trigger_once = ?,
                    status = ?, next_check_at = NOW(), last_error = '', updated_at = NOW()
                WHERE id = ? AND user_id = ?
                RETURNING *
                """,
                (
                    data["name"],
                    data["market"],
                    data["symbol"],
                    data["symbol_name"],
                    data["timeframe"],
                    data["extended_hours"],
                    data["condition_type"],
                    _json_dumps(data["condition_config"]),
                    _json_dumps(data["channels"]),
                    _json_dumps(data["targets"]),
                    data["cooldown_minutes"],
                    data["trigger_once"],
                    data["status"],
                    int(task_id),
                    int(user_id),
                ),
            )
            row = cur.fetchone()
            db.commit()
            cur.close()
        return self._row_to_dict(row)

    def delete_task(self, user_id: int, task_id: int) -> None:
        ensure_alert_monitor_schema()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "DELETE FROM qd_alert_monitors WHERE id = ? AND user_id = ?",
                (int(task_id), int(user_id)),
            )
            db.commit()
            cur.close()

    def set_status(self, user_id: int, task_id: int, status: str) -> Dict[str, Any]:
        ensure_alert_monitor_schema()
        norm = "running" if str(status or "").strip().lower() == "running" else "paused"
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                UPDATE qd_alert_monitors
                SET status = ?, next_check_at = NOW(), updated_at = NOW()
                WHERE id = ? AND user_id = ?
                RETURNING *
                """,
                (norm, int(task_id), int(user_id)),
            )
            row = cur.fetchone()
            db.commit()
            cur.close()
        if not row:
            raise ValueError("监控任务不存在")
        return self._row_to_dict(row)

    def list_logs(
        self,
        user_id: int,
        task_id: Optional[int] = None,
        source: str = "all",
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        ensure_alert_monitor_schema()
        lim = max(1, min(200, int(limit or 80)))
        src_filter = (source or "all").strip().lower()
        out: List[Dict[str, Any]] = []

        # 1. Alert monitor & custom indicator monitor logs
        if src_filter in {"all", "alert_monitor", "indicator"}:
            with get_db_connection() as db:
                cur = db.cursor()
                if task_id:
                    cur.execute(
                        """
                        SELECT l.*, m.condition_type
                        FROM qd_alert_monitor_logs l
                        LEFT JOIN qd_alert_monitors m ON m.id = l.task_id
                        WHERE l.user_id = ? AND l.task_id = ?
                        ORDER BY l.triggered_at DESC, l.id DESC
                        LIMIT ?
                        """,
                        (int(user_id), int(task_id), lim),
                    )
                else:
                    cur.execute(
                        """
                        SELECT l.*, m.condition_type
                        FROM qd_alert_monitor_logs l
                        LEFT JOIN qd_alert_monitors m ON m.id = l.task_id
                        WHERE l.user_id = ?
                        ORDER BY l.triggered_at DESC, l.id DESC
                        LIMIT ?
                        """,
                        (int(user_id), lim),
                    )
                rows = cur.fetchall() or []
                cur.close()
            for r in rows:
                d = dict(r) if isinstance(r, dict) else {}
                ctype = str(d.get("condition_type") or "")
                log_source = "indicator" if ctype == "custom_indicator" else "alert_monitor"
                if src_filter != "all" and log_source != src_filter:
                    continue
                out.append({
                    "id": f"am-{int(d.get('id') or 0)}",
                    "source": log_source,
                    "task_id": int(d.get("task_id") or 0),
                    "task_name": str(d.get("task_name") or ""),
                    "market": str(d.get("market") or ""),
                    "symbol": str(d.get("symbol") or ""),
                    "timeframe": str(d.get("timeframe") or ""),
                    "trigger_price": _safe_float(d.get("trigger_price"), 0.0),
                    "summary": str(d.get("summary") or ""),
                    "detail": _json_loads(d.get("detail_json"), {}),
                    "delivery": _json_loads(d.get("delivery_json"), {}),
                    "triggered_at": d.get("triggered_at"),
                })

        # 2. Live/signal-only strategy & indicator-IDE notifications (qd_strategy_notifications)
        if not task_id and src_filter in {"all", "strategy", "indicator"}:
            try:
                with get_db_connection() as db:
                    cur = db.cursor()
                    cur.execute(
                        """
                        SELECT id, strategy_id, symbol, signal_type, channels, title, message, payload_json, created_at
                        FROM qd_strategy_notifications
                        WHERE user_id = ?
                          AND COALESCE(signal_type, '') <> 'alert_monitor'
                        ORDER BY created_at DESC, id DESC
                        LIMIT ?
                        """,
                        (int(user_id), lim),
                    )
                    srows = cur.fetchall() or []
                    cur.close()
                for r in srows:
                    d = dict(r) if isinstance(r, dict) else {}
                    sig_type = str(d.get("signal_type") or "")
                    is_ind = sig_type == "indicator_signal"
                    log_source = "indicator" if is_ind else "strategy"
                    if src_filter != "all" and log_source != src_filter:
                        continue
                    payload = _json_loads(d.get("payload_json"), {})
                    if not isinstance(payload, dict):
                        payload = {}
                    delivery = payload.get("delivery_results")
                    if not isinstance(delivery, dict):
                        ch_list = [c.strip() for c in str(d.get("channels") or "").split(",") if c.strip()]
                        delivery = {c: {"ok": True, "error": ""} for c in ch_list}
                    inst = payload.get("instrument") if isinstance(payload.get("instrument"), dict) else {}
                    order = payload.get("order") if isinstance(payload.get("order"), dict) else {}
                    out.append({
                        "id": f"sn-{int(d.get('id') or 0)}",
                        "source": log_source,
                        "task_id": int(d.get("strategy_id") or 0),
                        "task_name": str(d.get("title") or sig_type or "策略信号提醒"),
                        "market": str(inst.get("market") or ""),
                        "symbol": str(d.get("symbol") or inst.get("symbol") or ""),
                        "timeframe": str(inst.get("timeframe") or ""),
                        "trigger_price": _safe_float(order.get("ref_price"), 0.0),
                        "summary": str(d.get("message") or d.get("title") or ""),
                        "detail": payload,
                        "delivery": delivery,
                        "triggered_at": d.get("created_at"),
                    })
            except Exception as exc:
                logger.warning("list strategy notifications merge skipped: %s", exc)

        out.sort(key=lambda item: str(item.get("triggered_at") or ""), reverse=True)
        return out[:lim]

    # ------------------------------------------------------------------
    # Evaluation Engine
    # ------------------------------------------------------------------
    def _load_task_by_id(self, task_id: int) -> Optional[Dict[str, Any]]:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM qd_alert_monitors WHERE id = ?", (int(task_id),))
            row = cur.fetchone()
            cur.close()
        return self._row_to_dict(row) if row else None

    def evaluate_task(self, task_id: int, *, manual: bool = False, force_notify: bool = False) -> Dict[str, Any]:
        ensure_alert_monitor_schema()
        task = self._load_task_by_id(task_id)
        if not task:
            raise ValueError("监控任务不存在")

        now = _now_utc()
        interval_sec = CHECK_INTERVAL_SECONDS.get(task["timeframe"], 60)
        next_check = now + timedelta(seconds=interval_sec)

        try:
            bars = self.kline.get_kline(
                market=task["market"],
                symbol=task["symbol"],
                timeframe=task["timeframe"],
                limit=160,
                include_prepost=bool(task["extended_hours"]) if task["market"] == "USStock" else False,
                session="all" if (task["market"] == "USStock" and task["extended_hours"]) else None,
            )
            if not bars or len(bars) < 3:
                raise ValueError(f"暂未获取到 {task['market']}:{task['symbol']} 的有效 K 线数据")

            df = pd.DataFrame(bars)
            for col in ("open", "high", "low", "close", "volume"):
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0)
            df = df.dropna(subset=["close"]).reset_index(drop=True)
            if len(df) < 3:
                raise ValueError("有效 K 线数量不足")

            triggered, reason, metrics, side = self._evaluate_condition(task, df)
            latest_price = _safe_float(df["close"].iloc[-1], 0.0)
            latest_bar_ts = str(df["time"].iloc[-1]) if "time" in df.columns else str(len(df))
            value_summary = metrics.get("summary") or f"现价 {_fmt_num(latest_price)}"

            delivery_result: Dict[str, Any] = {}
            notified = False
            skipped_reason = ""

            should_notify = bool(triggered or force_notify)
            if should_notify and not force_notify:
                # Cooldown & same-bar deduplication
                last_trig_at = task.get("last_triggered_at")
                if isinstance(last_trig_at, str):
                    try:
                        last_trig_at = datetime.fromisoformat(last_trig_at.replace("Z", "+00:00")).replace(tzinfo=None)
                    except Exception:
                        last_trig_at = None
                elif isinstance(last_trig_at, datetime) and last_trig_at.tzinfo is not None:
                    last_trig_at = last_trig_at.astimezone(timezone.utc).replace(tzinfo=None)

                cooldown = max(1, int(task.get("cooldown_minutes") or 30))
                if not manual and task.get("last_trigger_bar") == latest_bar_ts:
                    should_notify = False
                    skipped_reason = "same_bar_already_notified"
                elif not manual and last_trig_at and (now - last_trig_at).total_seconds() < cooldown * 60:
                    should_notify = False
                    skipped_reason = "in_cooldown"

            if should_notify:
                delivery_result = self._notify_task(
                    task=task,
                    price=latest_price,
                    reason=reason or (f"手动测试推送（当前状态：{value_summary}）"),
                    value_summary=value_summary,
                    side=side,
                )
                notified = True
                self._insert_log(
                    task=task,
                    price=latest_price,
                    summary=reason or f"手动测试推送 ({value_summary})",
                    detail=metrics,
                    delivery=delivery_result,
                )

            new_status = task["status"]
            if notified and triggered and task.get("trigger_once"):
                new_status = "paused"

            with get_db_connection() as db:
                cur = db.cursor()
                if notified:
                    cur.execute(
                        """
                        UPDATE qd_alert_monitors
                        SET last_checked_at = NOW(),
                            next_check_at = ?,
                            last_triggered_at = NOW(),
                            last_trigger_bar = ?,
                            last_value_summary = ?,
                            last_error = '',
                            trigger_count = COALESCE(trigger_count, 0) + 1,
                            status = ?,
                            updated_at = NOW()
                        WHERE id = ?
                        """,
                        (next_check, latest_bar_ts, value_summary[:300], new_status, int(task_id)),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE qd_alert_monitors
                        SET last_checked_at = NOW(),
                            next_check_at = ?,
                            last_value_summary = ?,
                            last_error = '',
                            updated_at = NOW()
                        WHERE id = ?
                        """,
                        (next_check, value_summary[:300], int(task_id)),
                    )
                db.commit()
                cur.close()

            return {
                "task_id": task_id,
                "triggered": triggered,
                "notified": notified,
                "skipped_reason": skipped_reason,
                "price": latest_price,
                "reason": reason,
                "summary": value_summary,
                "metrics": metrics,
                "delivery": delivery_result,
                "status": new_status,
            }
        except Exception as exc:
            err_msg = str(exc)[:300]
            logger.warning("alert_monitor evaluate_task failed id=%s: %s", task_id, err_msg)
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    UPDATE qd_alert_monitors
                    SET last_checked_at = NOW(),
                        next_check_at = ?,
                        last_error = ?,
                        updated_at = NOW()
                    WHERE id = ?
                    """,
                    (next_check, err_msg, int(task_id)),
                )
                db.commit()
                cur.close()
            return {
                "task_id": task_id,
                "triggered": False,
                "notified": False,
                "error": err_msg,
            }

    def _evaluate_condition(
        self, task: Dict[str, Any], df: pd.DataFrame
    ) -> Tuple[bool, str, Dict[str, Any], str]:
        ctype = task["condition_type"]
        cfg = task["condition_config"] or {}
        close = df["close"]
        curr_close = _safe_float(close.iloc[-1])
        prev_close = _safe_float(close.iloc[-2])

        if ctype == "price":
            rule = cfg.get("rule", "price_above")
            if rule == "price_above":
                target = _safe_float(cfg.get("target_price"))
                hit = curr_close >= target
                return (
                    hit,
                    f"现价 {_fmt_num(curr_close)} 已达到/上穿目标价 {_fmt_num(target)}" if hit else "",
                    {"price": curr_close, "target": target, "summary": f"现价 {_fmt_num(curr_close)} / 目标 ≥ {_fmt_num(target)}"},
                    "bullish",
                )
            if rule == "price_below":
                target = _safe_float(cfg.get("target_price"))
                hit = curr_close <= target
                return (
                    hit,
                    f"现价 {_fmt_num(curr_close)} 已跌至/跌破目标价 {_fmt_num(target)}" if hit else "",
                    {"price": curr_close, "target": target, "summary": f"现价 {_fmt_num(curr_close)} / 目标 ≤ {_fmt_num(target)}"},
                    "bearish",
                )
            if rule in {"pct_change_up", "pct_change_down"}:
                pct_th = _safe_float(cfg.get("threshold_pct"), 3.0)
                bar_open = _safe_float(df["open"].iloc[-1], prev_close) or prev_close
                pct = ((curr_close - bar_open) / bar_open * 100.0) if bar_open > 0 else 0.0
                if rule == "pct_change_up":
                    hit = pct >= pct_th
                    return (
                        hit,
                        f"当前 K 线涨幅 {pct:+.2f}% 超过阈值 +{pct_th:.2f}%（现价 {_fmt_num(curr_close)}）" if hit else "",
                        {"price": curr_close, "pct": round(pct, 2), "summary": f"现价 {_fmt_num(curr_close)} · 涨幅 {pct:+.2f}%"},
                        "bullish",
                    )
                hit = pct <= -pct_th
                return (
                    hit,
                    f"当前 K 线跌幅 {pct:+.2f}% 超过阈值 -{pct_th:.2f}%（现价 {_fmt_num(curr_close)}）" if hit else "",
                    {"price": curr_close, "pct": round(pct, 2), "summary": f"现价 {_fmt_num(curr_close)} · 跌幅 {pct:+.2f}%"},
                    "bearish",
                )
            if rule == "volume_spike":
                mult = _safe_float(cfg.get("volume_multiplier"), 2.0)
                period = max(3, int(cfg.get("volume_period") or 20))
                vol = df["volume"]
                curr_vol = _safe_float(vol.iloc[-1])
                avg_vol = _safe_float(vol.iloc[-(period + 1):-1].mean()) if len(vol) > period else _safe_float(vol.iloc[:-1].mean())
                ratio = (curr_vol / avg_vol) if avg_vol > 0 else 0.0
                hit = avg_vol > 0 and ratio >= mult
                return (
                    hit,
                    f"成交量放大至 {ratio:.2f} 倍均量（阈值 {mult:.1f}x，现价 {_fmt_num(curr_close)}）" if hit else "",
                    {"price": curr_close, "vol_ratio": round(ratio, 2), "summary": f"现价 {_fmt_num(curr_close)} · 量比 {ratio:.2f}x"},
                    "neutral",
                )

        if ctype == "builtin_indicator":
            rule = cfg.get("rule", "rsi_oversold")
            if rule in {"rsi_overbought", "rsi_oversold"}:
                period = int(cfg.get("period") or 14)
                th = _safe_float(cfg.get("threshold"), 70.0 if rule == "rsi_overbought" else 30.0)
                rsi_s = _compute_rsi(close, period)
                curr_rsi = _safe_float(rsi_s.iloc[-1], 50.0)
                if rule == "rsi_overbought":
                    hit = curr_rsi >= th
                    return (
                        hit,
                        f"RSI({period}) = {curr_rsi:.2f} ≥ {th:.1f}（超买预警，现价 {_fmt_num(curr_close)}）" if hit else "",
                        {"price": curr_close, "rsi": round(curr_rsi, 2), "summary": f"现价 {_fmt_num(curr_close)} · RSI({period})={curr_rsi:.1f}"},
                        "bearish",
                    )
                hit = curr_rsi <= th
                return (
                    hit,
                    f"RSI({period}) = {curr_rsi:.2f} ≤ {th:.1f}（超卖预警，现价 {_fmt_num(curr_close)}）" if hit else "",
                    {"price": curr_close, "rsi": round(curr_rsi, 2), "summary": f"现价 {_fmt_num(curr_close)} · RSI({period})={curr_rsi:.1f}"},
                    "bullish",
                )

            if rule in {"macd_golden_cross", "macd_death_cross"}:
                fast = int(cfg.get("fast") or 12)
                slow = int(cfg.get("slow") or 26)
                sig = int(cfg.get("signal") or 9)
                dif, dea, _ = _compute_macd(close, fast, slow, sig)
                prev_diff = _safe_float(dif.iloc[-2] - dea.iloc[-2])
                curr_diff = _safe_float(dif.iloc[-1] - dea.iloc[-1])
                if rule == "macd_golden_cross":
                    hit = prev_diff <= 0 and curr_diff > 0
                    return (
                        hit,
                        f"MACD({fast},{slow},{sig}) 出现金叉（DIF={dif.iloc[-1]:.4f}, DEA={dea.iloc[-1]:.4f}，现价 {_fmt_num(curr_close)}）" if hit else "",
                        {"price": curr_close, "dif": round(float(dif.iloc[-1]), 4), "dea": round(float(dea.iloc[-1]), 4),
                         "summary": f"现价 {_fmt_num(curr_close)} · DIF={dif.iloc[-1]:.3f} / DEA={dea.iloc[-1]:.3f}"},
                        "bullish",
                    )
                hit = prev_diff >= 0 and curr_diff < 0
                return (
                    hit,
                    f"MACD({fast},{slow},{sig}) 出现死叉（DIF={dif.iloc[-1]:.4f}, DEA={dea.iloc[-1]:.4f}，现价 {_fmt_num(curr_close)}）" if hit else "",
                    {"price": curr_close, "dif": round(float(dif.iloc[-1]), 4), "dea": round(float(dea.iloc[-1]), 4),
                     "summary": f"现价 {_fmt_num(curr_close)} · DIF={dif.iloc[-1]:.3f} / DEA={dea.iloc[-1]:.3f}"},
                    "bearish",
                )

            if rule in {"ma_golden_cross", "ma_death_cross"}:
                ma_type = str(cfg.get("ma_type") or "EMA").upper()
                fast = int(cfg.get("fast") or 5)
                slow = int(cfg.get("slow") or 20)
                if ma_type == "MA":
                    s_fast = close.rolling(fast).mean()
                    s_slow = close.rolling(slow).mean()
                else:
                    s_fast = close.ewm(span=fast, adjust=False).mean()
                    s_slow = close.ewm(span=slow, adjust=False).mean()
                prev_diff = _safe_float(s_fast.iloc[-2] - s_slow.iloc[-2])
                curr_diff = _safe_float(s_fast.iloc[-1] - s_slow.iloc[-1])
                label = f"{ma_type}({fast}/{slow})"
                if rule == "ma_golden_cross":
                    hit = prev_diff <= 0 and curr_diff > 0
                    return (
                        hit,
                        f"{label} 金叉（快线 {_fmt_num(s_fast.iloc[-1])} 上穿慢线 {_fmt_num(s_slow.iloc[-1])}）" if hit else "",
                        {"price": curr_close, "fast": float(s_fast.iloc[-1]), "slow": float(s_slow.iloc[-1]),
                         "summary": f"现价 {_fmt_num(curr_close)} · {ma_type}{fast}={_fmt_num(s_fast.iloc[-1])} / {ma_type}{slow}={_fmt_num(s_slow.iloc[-1])}"},
                        "bullish",
                    )
                hit = prev_diff >= 0 and curr_diff < 0
                return (
                    hit,
                    f"{label} 死叉（快线 {_fmt_num(s_fast.iloc[-1])} 下穿慢线 {_fmt_num(s_slow.iloc[-1])}）" if hit else "",
                    {"price": curr_close, "fast": float(s_fast.iloc[-1]), "slow": float(s_slow.iloc[-1]),
                     "summary": f"现价 {_fmt_num(curr_close)} · {ma_type}{fast}={_fmt_num(s_fast.iloc[-1])} / {ma_type}{slow}={_fmt_num(s_slow.iloc[-1])}"},
                    "bearish",
                )

            if rule in {"boll_upper_break", "boll_lower_break"}:
                period = int(cfg.get("period") or 20)
                std_dev = _safe_float(cfg.get("std_dev"), 2.0)
                mid = close.rolling(period).mean()
                std = close.rolling(period).std(ddof=0)
                upper = mid + std_dev * std
                lower = mid - std_dev * std
                u_val = _safe_float(upper.iloc[-1])
                l_val = _safe_float(lower.iloc[-1])
                if rule == "boll_upper_break":
                    hit = u_val > 0 and curr_close >= u_val
                    return (
                        hit,
                        f"现价 {_fmt_num(curr_close)} 突破布林带上轨 {_fmt_num(u_val)}" if hit else "",
                        {"price": curr_close, "upper": u_val, "lower": l_val,
                         "summary": f"现价 {_fmt_num(curr_close)} · 上轨 {_fmt_num(u_val)} / 下轨 {_fmt_num(l_val)}"},
                        "bullish",
                    )
                hit = l_val > 0 and curr_close <= l_val
                return (
                    hit,
                    f"现价 {_fmt_num(curr_close)} 跌破布林带下轨 {_fmt_num(l_val)}" if hit else "",
                    {"price": curr_close, "upper": u_val, "lower": l_val,
                     "summary": f"现价 {_fmt_num(curr_close)} · 上轨 {_fmt_num(u_val)} / 下轨 {_fmt_num(l_val)}"},
                    "bearish",
                )

        if ctype == "custom_indicator":
            indicator_id = int(cfg.get("indicator_id") or 0)
            signal_filter = str(cfg.get("signal_filter") or "all").lower()
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    "SELECT id, name, code FROM qd_indicator_codes WHERE id = ?",
                    (indicator_id,),
                )
                row = cur.fetchone()
                cur.close()
            if not row:
                raise ValueError(f"自定义指标 #{indicator_id} 不存在")
            code = str(row.get("code") or "") if isinstance(row, dict) else ""
            ind_name = str(row.get("name") or f"指标#{indicator_id}") if isinstance(row, dict) else f"指标#{indicator_id}"
            exec_res = safe_exec_indicator_isolated(code, df, params={})
            if not isinstance(exec_res, dict) or not exec_res.get("success"):
                err_txt = str((exec_res or {}).get("error") or "指标执行失败")
                raise ValueError(f"指标【{ind_name}】执行出错: {err_txt[:180]}")

            res_payload = exec_res.get("result") if isinstance(exec_res.get("result"), dict) else exec_res
            output = res_payload.get("output") if isinstance(res_payload.get("output"), dict) else {}
            signals = output.get("signals") if isinstance(output.get("signals"), list) else []
            last_idx = len(df) - 1
            prev_idx = max(0, last_idx - 1)

            def _is_active_mark(v: Any) -> bool:
                if v is None or v is False:
                    return False
                if isinstance(v, dict):
                    return any(_is_active_mark(v.get(k)) for k in ("active", "signal", "price", "value", "y"))
                if isinstance(v, str):
                    return v.strip().lower() not in {"", "0", "false", "none", "null", "nan"}
                try:
                    fv = float(v)
                    return math.isfinite(fv) and fv != 0.0
                except Exception:
                    return False

            # 1) Check standard output['signals'] markers
            for sig in signals:
                if not isinstance(sig, dict):
                    continue
                data_arr = sig.get("data")
                if not isinstance(data_arr, list) or len(data_arr) <= prev_idx:
                    continue
                sig_type = str(sig.get("type") or sig.get("name") or "").lower()
                sig_label = str(sig.get("label") or sig.get("text") or sig.get("name") or sig_type or "信号")
                is_buy = any(k in sig_type or k in sig_label.lower() for k in ("buy", "long", "买", "多"))
                is_sell = any(k in sig_type or k in sig_label.lower() for k in ("sell", "short", "卖", "空"))
                if signal_filter == "buy" and not is_buy:
                    continue
                if signal_filter == "sell" and not is_sell:
                    continue
                val = data_arr[last_idx] if last_idx < len(data_arr) else None
                if not _is_active_mark(val):
                    val = data_arr[prev_idx]
                if _is_active_mark(val):
                    side = "bullish" if is_buy else ("bearish" if is_sell else "neutral")
                    side_cn = "BUY 买入" if is_buy else ("SELL 卖出" if is_sell else sig_label)
                    return (
                        True,
                        f"指标【{ind_name}】触发 {side_cn} 信号（{sig_label}，现价 {_fmt_num(curr_close)}）",
                        {"price": curr_close, "signal": sig_label, "side": side_cn, "summary": f"现价 {_fmt_num(curr_close)} · 触发 {side_cn}"},
                        side,
                    )

            # 2) Fallback: check df['buy'] / df['sell'] columns produced by custom indicator scripts
            out_df = res_payload.get("df")
            if isinstance(out_df, pd.DataFrame) and not out_df.empty:
                for col_name, side, side_cn, filter_key in (
                    ("buy", "bullish", "BUY 买入", "buy"),
                    ("sell", "bearish", "SELL 卖出", "sell"),
                ):
                    if signal_filter in {"buy", "sell"} and signal_filter != filter_key:
                        continue
                    if col_name in out_df.columns:
                        col_s = out_df[col_name]
                        v_last = col_s.iloc[-1] if len(col_s) >= 1 else None
                        v_prev = col_s.iloc[-2] if len(col_s) >= 2 else None
                        if _is_active_mark(v_last) or _is_active_mark(v_prev):
                            return (
                                True,
                                f"指标【{ind_name}】触发 {side_cn} 信号（现价 {_fmt_num(curr_close)}）",
                                {"price": curr_close, "signal": col_name, "side": side_cn, "summary": f"现价 {_fmt_num(curr_close)} · 触发 {side_cn}"},
                                side,
                            )

            return (
                False,
                "",
                {"price": curr_close, "summary": f"现价 {_fmt_num(curr_close)} · {ind_name} 暂无新 buy/sell 信号"},
                "neutral",
            )

        return False, "", {"price": curr_close, "summary": f"现价 {_fmt_num(curr_close)}"}, "neutral"

    # ------------------------------------------------------------------
    # Delivery & Logging
    # ------------------------------------------------------------------
    def _notify_task(
        self,
        *,
        task: Dict[str, Any],
        price: float,
        reason: str,
        value_summary: str,
        side: str,
    ) -> Dict[str, Dict[str, Any]]:
        profile = self.get_channel_profile(int(task["user_id"]))
        merged_targets = {**profile}
        for k, v in (task.get("targets") or {}).items():
            if v is not None and str(v).strip():
                merged_targets[k] = str(v).strip()

        channels = task.get("channels") or profile.get("default_channels") or ["browser"]
        now_str = _now_bjt_str()
        sym_display = f"{task['symbol']}" + (f" ({task['symbol_name']})" if task.get("symbol_name") else "")
        title = f"【行情提醒】{task['symbol']} {task['name']}"
        md = (
            f"**标的**：{sym_display} ({task['market']})\n"
            f"**周期**：{task['timeframe']}\n"
            f"**现价**：{_fmt_num(price)}\n"
            f"**触发原因**：{reason}\n"
            f"**触发时间**：{now_str} (北京时间)"
        )
        plain = (
            f"{title}\n"
            f"标的: {sym_display} ({task['market']})\n"
            f"周期: {task['timeframe']} | 现价: {_fmt_num(price)}\n"
            f"原因: {reason}\n"
            f"时间: {now_str}"
        )
        header_color = "green" if side == "bullish" else ("red" if side == "bearish" else "blue")
        return self._deliver_all(
            user_id=int(task["user_id"]),
            channels=channels,
            targets=merged_targets,
            title=title,
            markdown_content=md,
            plain_content=plain,
            header_color=header_color,
            symbol=task["symbol"],
            extra_payload={
                "event": "qd.alert_monitor.triggered",
                "task_id": task["id"],
                "task_name": task["name"],
                "market": task["market"],
                "symbol": task["symbol"],
                "timeframe": task["timeframe"],
                "price": price,
                "reason": reason,
                "summary": value_summary,
                "time": now_str,
            },
        )

    def _deliver_all(
        self,
        *,
        user_id: int,
        channels: List[str],
        targets: Dict[str, Any],
        title: str,
        markdown_content: str,
        plain_content: str,
        header_color: str,
        symbol: str,
        extra_payload: Dict[str, Any],
    ) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for ch in dict.fromkeys(str(c).strip().lower() for c in channels if str(c).strip()):
            if ch == "feishu":
                ok, err = self.notifier.send_feishu(
                    webhook_url=str(targets.get("feishu_webhook") or ""),
                    title=title,
                    markdown_content=markdown_content,
                    secret=str(targets.get("feishu_secret") or ""),
                    header_color=header_color,
                )
                results["feishu"] = {"ok": ok, "error": err}
            elif ch == "wecom":
                ok, err = self.notifier.send_wecom(
                    webhook_url=str(targets.get("wecom_webhook") or ""),
                    title=title,
                    markdown_content=markdown_content,
                )
                results["wecom"] = {"ok": ok, "error": err}
            elif ch == "wechat_push":
                ok, err = self.notifier.send_wechat_push(
                    provider=str(targets.get("wechat_push_provider") or "serverchan"),
                    token=str(targets.get("wechat_push_token") or ""),
                    title=title,
                    markdown_content=markdown_content,
                )
                results["wechat_push"] = {"ok": ok, "error": err}
            elif ch == "browser":
                ok, err = self.notifier._notify_browser(
                    strategy_id=None,
                    symbol=symbol,
                    signal_type="alert_monitor",
                    channels=channels,
                    title=title,
                    message=plain_content,
                    payload={"title": title, "message": plain_content, **extra_payload},
                    user_id=user_id,
                )
                results["browser"] = {"ok": ok, "error": err}
            elif ch == "webhook":
                ok, err = self.notifier._notify_webhook(
                    url=str(targets.get("webhook_url") or ""),
                    payload={"title": title, "message": plain_content, **extra_payload},
                    signing_secret_override=str(targets.get("webhook_secret") or "") or None,
                )
                results["webhook"] = {"ok": ok, "error": err}
        return results

    def _insert_log(
        self,
        *,
        task: Dict[str, Any],
        price: float,
        summary: str,
        detail: Dict[str, Any],
        delivery: Dict[str, Any],
    ) -> None:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                INSERT INTO qd_alert_monitor_logs (
                    task_id, user_id, task_name, market, symbol, timeframe,
                    trigger_price, summary, detail_json, delivery_json, triggered_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NOW())
                """,
                (
                    int(task["id"]),
                    int(task["user_id"]),
                    task["name"],
                    task["market"],
                    task["symbol"],
                    task["timeframe"],
                    float(price or 0.0),
                    summary[:500],
                    _json_dumps(detail),
                    _json_dumps(delivery),
                ),
            )
            db.commit()
            cur.close()

    def run_due_tasks(self, limit: int = 20) -> int:
        ensure_alert_monitor_schema()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id FROM qd_alert_monitors
                WHERE status = 'running'
                  AND (next_check_at IS NULL OR next_check_at <= NOW())
                ORDER BY next_check_at ASC NULLS FIRST, id ASC
                LIMIT ?
                """,
                (int(limit),),
            )
            rows = cur.fetchall() or []
            cur.close()
        count = 0
        for row in rows:
            tid = int(row.get("id") if isinstance(row, dict) else row[0])
            try:
                self.evaluate_task(tid, manual=False)
                count += 1
            except Exception as exc:
                logger.warning("alert_monitor worker task_id=%s failed: %s", tid, exc)
        return count


def start_alert_monitor_worker() -> None:
    """Start the background daemon thread that checks due alert monitor tasks."""
    global _WORKER_STARTED
    if os.getenv("ENABLE_ALERT_MONITOR_WORKER", "true").strip().lower() != "true":
        return
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        _WORKER_STARTED = True

    poll_sec = max(10, int(os.getenv("ALERT_MONITOR_POLL_INTERVAL_SEC", "15")))

    def _loop() -> None:
        svc = AlertMonitorService()
        logger.info("AlertMonitor worker started (poll=%ss)", poll_sec)
        while True:
            try:
                svc.run_due_tasks(limit=25)
            except Exception as exc:
                logger.warning("AlertMonitor poll cycle error: %s", exc)
            time.sleep(poll_sec)

    threading.Thread(target=_loop, name="AlertMonitorWorker", daemon=True).start()
