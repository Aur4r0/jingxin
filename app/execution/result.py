"""Unified strategy & symbol execution result models (P0-04)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ExecutionStatus(str, Enum):
    SUCCESS = "SUCCESS"
    PENDING = "PENDING"
    HOLD = "HOLD"
    RISK_REJECTED = "RISK_REJECTED"
    DATA_ERROR = "DATA_ERROR"
    AI_ERROR = "AI_ERROR"
    ORDER_FAILED = "ORDER_FAILED"
    PROTECTION_FAILED = "PROTECTION_FAILED"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


SYSTEM_ERROR_STATUSES = frozenset({
    ExecutionStatus.DATA_ERROR,
    ExecutionStatus.AI_ERROR,
    ExecutionStatus.ORDER_FAILED,
    ExecutionStatus.PROTECTION_FAILED,
    ExecutionStatus.PARTIAL_SUCCESS,
    ExecutionStatus.UNKNOWN,
})

HIGH_PRIORITY_ALERT_STATUSES = frozenset({
    ExecutionStatus.PROTECTION_FAILED,
    ExecutionStatus.UNKNOWN,
})


@dataclass
class SymbolExecutionResult:
    symbol: str
    status: ExecutionStatus
    action: str = "hold"
    order_id: str = ""
    client_order_id: str = ""
    error_message: str = ""
    fill_sync_pending: bool = False

    @property
    def is_system_error(self) -> bool:
        return self.status in SYSTEM_ERROR_STATUSES

    @property
    def needs_manual_attention(self) -> bool:
        return self.status in HIGH_PRIORITY_ALERT_STATUSES


@dataclass
class StrategyExecutionResult:
    execution_id: str
    strategy_id: int
    exchange: str
    environment: str
    account_id: str
    status: ExecutionStatus = ExecutionStatus.HOLD
    symbol_results: list[SymbolExecutionResult] = field(default_factory=list)
    error_message: str = ""

    @property
    def is_system_error(self) -> bool:
        return self.status in SYSTEM_ERROR_STATUSES

    @property
    def needs_manual_attention(self) -> bool:
        return self.status in HIGH_PRIORITY_ALERT_STATUSES or any(
            r.needs_manual_attention for r in self.symbol_results
        )

    @classmethod
    def aggregate(
        cls,
        *,
        execution_id: str,
        strategy_id: int,
        exchange: str,
        environment: str,
        account_id: str,
        symbol_results: list[SymbolExecutionResult],
    ) -> "StrategyExecutionResult":
        if not symbol_results:
            return cls(
                execution_id=execution_id,
                strategy_id=strategy_id,
                exchange=exchange,
                environment=environment,
                account_id=account_id,
                status=ExecutionStatus.HOLD,
                symbol_results=[],
            )

        statuses = [r.status for r in symbol_results]
        err_results = [r for r in symbol_results if r.is_system_error]
        ok_results = [r for r in symbol_results if r.status == ExecutionStatus.SUCCESS]
        error_msgs = [f"{r.symbol}: {r.error_message}" for r in err_results if r.error_message]
        combined_err = "；".join(error_msgs)

        if err_results:
            if ok_results:
                final_status = ExecutionStatus.PARTIAL_SUCCESS
            elif ExecutionStatus.PROTECTION_FAILED in statuses:
                final_status = ExecutionStatus.PROTECTION_FAILED
            elif ExecutionStatus.UNKNOWN in statuses:
                final_status = ExecutionStatus.UNKNOWN
            elif ExecutionStatus.ORDER_FAILED in statuses:
                final_status = ExecutionStatus.ORDER_FAILED
            elif ExecutionStatus.AI_ERROR in statuses:
                final_status = ExecutionStatus.AI_ERROR
            else:
                final_status = ExecutionStatus.DATA_ERROR
        elif ok_results:
            final_status = ExecutionStatus.SUCCESS
        elif ExecutionStatus.PENDING in statuses:
            final_status = ExecutionStatus.PENDING
        elif ExecutionStatus.RISK_REJECTED in statuses:
            final_status = ExecutionStatus.RISK_REJECTED
        elif all(s == ExecutionStatus.CANCELLED for s in statuses):
            final_status = ExecutionStatus.CANCELLED
        else:
            final_status = ExecutionStatus.HOLD

        return cls(
            execution_id=execution_id,
            strategy_id=strategy_id,
            exchange=exchange,
            environment=environment,
            account_id=account_id,
            status=final_status,
            symbol_results=symbol_results,
            error_message=combined_err,
        )
