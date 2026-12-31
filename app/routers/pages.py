"""Page routes - serve Jinja2 templates"""

import json
import math
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Request, Depends, Query, Form, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.models import (
    Strategy, StrategyLog, Trade, Position, EquitySnapshot, SystemConfig, get_db,
)
from app.routers.strategies import DEFAULT_PROMPT_TEMPLATE

router = APIRouter(tags=["pages"])

from app import __version__ as APP_VERSION
from app.config import settings
from app.security import verify_password

LOGIN_USERNAME = settings.app_username

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


# ─── Template helpers ────────────────────────────────

def _action_badge_class(action: str) -> str:
    mapping = {
        "long": "badge badge-action-long",
        "short": "badge badge-action-short",
        "close_long": "badge badge-action-close_long",
        "close_short": "badge badge-action-close_short",
        "hold": "badge badge-action-hold",
    }
    return mapping.get(action, "badge bg-light text-dark")


def _action_label(action: str) -> str:
    mapping = {
        "long": "做多", "short": "做空",
        "close_long": "平多", "close_short": "平空",
        "hold": "持有",
    }
    return mapping.get(action, action or "-")


def _strategy_name_map(db: Session) -> dict:
    strategies = db.query(Strategy.id, Strategy.name).all()
    return {s.id: s.name for s in strategies}


def _strategy_filter(value: str | int | None) -> int | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    try:
        strategy_id = int(value)
    except ValueError:
        raise HTTPException(400, "策略筛选参数无效") from None
    if not 0 <= strategy_id <= 2**63 - 1:
        raise HTTPException(400, "策略筛选参数无效")
    return strategy_id or None


def _fmt_bj_time(dt: datetime | None, fmt: str = "%m-%d %H:%M:%S") -> str:
    """Format datetime as Beijing time (Asia/Shanghai)."""
    if not dt:
        return "-"
    # Stored DB time is treated as UTC when tzinfo is absent.
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    bj = dt.astimezone(ZoneInfo("Asia/Shanghai"))
    return bj.strftime(fmt)


from app.ui_views import ui_number, ui_tone, utc_iso, position_pnl, execution_state

templates.env.filters.update(ui_number=ui_number, ui_tone=ui_tone, utc_iso=utc_iso)
templates.env.globals['execution_state'] = execution_state
templates.env.globals['app_version'] = APP_VERSION


# ─── Page Routes ─────────────────────────────────────

@router.get("/login")
def login_page(request: Request, next: str = "/overview"):
    if request.session.get("user") == LOGIN_USERNAME:
        return RedirectResponse(url=next or "/overview", status_code=303)
    return templates.TemplateResponse(request, "login.html", {
        "next": next or "/overview",
        "error": "",
    })


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/strategies"),
):
    if LOGIN_USERNAME and username == LOGIN_USERNAME and verify_password(password, settings.app_password_hash):
        request.session["user"] = LOGIN_USERNAME
        safe_next = next if next.startswith("/") and not next.startswith("//") and "\\" not in next else "/overview"
        return RedirectResponse(url=safe_next or "/overview", status_code=303)

    return templates.TemplateResponse(request, "login.html", {
        "next": next or "/overview",
        "error": "用户名或密码错误",
    }, status_code=400)


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=303)

@router.get("/")
def index():
    return RedirectResponse(url="/overview")


@router.get("/strategies")
def strategies_page(request: Request, db: Session = Depends(get_db)):
    all_strategies = db.query(Strategy).order_by(Strategy.id.desc()).all()
    # Decode symbols JSON for template
    for s in all_strategies:
        if not hasattr(s, '_symbols_cache'):
            s._symbols_cache = s.symbols  # uses the @property
    from sqlalchemy import func
    latest_ids = db.query(func.max(StrategyLog.id)).group_by(StrategyLog.strategy_id)
    recent = db.query(StrategyLog).filter(StrategyLog.id.in_(latest_ids)).all()
    return templates.TemplateResponse(request, "strategies.html", {
        "active_page": "strategies",
        "strategies": all_strategies, "recent_logs":{log.strategy_id:log for log in recent},
    })


@router.get("/strategies/new")
def strategy_new_page(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(request, "strategy_edit.html", {
        "active_page": "strategies",
        "is_new": True,
        "strategy": None,
        "default_prompt": DEFAULT_PROMPT_TEMPLATE,
    })


@router.get("/strategies/{strategy_id}/edit")
def strategy_edit_page(strategy_id: int, request: Request, db: Session = Depends(get_db)):
    s = db.query(Strategy).filter(Strategy.id == strategy_id).first()
    if not s:
        return RedirectResponse(url="/strategies")

    # Prepare a view-friendly object
    class StrategyView:
        pass
    sv = StrategyView()
    sv.id = s.id
    sv.name = s.name
    sv.enabled = s.enabled
    sv.exchange = getattr(s, "exchange", None) or "okx"
    sv.execution_environment = getattr(s, "execution_environment", None) or "demo"
    sv.live_enabled = bool(getattr(s, "live_enabled", False))
    sv.position_usdt = s.position_usdt
    sv.use_ai = s.use_ai
    sv.ai_provider = s.ai_provider or ""
    sv.ai_base_url = s.ai_base_url or ""
    sv.ai_model = s.ai_model or ""
    sv.has_api_key = bool(s.ai_api_key_enc)
    sv.prompt_template = s.prompt_template
    sv.symbols = s.symbols
    sv.interval_minutes = s.interval_minutes
    sv.timeframe = getattr(s, "timeframe", None) or "15m"
    sv.max_position_pct = s.max_position_pct
    sv.risk_per_trade_pct = getattr(s, "risk_per_trade_pct", 0.0) or 0.0
    sv.leverage = s.leverage
    sv.take_profit_pct = s.take_profit_pct
    sv.stop_loss_pct = s.stop_loss_pct
    sv.min_confidence = getattr(s, "min_confidence", 0) or 0
    sv.cooldown_minutes = getattr(s, "cooldown_minutes", 0) or 0
    sv.max_open_positions = getattr(s, "max_open_positions", 0) or 0
    sv.max_daily_loss_pct = getattr(s, "max_daily_loss_pct", 0.0) or 0.0
    sv.min_rr_ratio = getattr(s, "min_rr_ratio", 0.0) or 0.0
    sv.max_consecutive_errors = getattr(s, "max_consecutive_errors", 5) or 5
    sv.scan_enabled = s.scan_enabled or False
    sv.scan_top_n = s.scan_top_n or 5
    sv.scan_min_change_pct = s.scan_min_change_pct or 3.0
    sv.scan_min_volume_usdt = s.scan_min_volume_usdt or 500000
    try:
        sv.scan_exclude_symbols = json.loads(s.scan_exclude_symbols or "[]")
    except (json.JSONDecodeError, TypeError):
        sv.scan_exclude_symbols = []

    return templates.TemplateResponse(request, "strategy_edit.html", {
        "active_page": "strategies",
        "is_new": False,
        "strategy": sv,
        "default_prompt": DEFAULT_PROMPT_TEMPLATE,
    })


@router.get("/logs")
def logs_page(
    request: Request,
    strategy_id: str | None = None,
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
    page_size: int = 10,
):
    selected_id = _strategy_filter(strategy_id)
    if page_size not in (10, 20, 50):
        page_size = 10
    q = db.query(StrategyLog).order_by(StrategyLog.id.desc())
    if selected_id:
        q = q.filter(StrategyLog.strategy_id == selected_id)
    total = q.count()
    total_pages = max(1, math.ceil(total / page_size))
    page = min(page, total_pages)
    link = lambda p: "/logs?" + urlencode(dict(page=p, page_size=page_size, **({"strategy_id":selected_id} if selected_id else {})))
    logs = q.offset((page - 1) * page_size).limit(page_size).all()

    strategies = db.query(Strategy.id, Strategy.name).order_by(Strategy.id.desc()).all()
    strategy_names = {s.id: s.name for s in strategies}

    return templates.TemplateResponse(request, "logs.html", {
        "active_page": "logs",
        "logs": logs, "total":total, "page_size":page_size,
        "prev_url":link(max(1,page-1)), "next_url":link(min(total_pages,page+1)),
        "strategies": strategies,
        "strategy_names": strategy_names,
        "filter_strategy_id": selected_id,
        "page": page,
        "total_pages": total_pages,
        "action_badge_class": _action_badge_class,
        "action_label": _action_label,
        "fmt_bj_time": _fmt_bj_time,
    })


@router.get("/positions")
def positions_page(
    request: Request,
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
    include_legacy: bool | None = None,
    db: Session = Depends(get_db),
):
    from app.execution.context import normalize_environment, normalize_exchange

    q = db.query(Position)
    scoped = any(v is not None and str(v).strip() for v in (exchange, environment, account_id))
    if exchange:
        q = q.filter(Position.exchange == normalize_exchange(exchange))
    if environment:
        q = q.filter(Position.environment == normalize_environment(environment))
    if account_id:
        q = q.filter(Position.account_id == account_id.strip())
    allow_legacy = (not scoped) if include_legacy is None else bool(include_legacy)
    if not allow_legacy:
        q = q.filter(Position.account_id != "LEGACY")
    positions = q.all()
    strategy_names = _strategy_name_map(db)

    cfg = db.query(SystemConfig).first()
    is_simulated = bool(cfg.okx_simulated) if cfg else True
    config_revision = int(getattr(cfg, "config_revision", 1) or 1) if cfg else 1

    from app.runtime_status import snapshot
    position_time = max((p.updated_at for p in positions if p.updated_at), default=None)
    return templates.TemplateResponse(request, "positions.html", {
        "active_page": "positions",
        "positions": positions,
        "strategy_names": strategy_names,
        "is_simulated": is_simulated,
        "config_revision": config_revision,
        "position_time": position_time,
        "pnl": position_pnl(positions),
        "runtime": snapshot(),
    })


@router.get("/trades")
def trades_page(
    request: Request,
    strategy_id: str | None = None,
    page: int = Query(1, ge=1),
    source: str = "fills",
    db: Session = Depends(get_db),
    period: str = "today",
    start_date: str = "",
    end_date: str = "",
    symbol: str = "",
    page_size: int = 10,
):
    from app.trade_dashboard import dashboard, money, tone, PERIODS
    from app.runtime_status import snapshot
    error = ""
    source = "legacy" if source == "legacy" else "fills"
    selected_id = _strategy_filter(strategy_id)
    legacy_q = db.query(Trade)
    if selected_id:
        legacy_q = legacy_q.filter(Trade.strategy_id == selected_id)
    legacy_count = legacy_q.count()
    state = dict(summary=None, fills=[], total=0, page=page, page_size=page_size, total_pages=1,
                 chart=[], period=period, start_date=start_date, end_date=end_date, symbol=symbol,
                 symbols=[], range_label="", known_range=None, coverage_warning="", prev_url="#", next_url="#")
    trades = []
    strategies = []
    if source == "legacy":
        if page_size not in (10, 20, 50):
            page_size = 10
        total_pages = max(1, math.ceil(legacy_count / page_size))
        page = min(page, total_pages)
        trades = legacy_q.order_by(Trade.id.desc()).offset((page-1)*page_size).limit(page_size).all()
        strategies = db.query(Strategy.id, Strategy.name).order_by(Strategy.id.desc()).all()
        link = lambda p: "/trades?" + urlencode(dict(source="legacy", page=p, page_size=page_size, **({"strategy_id":selected_id} if selected_id else {})))
        state.update(total=legacy_count, page=page, page_size=page_size, total_pages=total_pages,
                     prev_url=link(max(1,page-1)), next_url=link(min(total_pages,page+1)))
    else:
        try:
            if selected_id:
                raise ValueError("成交尚未可靠归属策略；请清除策略筛选查看账户成交")
            state = dashboard(db, period, start_date, end_date, symbol, page, page_size)
        except ValueError as exc:
            error = str(exc)
        except RuntimeError:
            error = "无法解密模拟盘配置，请检查配套加密密钥"
    sync = snapshot().get("fills", {})
    last_success = sync.get("last_success")
    sync_time = ""
    if last_success:
        try:
            sync_time = datetime.fromisoformat(last_success).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%m-%d %H:%M")
        except ValueError:
            pass
    cfg = db.query(SystemConfig).first()
    okx_simulated = bool(cfg.okx_simulated) if (cfg is not None and cfg.okx_simulated is not None) else True
    return templates.TemplateResponse(request, "trades.html", {
        **state, "active_page":"trades", "trades":trades,
        "source":source, "ledger_error":error, "sync_status":sync, "sync_time":sync_time,
        "okx_simulated": okx_simulated,
        "strategies":strategies,
        "strategy_names":{s.id: s.name for s in strategies}, "filter_strategy_id":selected_id,
        "legacy_count":legacy_count, "money":money, "tone":tone, "periods":PERIODS,
    })


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db)):
    cfg = db.query(SystemConfig).first()
    if not cfg:
        cfg = SystemConfig(id=1)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)

    class ConfigView:
        pass
    cv = ConfigView()
    cv.okx_live_api_key_set = bool(cfg.okx_api_key_enc)
    cv.okx_live_secret_key_set = bool(cfg.okx_secret_key_enc)
    cv.okx_live_passphrase_set = bool(cfg.okx_passphrase_enc)
    cv.okx_sim_api_key_set = bool(cfg.okx_sim_api_key_enc)
    cv.okx_sim_secret_key_set = bool(cfg.okx_sim_secret_key_enc)
    cv.okx_sim_passphrase_set = bool(cfg.okx_sim_passphrase_enc)
    cv.binance_live_api_key_set = bool(cfg.binance_live_api_key_enc)
    cv.binance_live_secret_key_set = bool(cfg.binance_live_secret_key_enc)
    cv.binance_sim_api_key_set = bool(cfg.binance_sim_api_key_enc)
    cv.binance_sim_secret_key_set = bool(cfg.binance_sim_secret_key_enc)
    cv.binance_proxy = cfg.binance_proxy or ""
    cv.bybit_live_api_key_set = bool(getattr(cfg, "bybit_live_api_key_enc", ""))
    cv.bybit_live_secret_key_set = bool(getattr(cfg, "bybit_live_secret_key_enc", ""))
    cv.bybit_sim_api_key_set = bool(getattr(cfg, "bybit_sim_api_key_enc", ""))
    cv.bybit_sim_secret_key_set = bool(getattr(cfg, "bybit_sim_secret_key_enc", ""))
    cv.bybit_proxy = getattr(cfg, "bybit_proxy", "") or ""
    cv.okx_simulated = cfg.okx_simulated
    cv.okx_proxy = cfg.okx_proxy or ""
    cv.tg_bot_token_set = bool(cfg.tg_bot_token_enc)
    cv.tg_chat_id = cfg.tg_chat_id or ""
    cv.tg_proxy = cfg.tg_proxy or ""
    cv.ai_default_provider = cfg.ai_default_provider or "deepseek"
    cv.ai_default_api_key_set = bool(cfg.ai_default_api_key_enc)
    cv.ai_default_base_url = cfg.ai_default_base_url or ""
    cv.ai_default_model = cfg.ai_default_model or "deepseek-chat"
    cv.config_revision = int(getattr(cfg, "config_revision", 1) or 1)

    return templates.TemplateResponse(request, "settings.html", {
        "active_page": "settings",
        "config": cv,
    })


@router.get("/prompt-templates")
def prompt_templates_page(request: Request):
    return templates.TemplateResponse(request, "prompt_templates.html", {
        "active_page": "prompt_templates",
    })


@router.get("/research")
def research_page(request: Request):
    return templates.TemplateResponse(request, "backtest.html", {
        "active_page": "backtest",
    })


@router.get("/strategy-docs")
def strategy_docs_page(request: Request):
    return templates.TemplateResponse(request, "strategy_docs.html", {
        "active_page": "strategy_docs",
    })


@router.get("/backtest")
def backtest_page(request: Request):
    return templates.TemplateResponse(request, "backtest.html", {
        "active_page": "backtest",
    })


@router.get("/report")
def report_page(request: Request):
    return templates.TemplateResponse(request, "report.html", {
        "active_page": "report",
    })


@router.get("/risk")
def risk_page(request: Request):
    return templates.TemplateResponse(request, "risk.html", {
        "active_page": "risk",
    })


templates.env.filters["bj_time"] = _fmt_bj_time
templates.env.filters["action_label"] = _action_label


@router.get("/overview")
def overview_page(request: Request, db: Session = Depends(get_db)):
    snapshots = db.query(EquitySnapshot).order_by(EquitySnapshot.timestamp.desc()).limit(288).all()[::-1]
    positions = db.query(Position).all()
    strategies = db.query(Strategy).all()
    logs = db.query(StrategyLog).order_by(StrategyLog.created_at.desc()).limit(5).all()
    cfg = db.query(SystemConfig).first()
    from app.routers.system import okx_credentials_status
    if cfg is None or cfg.okx_simulated is None:
        okx_env_mode = "unknown"
    else:
        sim_cred_status, live_cred_status = okx_credentials_status(cfg)
        if not bool(cfg.okx_simulated):
            okx_env_mode = (
                "live_decrypt_failed" if live_cred_status == "decrypt_failed"
                else "live" if live_cred_status == "configured"
                else "live_unconfigured"
            )
        else:
            okx_env_mode = (
                "sim_decrypt_failed" if sim_cred_status == "decrypt_failed"
                else "demo" if sim_cred_status == "configured"
                else "unconfigured_default_demo"
            )

    seen_envs = set()
    for p in positions:
        e = (getattr(p, "environment", None) or "").strip().lower()
        seen_envs.add(e if e in ("demo", "live") else "unknown")
    snap_scopes = set()
    for s in snapshots:
        e = (getattr(s, "environment", None) or "").strip().lower()
        seen_envs.add(e if e in ("demo", "live") else "unknown")
        snap_scopes.add((
            (getattr(s, "exchange", None) or "").strip().lower() or "unknown",
            e if e in ("demo", "live") else "unknown",
            (getattr(s, "account_id", None) or "").strip() or "LEGACY",
        ))
    for st in strategies:
        e = (getattr(st, "execution_environment", None) or "").strip().lower()
        seen_envs.add(e if e in ("demo", "live") else "unknown")
    overview_scope = "mixed" if (len(seen_envs) > 1 or "unknown" in seen_envs) else "all"
    chart_mixed = len(snap_scopes) > 1 or any(sc[1] == "unknown" or sc[2] == "LEGACY" for sc in snap_scopes)

    latest = snapshots[-1] if snapshots else None
    from app.runtime_status import evaluate_positions_pnl_trust, snapshot
    pnl_trust = evaluate_positions_pnl_trust(positions, db=db)
    position_pnl_trust = {p.id: pnl_trust["per_position"][id(p)] for p in positions}

    strategy_names = {s.id: s.name for s in strategies}
    enabled_strategies = [s for s in strategies if bool(s.enabled)]
    tripped_enabled = [
        s for s in enabled_strategies
        if int(getattr(s, "consecutive_errors", 0) or 0) >= max(1, int(getattr(s, "max_consecutive_errors", 5) or 5))
    ]
    tripped_all_count = sum(
        1 for s in strategies
        if int(getattr(s, "consecutive_errors", 0) or 0) >= max(1, int(getattr(s, "max_consecutive_errors", 5) or 5))
    )
    critical_logs = [
        lg for lg in logs
        if (getattr(lg, "execution_status", "") or "").strip().upper() in ("PROTECTION_FAILED", "UNKNOWN")
    ]
    overview_alerts = []
    if cfg is not None and bool(getattr(cfg, "emergency_stop_active", False)):
        overview_alerts.append({
            "kind": "negative",
            "title": "全局紧急停止已激活",
            "detail": (getattr(cfg, "emergency_stop_reason", "") or "").strip() or "已阻断新开仓，请核实后在风控中心解除。",
            "href": "/risk",
            "action_label": "前往风控中心",
        })
    if tripped_enabled:
        names_preview = "、".join(s.name for s in tripped_enabled[:3]) + (" 等" if len(tripped_enabled) > 3 else "")
        overview_alerts.append({
            "kind": "negative",
            "title": f"{len(tripped_enabled)} 个启用策略已达连续报错熔断阈值",
            "detail": f"涉及策略：{names_preview}，请核查异常原因并决定是否重置。",
            "href": "/risk",
            "action_label": "查看风控护栏",
        })
    if critical_logs:
        first_critical = critical_logs[0]
        first_status = (getattr(first_critical, "execution_status", "") or "").strip().upper()
        status_desc = "保护单失败" if first_status == "PROTECTION_FAILED" else "执行状态未知"
        overview_alerts.append({
            "kind": "negative",
            "title": f"近期存在 {len(critical_logs)} 条需人工核实的异常记录（{status_desc}）",
            "detail": f"{strategy_names.get(first_critical.strategy_id, '已删除策略')} · {first_critical.symbol}",
            "href": "/logs",
            "action_label": "立即核查日志",
        })

    return templates.TemplateResponse(request, "overview.html", {
        "active_page": "overview", "latest": latest,
        "okx_env_mode": okx_env_mode, "overview_scope": overview_scope,
        "chart_mixed": chart_mixed,
        "overview_alerts": overview_alerts,
        "tripped_count": tripped_all_count,
        "positions": positions, "strategy_count": len(strategies),
        "enabled_count": len(enabled_strategies),
        "pnl": pnl_trust["total_pnl"],
        "pnl_status": pnl_trust["status"],
        "position_pnl_trust": position_pnl_trust,
        "runtime": snapshot(),
        "logs": logs, "strategy_names": strategy_names,
        "chart_data": [] if chart_mixed else [{"time": s.timestamp.isoformat() + "Z", "equity": s.total_equity} for s in snapshots],
        "position_time": max((p.updated_at for p in positions if p.updated_at), default=None),
    })
