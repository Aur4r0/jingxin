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

    def resume_trading(
        self,
        db,
        *,
        exchanges: tuple[str, ...] = (),
        environment: str | None = None,
        account_id: str | None = None,
        clear_all: bool = False,
        reason: str = "用户手动解除紧急停止",
    ) -> dict[str, Any]:
        cfg = db.query(SystemConfig).first()
        if not cfg or not bool(getattr(cfg, "emergency_stop_active", False)):
            return {"ok": True, "emergency_stop_active": False, "remaining_scopes": [], "message": "当前未处于紧急停止状态"}

        req_exchanges = tuple(normalize_exchange(e) for e in exchanges if str(e or "").strip())
        req_env = normalize_environment(environment) if (environment is not None and str(environment).strip()) else None
        req_acct = account_id.strip() if (account_id is not None and str(account_id).strip()) else None
        has_scope_filter = bool(req_exchanges or req_env or req_acct)

        if clear_all or not has_scope_filter:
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
                details_json=json.dumps({"clear_all": True, "remaining_scopes": []}, ensure_ascii=False),
            ))
            db.commit()
            return {
                "ok": True,
                "emergency_stop_active": False,
                "remaining_scopes": [],
                "message": "已解除全局紧急停止状态（被暂停的策略仍需手动重新启用）",
            }

        existing_scopes = _parse_active_scopes(str(getattr(cfg, "emergency_stop_scope", "{}") or "{}"))
        remaining: list[dict[str, Any]] = []
        for sc in existing_scopes:
            if not sc or sc.get("all_configured_accounts"):
                if req_acct:
                    remaining.append(sc)
                    continue
                # Split global lock so resuming one scope never unlocks other environments/exchanges
                if req_env:
                    other_env = "live" if req_env == "demo" else "demo"
                    remaining.append({
                        "exchanges": [],
                        "environment": other_env,
                        "account_id": None,
                        "strategy_id": None,
                        "all_configured_accounts": False,
                    })
                    if req_exchanges:
                        rem_ex = [e for e in VALID_EXCHANGES if e not in req_exchanges]
                        if rem_ex:
                            remaining.append({
                                "exchanges": rem_ex,
                                "environment": req_env,
                                "account_id": None,
                                "strategy_id": None,
                                "all_configured_accounts": False,
                            })
                elif req_exchanges:
                    rem_ex = [e for e in VALID_EXCHANGES if e not in req_exchanges]
                    if rem_ex:
                        remaining.append({
                            "exchanges": rem_ex,
                            "environment": None,
                            "account_id": None,
                            "strategy_id": None,
                            "all_configured_accounts": False,
                        })
                else:
                    remaining.append(sc)
                continue

            sc_env = str(sc.get("environment") or "").strip().lower() or None
            sc_acct = str(sc.get("account_id") or "").strip() or None
            sc_exchanges = [str(e).strip().lower() for e in (sc.get("exchanges") or []) if str(e or "").strip()]

            if req_env and sc_env and sc_env != req_env:
                remaining.append(sc)
                continue
            if req_acct and (sc_acct is None or sc_acct != req_acct):
                # Fail-Closed: never narrow or clear an all-accounts scope when only a single account_id is requested
                remaining.append(sc)
                continue

            if req_env and sc_env is None:
                # Scope covers both demo and live; preserve the other environment so live lock is never dropped
                other_env = "live" if req_env == "demo" else "demo"
                if not req_exchanges:
                    updated = dict(sc)
                    updated["environment"] = other_env
                    remaining.append(updated)
                else:
                    base_ex = sc_exchanges if sc_exchanges else list(VALID_EXCHANGES)
                    target_ex = [e for e in base_ex if e in req_exchanges]
                    rem_ex = [e for e in base_ex if e not in req_exchanges]
                    if rem_ex:
                        remaining.append(dict(sc, exchanges=rem_ex))
                    if target_ex:
                        remaining.append(dict(sc, exchanges=target_ex, environment=other_env))
                continue

            if not req_exchanges:
                # Entire matching env/account scope removed
                continue

            if sc_exchanges:
                rem_ex = [e for e in sc_exchanges if e not in req_exchanges]
            else:
                rem_ex = [e for e in VALID_EXCHANGES if e not in req_exchanges]
            if rem_ex:
                updated = dict(sc)
                updated["exchanges"] = rem_ex
                remaining.append(updated)

        deduped: list[dict[str, Any]] = []
        for sc in remaining:
            if sc not in deduped:
                deduped.append(sc)

        if not deduped:
            cfg.emergency_stop_active = False
            cfg.emergency_stop_reason = ""
            cfg.emergency_stop_scope = "{}"
            cfg.emergency_stop_at = None
        else:
            cfg.emergency_stop_active = True
            cfg.emergency_stop_scope = (
                json.dumps(deduped[0], ensure_ascii=False)
                if len(deduped) == 1
                else json.dumps({"scopes": deduped}, ensure_ascii=False)
            )

        resumed_desc = f"{','.join(req_exchanges) or 'ALL'}/{req_env or 'ALL'}"
        db.add(RiskEvent(
            exchange=",".join(req_exchanges) or "ALL",
            environment=req_env or "ALL",
            account_id=req_acct or "ALL",
            event_type="emergency_resume",
            severity="info",
            message=f"{reason}（作用域：{resumed_desc}）",
            details_json=json.dumps({
                "resumed_exchanges": list(req_exchanges),
                "resumed_environment": req_env,
                "resumed_account_id": req_acct,
                "emergency_stop_active": bool(cfg.emergency_stop_active),
                "remaining_scopes": deduped,
            }, ensure_ascii=False),
        ))
        db.commit()
        return {
            "ok": True,
            "emergency_stop_active": bool(cfg.emergency_stop_active),
            "remaining_scopes": deduped,
            "message": (
                f"已解除 {resumed_desc} 紧急停止状态（其他作用域仍保持锁定，被暂停的策略需手动重新启用）"
                if cfg.emergency_stop_active
                else f"已解除 {resumed_desc} 紧急停止状态（被暂停的策略仍需手动重新启用）"
            ),
        }

    def _clean_orphan_protection(
        self,
        db,
        ctx,
        adapter: ExchangeAdapter,
        acct_report: dict[str, Any],
        manual_items: list[dict[str, Any]],
    ) -> None:
        """Clear TP/SL left behind by positions that were already flat before the emergency close."""
        from app.execution.order_service import order_service

        try:
            errors = order_service.cleanup_orphan_protection(
                db, scope=ctx.account_scope_key, adapter=adapter, block_on_deferred=True
            )
        except Exception as exc:
            db.rollback()
            errors = [redact_sensitive(exc)]
        for err in errors:
            reason = f"残留保护单未清理: {err}"
            acct_report["error"] = "；".join(filter(None, [acct_report["error"], reason]))
            manual_items.append({
                "exchange": ctx.exchange, "environment": ctx.environment, "reason": reason,
            })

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
                self._clean_orphan_protection(db, ctx, adapter, acct_report, manual_items)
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
            self._clean_orphan_protection(db, ctx, adapter, acct_report, manual_items)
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
                f"紧急全平完成，已确认 {len(closed_flat_items)} 个仓位归零"
                + (f"，但有 {len(manual_items)} 项需人工核对" if manual_items else "并清理保护单")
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
