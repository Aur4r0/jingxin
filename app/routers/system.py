"""System configuration API routes"""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import SystemConfig, get_db
from app.schemas import SystemConfigUpdate, SystemConfigOut
from app.config import encrypt_value
from app.exchange import fetch_balance, get_exchange
from app.engine import _extract_usdt_balance

router = APIRouter(prefix="/api/system", tags=["system"])


class PositionModeUpdate(BaseModel):
    mode: Literal["net_mode", "long_short_mode"]
    environment: Optional[Literal["demo", "live"]] = None
    expected_config_revision: Optional[int] = None


def _position_mode_label(mode: str) -> str:
    return "双向持仓" if mode == "long_short_mode" else "单向持仓"


def _is_okx_mode_switch_blocked(error_text: str) -> bool:
    return '"code":"59000"' in error_text or "Setting failed. Cancel any open orders" in error_text


@router.get("/config", response_model=SystemConfigOut)
def get_config(db: Session = Depends(get_db)):
    cfg = db.query(SystemConfig).first()
    if not cfg:
        # Pure read-only: return transient defaults without mutating the database
        cfg = SystemConfig(
            id=1,
            okx_simulated=True,
            okx_proxy="",
            binance_proxy="",
            bybit_proxy="",
            ai_default_provider="deepseek",
            ai_default_base_url="https://api.deepseek.com/v1",
            ai_default_model="deepseek-chat",
            tg_chat_id="",
            tg_proxy="",
            config_revision=1,
        )

    return _build_config_out(cfg)


def _secret_is_readable(encrypted: str | None) -> tuple[bool, bool]:
    """Return (is_set_and_readable, failed_to_decrypt)."""
    if not encrypted:
        return False, False
    from app.config import decrypt_value
    try:
        return bool(decrypt_value(encrypted)), False
    except Exception:
        return False, True


def okx_credentials_status(cfg) -> tuple[str, str]:
    """Return read-only (sim_status, live_status) in {'configured', 'unconfigured', 'decrypt_failed'}."""
    if cfg is None:
        return "unconfigured", "unconfigured"
    sim_checks = [
        _secret_is_readable(cfg.okx_sim_api_key_enc),
        _secret_is_readable(cfg.okx_sim_secret_key_enc),
        _secret_is_readable(cfg.okx_sim_passphrase_enc),
    ]
    live_checks = [
        _secret_is_readable(cfg.okx_api_key_enc),
        _secret_is_readable(cfg.okx_secret_key_enc),
        _secret_is_readable(cfg.okx_passphrase_enc),
    ]

    def _side_status(side_checks):
        if any(failed for _, failed in side_checks):
            return "decrypt_failed"
        if all(ok for ok, _ in side_checks):
            return "configured"
        return "unconfigured"

    return _side_status(sim_checks), _side_status(live_checks)


def _build_config_out(cfg) -> SystemConfigOut:
    checks = {
        "binance_live_api_key": _secret_is_readable(cfg.binance_live_api_key_enc),
        "binance_live_secret_key": _secret_is_readable(cfg.binance_live_secret_key_enc),
        "binance_sim_api_key": _secret_is_readable(cfg.binance_sim_api_key_enc),
        "binance_sim_secret_key": _secret_is_readable(cfg.binance_sim_secret_key_enc),
        "bybit_live_api_key": _secret_is_readable(getattr(cfg, "bybit_live_api_key_enc", "")),
        "bybit_live_secret_key": _secret_is_readable(getattr(cfg, "bybit_live_secret_key_enc", "")),
        "bybit_sim_api_key": _secret_is_readable(getattr(cfg, "bybit_sim_api_key_enc", "")),
        "bybit_sim_secret_key": _secret_is_readable(getattr(cfg, "bybit_sim_secret_key_enc", "")),
        "okx_live_api_key": _secret_is_readable(cfg.okx_api_key_enc),
        "okx_live_secret_key": _secret_is_readable(cfg.okx_secret_key_enc),
        "okx_live_passphrase": _secret_is_readable(cfg.okx_passphrase_enc),
        "okx_sim_api_key": _secret_is_readable(cfg.okx_sim_api_key_enc),
        "okx_sim_secret_key": _secret_is_readable(cfg.okx_sim_secret_key_enc),
        "okx_sim_passphrase": _secret_is_readable(cfg.okx_sim_passphrase_enc),
        "ai_default_api_key": _secret_is_readable(cfg.ai_default_api_key_enc),
        "tg_bot_token": _secret_is_readable(cfg.tg_bot_token_enc),
    }
    broken = [name for name, (_, failed) in checks.items() if failed]
    warning = (
        "检测到部分已保存密钥无法用当前 ENCRYPTION_KEY 解密，请恢复原密钥或重新保存相关配置。"
        if broken
        else ""
    )
    sim_cred_status, live_cred_status = okx_credentials_status(cfg)
    return SystemConfigOut(
        binance_live_api_key_set=checks["binance_live_api_key"][0],
        binance_live_secret_key_set=checks["binance_live_secret_key"][0],
        binance_sim_api_key_set=checks["binance_sim_api_key"][0],
        binance_sim_secret_key_set=checks["binance_sim_secret_key"][0],
        binance_proxy=cfg.binance_proxy or "",
        bybit_live_api_key_set=checks["bybit_live_api_key"][0],
        bybit_live_secret_key_set=checks["bybit_live_secret_key"][0],
        bybit_sim_api_key_set=checks["bybit_sim_api_key"][0],
        bybit_sim_secret_key_set=checks["bybit_sim_secret_key"][0],
        bybit_proxy=getattr(cfg, "bybit_proxy", "") or "",
        okx_live_api_key_set=checks["okx_live_api_key"][0],
        okx_live_secret_key_set=checks["okx_live_secret_key"][0],
        okx_live_passphrase_set=checks["okx_live_passphrase"][0],
        okx_sim_api_key_set=checks["okx_sim_api_key"][0],
        okx_sim_secret_key_set=checks["okx_sim_secret_key"][0],
        okx_sim_passphrase_set=checks["okx_sim_passphrase"][0],
        okx_live_credentials_status=live_cred_status,
        okx_sim_credentials_status=sim_cred_status,
        okx_simulated=cfg.okx_simulated,
        okx_proxy=cfg.okx_proxy or "",
        ai_default_provider=cfg.ai_default_provider or "deepseek",
        ai_default_api_key_set=checks["ai_default_api_key"][0],
        ai_default_base_url=cfg.ai_default_base_url or "",
        ai_default_model=cfg.ai_default_model or "deepseek-chat",
        tg_bot_token_set=checks["tg_bot_token"][0],
        tg_chat_id=cfg.tg_chat_id or "",
        tg_proxy=cfg.tg_proxy or "",
        encryption_warning=warning,
        config_revision=int(getattr(cfg, "config_revision", 1) or 1),
        updated_at=cfg.updated_at,
    )


@router.put("/config", response_model=SystemConfigOut)
def update_config(data: SystemConfigUpdate, db: Session = Depends(get_db)):
    cfg = db.query(SystemConfig).first()
    if not cfg:
        cfg = SystemConfig(id=1)
        db.add(cfg)
        db.commit()
        db.refresh(cfg)

    if data.binance_live_api_key:
        cfg.binance_live_api_key_enc = encrypt_value(data.binance_live_api_key)
    if data.binance_live_secret_key:
        cfg.binance_live_secret_key_enc = encrypt_value(data.binance_live_secret_key)
    if data.binance_sim_api_key:
        cfg.binance_sim_api_key_enc = encrypt_value(data.binance_sim_api_key)
    if data.binance_sim_secret_key:
        cfg.binance_sim_secret_key_enc = encrypt_value(data.binance_sim_secret_key)
    if data.binance_proxy is not None:
        cfg.binance_proxy = data.binance_proxy
    if data.bybit_live_api_key:
        cfg.bybit_live_api_key_enc = encrypt_value(data.bybit_live_api_key)
    if data.bybit_live_secret_key:
        cfg.bybit_live_secret_key_enc = encrypt_value(data.bybit_live_secret_key)
    if data.bybit_sim_api_key:
        cfg.bybit_sim_api_key_enc = encrypt_value(data.bybit_sim_api_key)
    if data.bybit_sim_secret_key:
        cfg.bybit_sim_secret_key_enc = encrypt_value(data.bybit_sim_secret_key)
    if data.bybit_proxy is not None:
        cfg.bybit_proxy = data.bybit_proxy

    if data.okx_live_api_key is not None and data.okx_live_api_key:
        cfg.okx_api_key_enc = encrypt_value(data.okx_live_api_key)
    if data.okx_live_secret_key is not None and data.okx_live_secret_key:
        cfg.okx_secret_key_enc = encrypt_value(data.okx_live_secret_key)
    if data.okx_live_passphrase is not None and data.okx_live_passphrase:
        cfg.okx_passphrase_enc = encrypt_value(data.okx_live_passphrase)
    if data.okx_sim_api_key is not None and data.okx_sim_api_key:
        cfg.okx_sim_api_key_enc = encrypt_value(data.okx_sim_api_key)
    if data.okx_sim_secret_key is not None and data.okx_sim_secret_key:
        cfg.okx_sim_secret_key_enc = encrypt_value(data.okx_sim_secret_key)
    if data.okx_sim_passphrase is not None and data.okx_sim_passphrase:
        cfg.okx_sim_passphrase_enc = encrypt_value(data.okx_sim_passphrase)
    if data.okx_simulated is not None:
        cfg.okx_simulated = data.okx_simulated
    if data.okx_proxy is not None:
        cfg.okx_proxy = data.okx_proxy
    if data.ai_default_provider is not None:
        cfg.ai_default_provider = data.ai_default_provider
    if data.ai_default_api_key is not None and data.ai_default_api_key:
        cfg.ai_default_api_key_enc = encrypt_value(data.ai_default_api_key)
    if data.ai_default_base_url is not None:
        cfg.ai_default_base_url = data.ai_default_base_url
    if data.ai_default_model is not None:
        cfg.ai_default_model = data.ai_default_model
    if data.tg_bot_token is not None and data.tg_bot_token:
        cfg.tg_bot_token_enc = encrypt_value(data.tg_bot_token)
    if data.tg_chat_id is not None:
        cfg.tg_chat_id = data.tg_chat_id
    if data.tg_proxy is not None:
        cfg.tg_proxy = data.tg_proxy

    cfg.config_revision = func.coalesce(SystemConfig.config_revision, 0) + 1
    db.commit()
    db.refresh(cfg)

    # Safely invalidate cached exchange/adapter clients on credential/env/proxy update (P0-02)
    from app.adapters.factory import invalidate_adapter_cache
    from app.exchange import invalidate_exchange_cache
    invalidate_adapter_cache()
    invalidate_exchange_cache()

    return _build_config_out(cfg)


@router.post("/test-connection")
def test_connection(db: Session = Depends(get_db)):
    """Test connectivity with the currently active API credentials."""
    cfg = db.query(SystemConfig).first()
    mode = "模拟盘" if cfg and cfg.okx_simulated else "实盘"
    try:
        # Call exchange directly so real exceptions are not swallowed
        exchange = get_exchange()
        balance = exchange.fetch_balance({"type": "swap"})

        equity, available = _extract_usdt_balance(balance)

        # If still 0, try to extract from totalEq in info.data[0]
        if equity == 0.0:
            info = balance.get("info", {})
            data = info.get("data", []) if isinstance(info, dict) else []
            if data and isinstance(data[0], dict):
                try:
                    from app.engine import _to_float
                    equity = _to_float(data[0].get("totalEq")) or 0.0
                    available = _to_float(data[0].get("adjEq")) or equity
                except Exception:
                    pass

        # Collect debug info
        debug = {}
        info = balance.get("info", {})
        data = info.get("data", []) if isinstance(info, dict) else []
        if data and isinstance(data[0], dict):
            d0 = data[0]
            debug["totalEq"] = d0.get("totalEq")
            debug["adjEq"] = d0.get("adjEq")
            details = d0.get("details", [])
            debug["details"] = [
                {k: v for k, v in d.items() if k in ("ccy", "eq", "eqUsd", "cashBal", "availEq", "availBal")}
                for d in (details[:5] if isinstance(details, list) else [])
            ]
        debug["top_keys"] = list(balance.keys())
        debug["total"] = balance.get("total")
        debug["free_usdt"] = (balance.get("free") or {}).get("USDT")

        return {
            "ok": True,
            "mode": mode,
            "equity": equity,
            "available": available,
            "message": f"{mode} API 连接成功，权益 {equity:.2f} USDT，可用 {available:.2f} USDT",
            "debug": debug,
        }
    except Exception as e:
        return {
            "ok": False,
            "mode": mode,
            "equity": 0.0,
            "available": 0.0,
            "message": f"{mode} API 连接失败：{str(e)}",
        }


def _resolve_position_mode_adapter(
    db: Session,
    *,
    environment: Optional[str],
    expected_config_revision: Optional[int],
    is_write: bool,
):
    from app.adapters.factory import get_adapter
    from app.exceptions import ConfigurationError, redact_sensitive
    from app.execution.context import build_execution_context, normalize_environment

    cfg = db.query(SystemConfig).first()
    if cfg is None:
        raise HTTPException(409, "系统配置未初始化")

    current_rev = int(getattr(cfg, "config_revision", 1) or 1)
    if expected_config_revision is not None and int(expected_config_revision) != current_rev:
        raise HTTPException(409, "配置已变更，请刷新页面核对环境后重试")

    if environment is not None and str(environment).strip():
        try:
            env = normalize_environment(environment)
        except ConfigurationError as exc:
            raise HTTPException(400, str(exc)) from None
    else:
        if is_write and not bool(cfg.okx_simulated):
            raise HTTPException(409, "当前为实盘模式，修改持仓模式必须显式指定 environment='live'")
        env = "demo" if bool(cfg.okx_simulated) else "live"

    try:
        ctx, creds = build_execution_context(cfg, exchange="okx", environment=env)
        creds.require_complete()
        adapter = get_adapter(ctx, creds, public_only=False)
    except Exception as exc:
        raise HTTPException(409, redact_sensitive(exc)) from None
    return ctx, adapter


@router.get("/position-mode")
def get_position_mode(environment: Optional[str] = None, db: Session = Depends(get_db)):
    """Get current OKX position mode via scoped OKXAdapter."""
    ctx, adapter = _resolve_position_mode_adapter(
        db,
        environment=environment,
        expected_config_revision=None,
        is_write=False,
    )
    try:
        mode = adapter.get_position_mode()
        return {
            "ok": True,
            "mode": mode,
            "mode_label": _position_mode_label(mode),
            "environment": ctx.environment,
            "account_id": ctx.account_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取持仓模式失败: {str(e)}")


@router.put("/position-mode")
def set_position_mode(data: PositionModeUpdate, db: Session = Depends(get_db)):
    """Switch OKX position mode between net_mode and long_short_mode via scoped OKXAdapter."""
    from app.exceptions import OrderSubmissionError

    ctx, adapter = _resolve_position_mode_adapter(
        db,
        environment=data.environment,
        expected_config_revision=data.expected_config_revision,
        is_write=True,
    )
    try:
        mode = adapter.set_position_mode(data.mode) or data.mode
        env_label = "模拟盘" if ctx.is_demo else "实盘"
        return {
            "ok": True,
            "mode": mode,
            "mode_label": _position_mode_label(mode),
            "environment": ctx.environment,
            "account_id": ctx.account_id,
            "message": f"已切换为{_position_mode_label(mode)}（{env_label}）",
        }
    except HTTPException:
        raise
    except OrderSubmissionError as e:
        error_text = str(e)
        if _is_okx_mode_switch_blocked(error_text):
            raise HTTPException(
                status_code=400,
                detail=(
                    "OKX 不允许切换持仓模式：请先取消所有挂单、平掉全部持仓，并停止交易机器人后重试。"
                ),
            )
        raise HTTPException(status_code=400, detail=error_text)
    except Exception as e:
        error_text = str(e)
        if _is_okx_mode_switch_blocked(error_text):
            raise HTTPException(
                status_code=400,
                detail=(
                    "OKX 不允许切换持仓模式：请先取消所有挂单、平掉全部持仓，并停止交易机器人后重试。"
                ),
            )
        raise HTTPException(status_code=500, detail=f"切换持仓模式失败: {error_text}")


class TelegramTestRequest(BaseModel):
    tg_bot_token: str = ""
    tg_chat_id: str = ""
    tg_proxy: str = ""


@router.post("/test-telegram")
def test_telegram(data: TelegramTestRequest, db: Session = Depends(get_db)):
    """Send a Telegram test message using the provided (or saved) credentials."""
    from app.telegram_notify import test_notification
    from app.config import decrypt_value

    token = data.tg_bot_token.strip()
    chat_id = data.tg_chat_id.strip()
    proxy = data.tg_proxy.strip()

    # Fall back to saved config if fields are empty
    if not token or not chat_id:
        cfg = db.query(SystemConfig).first()
        if cfg:
            if not token:
                token = decrypt_value(cfg.tg_bot_token_enc or "")
            if not chat_id:
                chat_id = cfg.tg_chat_id or ""
            if not proxy:
                proxy = cfg.tg_proxy or ""

    ok, message = test_notification(token, chat_id, proxy)
    return {"ok": ok, "message": message}



class BinanceConnectionTest(BaseModel):
    environment: Literal["sim", "live"]


@router.post("/test-binance")
def test_binance_connection(data: BinanceConnectionTest, db: Session = Depends(get_db)):
    """只读取指定环境的账户信息，不提交订单。"""
    from app.binance_connection import read_account
    cfg = db.query(SystemConfig).first()
    if not cfg:
        raise HTTPException(400, "请先保存币安配置")
    prefix = "binance_sim" if data.environment == "sim" else "binance_live"
    from app.config import decrypt_value
    key = decrypt_value(getattr(cfg, prefix + "_api_key_enc"))
    secret = decrypt_value(getattr(cfg, prefix + "_secret_key_enc"))
    if not key or not secret:
        raise HTTPException(400, "该环境缺少 API Key 或 Secret Key，请先保存完整配置")
    try:
        read_account(key, secret, data.environment == "sim", cfg.binance_proxy or "")
        return {"ok": True, "message": "账户读取成功，仅验证 U 本位合约账户访问，未提交订单"}
    except Exception:
        # 不将带签名的请求地址或密钥写入响应。
        raise HTTPException(502, "币安账户读取失败，请检查该环境的密钥、账户权限、IP 限制、代理和服务器时间")


class ExchangeConnectionTest(BaseModel):
    exchange: Literal["okx", "binance", "bybit"]
    environment: Literal["sim", "live"] = "sim"


@router.post("/test-exchange")
def test_exchange_connection(data: ExchangeConnectionTest):
    """Unified read-only connection test for OKX, Binance, or Bybit."""
    from app.venues import test_venue_connection
    try:
        return test_venue_connection(data.exchange, simulated=(data.environment == "sim"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"{data.exchange.upper()} 账户读取失败: {exc}")
