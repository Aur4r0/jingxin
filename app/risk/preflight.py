"""Read-only Preflight Check before enabling live auto-trading (Phase 5.2)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any, Callable

from app.accounting.pnl_service import get_scoped_ledger_sync_state
from app.adapters.base import ExchangeAdapter
from app.adapters.factory import get_adapter
from app.decimal_utils import to_decimal
from app.exceptions import ExchangeUnsupportedCapabilityError, mask_account_id, redact_sensitive
from app.execution.context import (
    ExecutionContext,
    build_execution_context,
    check_live_open_authorization,
    normalize_environment,
    normalize_exchange,
)
from app.execution.order_state import OrderState, ProtectionState
from app.models import ExecutionIntent, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.risk.emergency_service import is_emergency_stopped
from app.risk_guard import is_daily_loss_protection_active
from app.time_utils import utc_now_naive

logger = logging.getLogger(__name__)


@dataclass
class PreflightItem:
    key: str
    label: str
    passed: bool
    level: str  # "blocker" | "warning"
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "passed": self.passed,
            "level": self.level,
            "detail": self.detail,
        }


def run_preflight_check(
    db,
    *,
    exchange: str = "okx",
    environment: str = "live",
    symbols: list[str] | None = None,
    strategy: Any = None,
    adapter_override: ExchangeAdapter | None = None,
) -> dict[str, Any]:
    """Run strictly read-only health checks before allowing live auto-trading.

    NEVER places any order or mutates exchange state.
    """
    ex = normalize_exchange(exchange)
    env = normalize_environment(environment)
    cfg = db.query(SystemConfig).first()
    ctx, creds = build_execution_context(cfg, exchange=ex, environment=env)

    items: list[PreflightItem] = []

    # 1. Account environment & live authorization
    items.append(PreflightItem(
        key="environment",
        label="当前账户环境",
        passed=env in ("demo", "live"),
        level="blocker",
        detail=f"{ex.upper()} / {'实盘 (LIVE)' if env == 'live' else '模拟盘 (DEMO)'} / 账户 {mask_account_id(ctx.account_id)}",
    ))
    if env == "live" and strategy is not None:
        auth = check_live_open_authorization(strategy, environment="live")
        items.append(PreflightItem(
            key="live_enabled",
            label="实盘交易授权开关",
            passed=auth.authorized,
            level="blocker",
            detail="已显式开启实盘授权 (live_enabled=True)" if auth.authorized else auth.reason,
        ))

    # 2. Emergency stop state
    stopped, stop_reason = is_emergency_stopped(
        db, exchange=ex, environment=env, account_id=ctx.account_id
    )
    items.append(PreflightItem(
        key="emergency_stop",
        label="紧急停止状态",
        passed=not stopped,
        level="blocker",
        detail="正常（未处于紧急停止）" if not stopped else f"已激活紧急停止：{stop_reason}",
    ))

    # 3. API credentials completeness
    creds_ok = creds.is_complete or adapter_override is not None
    items.append(PreflightItem(
        key="credentials",
        label="API 凭据完整性",
        passed=creds_ok,
        level="blocker",
        detail="凭据完整且与当前环境隔离" if creds_ok else f"缺少 {ex.upper()} {env} 完整凭据（严禁跨环境回退）",
    ))

    adapter: ExchangeAdapter | None = adapter_override
    if adapter is None and creds.is_complete:
        try:
            adapter = get_adapter(ctx, creds, public_only=False)
        except Exception as exc:
            items.append(PreflightItem(
                key="connection",
                label="交易所连接状态",
                passed=False,
                level="blocker",
                detail=f"客户端初始化失败: {redact_sensitive(exc)}",
            ))

    # 4-9. Exchange read-only checks (balance, positions, open orders, position mode, specs, ticker)
    if adapter is not None:
        # 4. Balance & connection
        try:
            bal = adapter.fetch_balance()
            from app.engine import _extract_usdt_balance
            eq, avail = _extract_usdt_balance(bal)
            items.append(PreflightItem(
                key="connection",
                label="交易所连接状态",
                passed=True,
                level="blocker",
                detail=f"{ex.upper()} 只读连接正常",
            ))
            items.append(PreflightItem(
                key="balance",
                label="账户余额",
                passed=eq > 0,
                level="blocker",
                detail=f"总权益 {eq:.2f} USDT，可用 {avail:.2f} USDT" if eq > 0 else "USDT 权益为 0，请检查资金划转",
            ))
        except Exception as exc:
            items.append(PreflightItem(
                key="connection",
                label="交易所连接状态",
                passed=False,
                level="blocker",
                detail=f"连接或余额读取失败: {redact_sensitive(exc)}",
            ))
            items.append(PreflightItem(
                key="balance",
                label="账户余额",
                passed=False,
                level="blocker",
                detail="无法确认账户余额（Fail Closed）",
            ))

        # 5. Position mode (warning if unsupported by venue)
        try:
            mode = adapter.get_position_mode()
            items.append(PreflightItem(
                key="position_mode",
                label="持仓模式",
                passed=True,
                level="warning",
                detail=f"当前模式: {mode}",
            ))
        except ExchangeUnsupportedCapabilityError as exc:
            items.append(PreflightItem(
                key="position_mode",
                label="持仓模式",
                passed=True,
                level="warning",
                detail=str(exc),
            ))
        except Exception as exc:
            items.append(PreflightItem(
                key="position_mode",
                label="持仓模式",
                passed=False,
                level="warning",
                detail=f"持仓模式查询失败: {redact_sensitive(exc)}",
            ))

        # 6. Live positions
        try:
            positions = adapter.fetch_positions()
            items.append(PreflightItem(
                key="positions",
                label="实时持仓",
                passed=True,
                level="blocker",
                detail=f"实时持仓读取成功，当前 {len(positions)} 个活跃仓位",
            ))
        except Exception as exc:
            items.append(PreflightItem(
                key="positions",
                label="实时持仓",
                passed=False,
                level="blocker",
                detail=f"实时持仓读取失败: {redact_sensitive(exc)}",
            ))

        # 7. Open orders
        check_syms = list(symbols or [])
        if strategy is not None and not check_syms:
            check_syms = list(getattr(strategy, "symbols", []) or [])
        first_sym = check_syms[0] if check_syms else "BTC-USDT-SWAP"

        try:
            open_orders = adapter.fetch_open_orders(first_sym)
            items.append(PreflightItem(
                key="open_orders",
                label="挂单状态",
                passed=True,
                level="blocker",
                detail=f"挂单查询正常（{first_sym}: {len(open_orders)} 笔未成交）",
            ))
        except Exception as exc:
            items.append(PreflightItem(
                key="open_orders",
                label="挂单状态",
                passed=False,
                level="blocker",
                detail=f"挂单查询失败: {redact_sensitive(exc)}",
            ))

        # 8. Contract specs
        try:
            specs = adapter.get_market_specs(first_sym)
            specs.validate_linear_usdt()
            items.append(PreflightItem(
                key="market_specs",
                label="合约规格",
                passed=True,
                level="blocker",
                detail=f"{specs.symbol}: tick={specs.tick_size}, step={specs.step_size}, min={specs.min_amount}, ctVal={specs.contract_size}",
            ))
        except Exception as exc:
            items.append(PreflightItem(
                key="market_specs",
                label="合约规格",
                passed=False,
                level="blocker",
                detail=f"合约规格校验失败: {redact_sensitive(exc)}",
            ))

        # 9. Ticker freshness / validity
        try:
            ticker = adapter.fetch_ticker(first_sym)
            last_px = to_decimal((ticker or {}).get("last"), default=Decimal("0"))
            items.append(PreflightItem(
                key="market_data",
                label="行情数据有效期",
                passed=last_px > 0,
                level="blocker",
                detail=f"{first_sym} 最新价 {last_px}" if last_px > 0 else f"{first_sym} 最新价无效",
            ))
        except Exception as exc:
            items.append(PreflightItem(
                key="market_data",
                label="行情数据有效期",
                passed=False,
                level="blocker",
                detail=f"行情读取失败: {redact_sensitive(exc)}",
            ))

    # 10. Risk configuration sanity
    risk_ok = True
    risk_detail = "风控参数正常"
    if strategy is not None:
        lev = int(getattr(strategy, "leverage", 1) or 1)
        pos_u = float(getattr(strategy, "position_usdt", 0) or 0)
        if lev < 1 or lev > 20 or pos_u <= 0:
            risk_ok = False
            risk_detail = f"策略风控参数异常: leverage={lev}, position_usdt={pos_u}"
        elif env == "live" and float(getattr(strategy, "max_daily_loss_pct", 0) or 0) <= 0:
            risk_detail = "建议为实盘策略配置日亏损熔断比例 (max_daily_loss_pct)"
    items.append(PreflightItem(
        key="risk_config",
        label="风控配置",
        passed=risk_ok,
        level="blocker" if not risk_ok else "warning",
        detail=risk_detail,
    ))

    # 11. Scoped Fill ledger sync status (v2.1.2-rc3 Item A: explicit disable vs Fail Closed default)
    sync_info = get_scoped_ledger_sync_state(
        db, exchange=ex, environment=env, account_id=ctx.account_id
    )
    if strategy is not None:
        daily_loss_enabled, _ = is_daily_loss_protection_active(strategy, environment=env)
    else:
        daily_loss_enabled = env == "live"
    items.append(PreflightItem(
        key="fill_ledger",
        label="成交账本同步状态",
        passed=sync_info.trusted,
        level="blocker" if daily_loss_enabled else "warning",
        detail=(
            f"已确认同步 ({sync_info.status.value})"
            if sync_info.trusted
            else (sync_info.reason or f"账本不可信 ({sync_info.status.value})")
        ),
    ))

    # 12. Unknown / unconfirmed orders
    unknown_count = (
        db.query(ExecutionIntent)
        .filter(
            ExecutionIntent.exchange == ex,
            ExecutionIntent.environment == env,
            ExecutionIntent.account_id == ctx.account_id,
            ExecutionIntent.order_state == OrderState.UNKNOWN.value,
        )
        .count()
    )
    items.append(PreflightItem(
        key="unknown_orders",
        label="未确认订单",
        passed=unknown_count == 0,
        level="blocker",
        detail="无未确认订单" if unknown_count == 0 else f"存在 {unknown_count} 笔状态未知订单，请先完成对账",
    ))

    # 13. Unprotected or unknown-protection positions
    unprot_count = (
        db.query(ExecutionIntent)
        .filter(
            ExecutionIntent.exchange == ex,
            ExecutionIntent.environment == env,
            ExecutionIntent.account_id == ctx.account_id,
            ExecutionIntent.order_state.in_([OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value]),
            ExecutionIntent.protection_state.in_([
                ProtectionState.UNPROTECTED.value,
                ProtectionState.FAILED.value,
                ProtectionState.PARTIAL.value,
                ProtectionState.UNKNOWN.value,
            ]),
        )
        .count()
    )
    items.append(PreflightItem(
        key="unprotected_positions",
        label="未保护仓位",
        passed=unprot_count == 0,
        level="blocker",
        detail="无缺失或未知保护单的仓位" if unprot_count == 0 else f"存在 {unprot_count} 笔保护单缺失、部分失败或状态未知的仓位，请先处理",
    ))

    # 13b. Account recovery failure block & live position TP/SL coverage (Round 3 Blocker E1)
    rec_blocked, rec_reason = account_risk_coordinator.is_account_recovery_blocked((ex, env, ctx.account_id))
    items.append(PreflightItem(
        key="account_recovery",
        label="账户恢复状态",
        passed=not rec_blocked,
        level="blocker",
        detail="账户恢复正常" if not rec_blocked else rec_reason,
    ))
    if adapter is not None:
        from app.execution.order_service import order_service
        cov_ok, cov_reason = order_service.verify_account_protection_coverage(
            db, scope=(ex, env, ctx.account_id), adapter=adapter
        )
        items.append(PreflightItem(
            key="position_protection_coverage",
            label="剩余仓位 TP/SL 覆盖核对",
            passed=cov_ok,
            level="blocker",
            detail="所有活跃仓位均具备足额有效 TP/SL 保护" if cov_ok else cov_reason,
        ))

    # 14. Alert channel status (warning only)
    tg_ok = bool(cfg and getattr(cfg, "tg_bot_token_enc", "") and getattr(cfg, "tg_chat_id", ""))
    items.append(PreflightItem(
        key="alert_channel",
        label="告警渠道状态",
        passed=tg_ok,
        level="warning",
        detail="Telegram 告警已配置" if tg_ok else "未配置 Telegram 告警（建议实盘前配置）",
    ))

    blockers_failed = [i for i in items if i.level == "blocker" and not i.passed]
    warnings_failed = [i for i in items if i.level == "warning" and not i.passed]

    return {
        "ok": len(blockers_failed) == 0,
        "can_enable_live": len(blockers_failed) == 0,
        "exchange": ex,
        "environment": env,
        "account_id_masked": mask_account_id(ctx.account_id),
        "blocker_failures": len(blockers_failed),
        "warning_count": len(warnings_failed),
        "items": [i.to_dict() for i in items],
        "checked_at": utc_now_naive().isoformat() + "Z",
        "read_only": True,
    }


def check_live_execution_gate(
    db,
    *,
    strategy: Any,
    context: ExecutionContext | None = None,
    exchange: str | None = None,
    environment: str | None = None,
    require_credentials: bool = True,
    adapter: ExchangeAdapter | None = None,
) -> tuple[bool, str]:
    """Enforce mandatory backend live trading authorization and critical Preflight blockers.

    Strictly read-only and fast (DB + config checks, no network I/O).
    Used by strategy create/update/toggle APIs, startup job loading, and live open execution.
    """
    ex = normalize_exchange(
        context.exchange if context is not None else (exchange or getattr(strategy, "exchange", "okx") or "okx")
    )
    env = (
        context.environment
        if context is not None
        else normalize_environment(environment or getattr(strategy, "execution_environment", "demo") or "demo")
    )
    if env != "live":
        return True, ""

    # 1. Explicit live_enabled authorization
    auth = check_live_open_authorization(strategy, context=context, environment="live")
    if not auth.authorized:
        return False, auth.reason

    cfg = db.query(SystemConfig).first()
    if context is not None:
        acct_id = context.account_id
        _, creds = build_execution_context(cfg, exchange=ex, environment="live")
    else:
        ctx_tmp, creds = build_execution_context(cfg, exchange=ex, environment="live")
        acct_id = ctx_tmp.account_id

    # 2. Emergency stop check
    stopped, stop_reason = is_emergency_stopped(db, exchange=ex, environment="live", account_id=acct_id)
    if stopped:
        return False, f"实盘前检查未通过：{stop_reason}"

    # 3. Live credentials completeness
    if require_credentials and not creds.is_complete:
        return False, f"实盘前检查未通过：缺少 {ex.upper()} 实盘完整 API 凭据（严禁跨环境回退）"

    # 4. Strategy risk parameters sanity
    lev = int(getattr(strategy, "leverage", 1) or 1)
    pos_u = float(getattr(strategy, "position_usdt", 0) or 0)
    if lev < 1 or lev > 20 or pos_u <= 0:
        return False, f"实盘前检查未通过：策略风控参数异常 (leverage={lev}, position_usdt={pos_u})"

    # 5. Unknown / unconfirmed orders blocker
    unknown_count = (
        db.query(ExecutionIntent)
        .filter(
            ExecutionIntent.exchange == ex,
            ExecutionIntent.environment == "live",
            ExecutionIntent.account_id == acct_id,
            ExecutionIntent.order_state == OrderState.UNKNOWN.value,
        )
        .count()
    )
    if unknown_count > 0:
        return False, f"实盘前检查未通过：存在 {unknown_count} 笔状态未知订单，禁止实盘开仓"

    # 6. Unprotected or unknown-protection positions blocker (v2.1.2 P1-01)
    unprot_count = (
        db.query(ExecutionIntent)
        .filter(
            ExecutionIntent.exchange == ex,
            ExecutionIntent.environment == "live",
            ExecutionIntent.account_id == acct_id,
            ExecutionIntent.order_state.in_([OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value]),
            ExecutionIntent.protection_state.in_([
                ProtectionState.UNPROTECTED.value,
                ProtectionState.FAILED.value,
                ProtectionState.PARTIAL.value,
                ProtectionState.UNKNOWN.value,
            ]),
        )
        .count()
    )
    if unprot_count > 0:
        return False, f"实盘前检查未通过：存在 {unprot_count} 笔未完整保护或保护状态未知仓位，禁止实盘开仓"

    # 7. Account recovery block unified with live gate
    rec_blocked, rec_reason = account_risk_coordinator.is_account_recovery_blocked((ex, "live", acct_id))
    if rec_blocked:
        return False, f"实盘前检查未通过：{rec_reason}"

    # 7b. Live position vs effective TP/SL coverage check when adapter is provided (Round 3 Blocker E1)
    if adapter is not None:
        from app.execution.order_service import order_service
        cov_ok, cov_reason = order_service.verify_account_protection_coverage(
            db, scope=(ex, "live", acct_id), adapter=adapter
        )
        if not cov_ok:
            return False, f"实盘前检查未通过：{cov_reason}"

    # 8. Daily loss protection contract (v2.1.2-rc3 Item A):
    #    Cannot bypass live ledger check merely because max_daily_loss_pct == 0;
    #    only explicit daily_loss_protection_enabled=False with max_daily_loss_pct == 0 may bypass.
    dl_active, dl_reason = is_daily_loss_protection_active(strategy, environment="live")
    if dl_active:
        sync_info = get_scoped_ledger_sync_state(
            db, exchange=ex, environment="live", account_id=acct_id
        )
        if not sync_info.trusted:
            prefix = f"{dl_reason}；" if dl_reason else ""
            return False, (
                f"实盘前检查未通过：{prefix}成交账本不可信 ({sync_info.status.value})，"
                f"禁止实盘新增风险：{sync_info.reason}"
            )

    return True, ""
