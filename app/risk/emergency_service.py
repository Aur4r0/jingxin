"""Unified EmergencyService for persistent emergency stop and verified close-all (P0-05)."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import text

from app.adapters.base import ExchangeAdapter, to_canonical_swap_symbol
from app.adapters.factory import get_adapter
from app.decimal_utils import to_decimal
from app.exceptions import redact_sensitive
from app.execution.context import (
    VALID_EXCHANGES,
    build_execution_context,
    normalize_environment,
    normalize_exchange,
)
from app.models import EmergencyOperation, RiskEvent, Strategy, SystemConfig
from app.risk.account_limits import account_risk_coordinator
from app.time_utils import utc_now_naive

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmergencyScope:
    exchanges: tuple[str, ...] = ()
    environment: str = "demo"   # explicit environment; NEVER silently includes unselected env
    account_id: str | None = None
    strategy_id: int | None = None
    all_configured_accounts: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "exchanges": list(self.exchanges),
            "environment": self.environment,
            "account_id": self.account_id,
            "strategy_id": self.strategy_id,
            "all_configured_accounts": self.all_configured_accounts,
        }


def _parse_active_scopes(scope_raw: Any) -> list[dict[str, Any]]:
    """Parse stored emergency_stop_scope JSON into a list of scope dicts."""
    if isinstance(scope_raw, str):
        try:
            parsed = json.loads(scope_raw or "{}")
        except Exception:
            return [{}]
    elif isinstance(scope_raw, dict):
        parsed = scope_raw
    else:
        return [{}]

    if not isinstance(parsed, dict) or not parsed:
        return [{}]
    if isinstance(parsed.get("scopes"), list):
        scopes = [s for s in parsed["scopes"] if isinstance(s, dict)]
        return scopes or [{}]
    return [parsed]


def _scope_matches(
    scope: dict[str, Any],
    *,
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
) -> bool:
    if not isinstance(scope, dict) or not scope or scope.get("all_configured_accounts"):
        return True

    scope_env = scope.get("environment")
    if scope_env and environment and scope_env != environment:
        return False

    scope_exchanges = scope.get("exchanges") or []
    if scope_exchanges and exchange and exchange not in scope_exchanges:
        return False

    scope_acct = scope.get("account_id")
    if scope_acct and account_id and scope_acct != account_id:
        return False

    return True


def _merge_emergency_scope(
    *,
    existing_active: bool,
    existing_scope_raw: str,
    new_scope: EmergencyScope,
) -> str:
    """Merge a new emergency scope into existing active scopes without overwriting them."""
    new_dict = new_scope.to_dict()
    if not existing_active:
        return json.dumps(new_dict, ensure_ascii=False)
    if new_dict.get("all_configured_accounts"):
        return json.dumps(new_dict, ensure_ascii=False)

    existing_scopes = _parse_active_scopes(existing_scope_raw)
    for sc in existing_scopes:
        if not sc or sc.get("all_configured_accounts"):
            return json.dumps(sc or {"all_configured_accounts": True}, ensure_ascii=False)

    merged: list[dict[str, Any]] = []
    for sc in existing_scopes:
        if sc not in merged:
            merged.append(sc)
    if new_dict not in merged:
        merged.append(new_dict)
    if len(merged) == 1:
        return json.dumps(merged[0], ensure_ascii=False)
    return json.dumps({"scopes": merged}, ensure_ascii=False)


def _read_fresh_emergency_row(db) -> tuple[bool, str, str]:
    """Read committed emergency_stop state bypassing ORM identity-map cache and stale snapshots."""
    # First check uncommitted in-session SystemConfig mutations (for single-session unit tests)
    try:
        for obj in list(getattr(db, "new", ())) + list(getattr(db, "dirty", ())):
            if isinstance(obj, SystemConfig):
                return (
                    bool(getattr(obj, "emergency_stop_active", False)),
                    str(getattr(obj, "emergency_stop_reason", "") or ""),
                    str(getattr(obj, "emergency_stop_scope", "{}") or "{}"),
                )
    except Exception:
        pass

    # Query via a fresh short-lived DB connection to see commits from other threads immediately
    try:
        bind = db.get_bind()
        if bind is not None:
            with bind.connect() as conn:
                row = conn.execute(
                    text(
                        "SELECT emergency_stop_active, emergency_stop_reason, emergency_stop_scope "
                        "FROM system_config LIMIT 1"
                    )
                ).first()
                if row is not None:
                    return bool(row[0]), str(row[1] or ""), str(row[2] or "{}")
                return False, "", "{}"
    except Exception:
        pass

    # Fallback to ORM query with populate_existing
    cfg = db.query(SystemConfig).execution_options(populate_existing=True).first()
    if not cfg:
        return False, "", "{}"
    return (
        bool(getattr(cfg, "emergency_stop_active", False)),
        str(getattr(cfg, "emergency_stop_reason", "") or ""),
        str(getattr(cfg, "emergency_stop_scope", "{}") or "{}"),
    )


def is_emergency_stopped(
    db,
    *,
    exchange: str | None = None,
    environment: str | None = None,
    account_id: str | None = None,
) -> tuple[bool, str]:
    """Check whether persistent emergency stop blocks new risk-increasing orders."""
    active, raw_reason, raw_scope = _read_fresh_emergency_row(db)
    if not active:
        return False, ""
    reason = raw_reason or "已触发全局紧急停止，禁止新增风险敞口"
    scopes = _parse_active_scopes(raw_scope)
    for sc in scopes:
        if _scope_matches(sc, exchange=exchange, environment=environment, account_id=account_id):
            return True, reason
    return False, ""


class EmergencyService:
    """Coordinated, persistent, idempotent emergency pause & verified close-all service."""

    def __init__(
        self,
        *,
        stop_job_callback: Callable[[int], None] | None = None,
        adapter_resolver: Callable[[Any, str, str], tuple[Any, ExchangeAdapter]] | None = None,
    ) -> None:
        self._stop_job = stop_job_callback
        self._adapter_resolver = adapter_resolver

    def _resolve_adapter(self, cfg: SystemConfig, exchange: str, environment: str) -> tuple[Any, ExchangeAdapter]:
        if self._adapter_resolver is not None:
            return self._adapter_resolver(cfg, exchange, environment)
        ctx, creds = build_execution_context(cfg, exchange=exchange, environment=environment)
        return ctx, get_adapter(ctx, creds, public_only=False)

    def _disable_matching_strategies(self, db, scope: EmergencyScope) -> list[int]:
        q = db.query(Strategy).filter(Strategy.enabled == True)
        if scope.strategy_id is not None:
            q = q.filter(Strategy.id == scope.strategy_id)
        if scope.exchanges:
            q = q.filter(Strategy.exchange.in_(list(scope.exchanges)))
        strategies = q.all()
        paused_ids: list[int] = []
        for s in strategies:
            s_env = (getattr(s, "execution_environment", None) or "demo").strip().lower()
            if not scope.all_configured_accounts and scope.environment and s_env != scope.environment:
                continue
            s.enabled = False
            paused_ids.append(s.id)
        db.commit()
        if self._stop_job:
            for sid in paused_ids:
                try:
                    self._stop_job(sid)
                except Exception:
                    logger.warning("Failed to remove scheduler job for strategy %s", sid)
        return paused_ids

    def pause_trading(
        self,
        db,
        *,
        scope: EmergencyScope,
        reason: str = "用户触发紧急暂停",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        idem = idempotency_key or f"pause:{uuid.uuid4().hex[:16]}"
        existing = db.query(EmergencyOperation).filter(EmergencyOperation.idempotency_key == idem).first()
        if existing:
            return json.loads(existing.result_json or "{}")

        cfg = db.query(SystemConfig).first()
        if not cfg:
            cfg = SystemConfig(id=1)
            db.add(cfg)
            db.flush()

        prev_active = bool(getattr(cfg, "emergency_stop_active", False))
        prev_scope = str(getattr(cfg, "emergency_stop_scope", "{}") or "{}")
        cfg.emergency_stop_active = True
        cfg.emergency_stop_reason = reason
        cfg.emergency_stop_scope = _merge_emergency_scope(
            existing_active=prev_active,
            existing_scope_raw=prev_scope,
            new_scope=scope,
        )
        cfg.emergency_stop_at = utc_now_naive()
        db.commit()

        # Linearization barrier: snapshot any risk orders that entered submission before stop committed
        in_flight = account_risk_coordinator.get_in_flight_submissions(
            environment=scope.environment,
            exchanges=scope.exchanges,
            account_id=scope.account_id,
            all_configured_accounts=scope.all_configured_accounts,
        )

        paused_ids = self._disable_matching_strategies(db, scope)

        op_id = uuid.uuid4().hex[:16]
        payload = {
            "ok": True,
            "operation_id": op_id,
            "action": "pause",
            "status": "COMPLETED",
            "emergency_stop_active": True,
            "scope": scope.to_dict(),
            "paused_count": len(paused_ids),
            "paused_strategy_ids": paused_ids,
            "in_flight_orders": in_flight,
            "message": f"已激活持久化紧急停止并暂停 {len(paused_ids)} 个策略（重启后不会自动恢复）",
        }
        db.add(EmergencyOperation(
            operation_id=op_id,
            idempotency_key=idem,
            action="pause",
            scope_json=json.dumps(scope.to_dict(), ensure_ascii=False),
            status="COMPLETED",
            result_json=json.dumps(payload, ensure_ascii=False),
        ))
        db.add(RiskEvent(
            exchange=",".join(scope.exchanges) or "ALL",
            environment=scope.environment,
            account_id=scope.account_id or "ALL",
            event_type="emergency_stop",
            severity="critical",
            message=reason,
            details_json=json.dumps(payload, ensure_ascii=False),
        ))
        db.commit()
        return payload

    def resume_trading(self, db, *, reason: str = "用户手动解除紧急停止") -> dict[str, Any]:
        cfg = db.query(SystemConfig).first()
        if not cfg:
            return {"ok": True, "emergency_stop_active": False, "message": "当前未处于紧急停止状态"}
        cfg.emergency_stop_active = False
        cfg.emergency_stop_reason = ""
        cfg.emergency_stop_scope = "{}"
        cfg.emergency_stop_at = None
        db.add(RiskEvent(
            exchange="ALL",
            environment="ALL",
            account_id="ALL",
            event_type="emergency_resume",
            severity="info",
            message=reason,
            details_json="{}",
        ))
        db.commit()
        return {
            "ok": True,
            "emergency_stop_active": False,
            "message": "已解除全局紧急停止状态（被暂停的策略仍需手动重新启用）",
        }

    def close_all_positions(
        self,
        db,
        *,
        scope: EmergencyScope,
        reason: str = "用户触发一键全平",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        idem = idempotency_key or f"close_all:{uuid.uuid4().hex[:16]}"
        existing = db.query(EmergencyOperation).filter(EmergencyOperation.idempotency_key == idem).first()
        if existing:
            return json.loads(existing.result_json or "{}")

        op_id = uuid.uuid4().hex[:16]
        op = EmergencyOperation(
            operation_id=op_id,
            idempotency_key=idem,
            action="close_all",
            scope_json=json.dumps(scope.to_dict(), ensure_ascii=False),
            status="IN_PROGRESS",
            result_json="{}",
        )
        db.add(op)

        cfg = db.query(SystemConfig).first()
        if not cfg:
            cfg = SystemConfig(id=1)
            db.add(cfg)
            db.flush()

        # Step 2 & 3: Persist emergency stop (merging with any active scope) & stop scheduled strategies immediately
        prev_active = bool(getattr(cfg, "emergency_stop_active", False))
        prev_scope = str(getattr(cfg, "emergency_stop_scope", "{}") or "{}")
        cfg.emergency_stop_active = True
        cfg.emergency_stop_reason = reason
        cfg.emergency_stop_scope = _merge_emergency_scope(
            existing_active=prev_active,
            existing_scope_raw=prev_scope,
            new_scope=scope,
        )
        cfg.emergency_stop_at = utc_now_naive()
        db.commit()

        in_flight = account_risk_coordinator.get_in_flight_submissions(
            environment=scope.environment,
            exchanges=scope.exchanges,
            account_id=scope.account_id,
            all_configured_accounts=scope.all_configured_accounts,
        )

        paused_ids = self._disable_matching_strategies(db, scope)

        # Determine target exchanges strictly from explicit scope (never silently cross environments)
        env = normalize_environment(scope.environment)
        target_exchanges = (
            [normalize_exchange(e) for e in scope.exchanges]
            if scope.exchanges
            else list(VALID_EXCHANGES)
        )

        account_reports: list[dict[str, Any]] = []
        any_failed = False
        any_unknown = False
        any_partial = False
        total_confirmed_flat = 0
        manual_items: list[dict[str, Any]] = []

        for ex in target_exchanges:
            acct_report: dict[str, Any] = {
                "exchange": ex,
                "environment": env,
                "account_id": "",
                "status": "CONFIRMED_FLAT",
                "canceled_entry_orders": 0,
                "positions": [],
                "error": "",
            }
            try:
                ctx, adapter = self._resolve_adapter(cfg, ex, env)
                acct_report["account_id"] = ctx.account_id
                if scope.account_id and ctx.account_id != scope.account_id:
                    continue
            except Exception as exc:
                # If user selected all_configured_accounts and this venue has no keys, skip cleanly
                if scope.all_configured_accounts and not scope.exchanges and "缺少完整 API 凭据" in str(exc):
                    continue
                acct_report["status"] = "UNKNOWN"
                acct_report["error"] = redact_sensitive(exc)
                any_unknown = True
                manual_items.append({"exchange": ex, "environment": env, "reason": acct_report["error"]})
                account_reports.append(acct_report)
                continue

            # Cancel risk-increasing open entry orders first
            try:
                acct_report["canceled_entry_orders"] = adapter.cancel_open_orders(entry_only=True)
            except Exception as exc:
                acct_report["error"] = f"撤销开仓挂单失败: {redact_sensitive(exc)}"
                any_failed = True
                manual_items.append({"exchange": ex, "environment": env, "reason": acct_report["error"]})

            # Fetch live positions
            try:
                live_positions = adapter.fetch_positions()
            except Exception as exc:
                acct_report["status"] = "UNKNOWN"
                acct_report["error"] = f"读取持仓失败，状态未知: {redact_sensitive(exc)}"
                any_unknown = True
                manual_items.append({"exchange": ex, "environment": env, "reason": acct_report["error"]})
                account_reports.append(acct_report)
                continue

            if not live_positions:
                acct_report["status"] = "CONFIRMED_FLAT"
                account_reports.append(acct_report)
                continue

            for pos in live_positions:
                raw_sym = pos.get("symbol", "")
                sym = to_canonical_swap_symbol(raw_sym) or str(raw_sym)
                side = str(pos.get("side", "")).lower()
                if side in ("buy", "long"):
                    side = "long"
                elif side in ("sell", "short"):
                    side = "short"
                qty = abs(to_decimal(pos.get("contracts"), default=Decimal("0")))
                if qty <= 0 or side not in ("long", "short"):
                    continue

                pos_entry: dict[str, Any] = {
                    "symbol": sym,
                    "side": side,
                    "initial_qty": str(qty),
                    "filled_qty": "0",
                    "remaining_qty": str(qty),
                    "order_id": "",
                    "canceled_tpsl": 0,
                    "status": "SUBMITTED",
                    "error": "",
                }

                # Submit reduce-only close order
                try:
                    cid = f"jxE{op_id[:8]}{abs(hash((ex, sym, side))) % 100000:05d}"[:32]
                    close_order = adapter.close_position(sym, side, qty, client_order_id=cid)
                    oid = str((close_order or {}).get("id") or "")
                    pos_entry["order_id"] = oid
                except Exception as exc:
                    pos_entry["status"] = "FAILED"
                    pos_entry["error"] = redact_sensitive(exc)
                    any_failed = True
                    manual_items.append({"exchange": ex, "symbol": sym, "side": side, "reason": pos_entry["error"]})
                    acct_report["positions"].append(pos_entry)
                    continue

                # Query order fill status
                if pos_entry["order_id"]:
                    try:
                        fetched = adapter.fetch_order(pos_entry["order_id"], sym)
                        filled = to_decimal((fetched or {}).get("filled"), default=Decimal("0"))
                        pos_entry["filled_qty"] = str(filled)
                    except Exception as exc:
                        pos_entry["error"] = f"平仓成交确认失败: {redact_sensitive(exc)}"

                # Re-verify live position before touching TP/SL!
                try:
                    post_positions = adapter.fetch_positions(sym)
                    rem_qty = Decimal("0")
                    for pp in post_positions:
                        pp_sym = to_canonical_swap_symbol(pp.get("symbol", ""))
                        pp_side = str(pp.get("side", "")).lower()
                        pp_side = "long" if pp_side in ("buy", "long") else ("short" if pp_side in ("sell", "short") else pp_side)
                        if pp_sym == sym and pp_side == side:
                            rem_qty += abs(to_decimal(pp.get("contracts"), default=Decimal("0")))
                    pos_entry["remaining_qty"] = str(rem_qty)

                    if rem_qty <= 0:
                        # Confirmed flat! Now safely cancel TP/SL protection orders.
                        pos_entry["status"] = "CONFIRMED_FLAT"
                        total_confirmed_flat += 1
                        try:
                            pos_entry["canceled_tpsl"] = adapter.cancel_position_tpsl(sym, side)
                        except Exception as tpsl_exc:
                            pos_entry["error"] = f"已归零但清理保护单失败: {redact_sensitive(tpsl_exc)}"
                            manual_items.append({"exchange": ex, "symbol": sym, "side": side, "reason": pos_entry["error"]})
                    else:
                        # Position NOT flat! DO NOT delete protection orders!
                        pos_entry["status"] = "PARTIAL_SUCCESS" if to_decimal(pos_entry["filled_qty"], default=Decimal("0")) > 0 else "FAILED"
                        any_partial = True
                        manual_items.append({
                            "exchange": ex,
                            "symbol": sym,
                            "side": side,
                            "remaining_qty": str(rem_qty),
                            "reason": "仍有剩余持仓，已保留原有保护单，请人工核对处理",
                        })
                except Exception as verify_exc:
                    # Cannot confirm flat -> mark UNKNOWN, DO NOT delete protection orders!
                    pos_entry["status"] = "UNKNOWN"
                    pos_entry["error"] = f"平仓后仓位核对失败（已保留保护单）: {redact_sensitive(verify_exc)}"
                    any_unknown = True
                    manual_items.append({"exchange": ex, "symbol": sym, "side": side, "reason": pos_entry["error"]})

                acct_report["positions"].append(pos_entry)

            pos_statuses = {p["status"] for p in acct_report["positions"]}
            if "UNKNOWN" in pos_statuses:
                acct_report["status"] = "UNKNOWN"
            elif "FAILED" in pos_statuses and "CONFIRMED_FLAT" not in pos_statuses:
                acct_report["status"] = "FAILED"
            elif "PARTIAL_SUCCESS" in pos_statuses or ("FAILED" in pos_statuses and "CONFIRMED_FLAT" in pos_statuses):
                acct_report["status"] = "PARTIAL_SUCCESS"
            else:
                acct_report["status"] = "CONFIRMED_FLAT"
            account_reports.append(acct_report)

        if any_unknown and not total_confirmed_flat and not any_failed:
            overall_status = "UNKNOWN"
        elif any_failed and not total_confirmed_flat and not any_partial:
            overall_status = "FAILED"
        elif any_failed or any_partial or any_unknown:
            overall_status = "PARTIAL_SUCCESS"
        else:
            overall_status = "CONFIRMED_FLAT"

        closed_flat_items = [
            p for a in account_reports for p in a["positions"] if p["status"] == "CONFIRMED_FLAT"
        ]
        failed_items = [
            p for a in account_reports for p in a["positions"] if p["status"] != "CONFIRMED_FLAT"
        ]

        result = {
            "ok": overall_status == "CONFIRMED_FLAT",
            "operation_id": op_id,
            "action": "close_all",
            "status": overall_status,
            "emergency_stop_active": True,
            "scope": scope.to_dict(),
            "paused_strategy_ids": paused_ids,
            "in_flight_orders": in_flight,
            "closed_count": len(closed_flat_items),
            "failed_count": len(failed_items),
            "accounts": account_reports,
            "manual_attention_items": manual_items,
            "message": (
                f"紧急全平完成，已确认 {len(closed_flat_items)} 个仓位归零并清理保护单"
                if overall_status == "CONFIRMED_FLAT"
                else f"紧急全平状态：{overall_status}（已确认归零 {len(closed_flat_items)} 个，需人工核对 {len(manual_items)} 项）"
            ),
        }

        op.status = overall_status
        op.result_json = json.dumps(result, ensure_ascii=False)
        db.add(RiskEvent(
            exchange=",".join(target_exchanges),
            environment=env,
            account_id=scope.account_id or "ALL",
            event_type="emergency_close",
            severity="critical",
            message=result["message"],
            details_json=json.dumps(result, ensure_ascii=False),
        ))
        db.commit()
        return result
