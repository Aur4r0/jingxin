"""Explicit OrderState and ProtectionState state machines (P1-03)."""

from __future__ import annotations

from enum import Enum


class OrderState(str, Enum):
    CREATED = "CREATED"
    RISK_APPROVED = "RISK_APPROVED"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    CLOSED = "CLOSED"


class ProtectionState(str, Enum):
    NONE = "NONE"
    PENDING = "PENDING"
    PROTECTING = "PROTECTING"
    PROTECTED = "PROTECTED"
    PARTIAL = "PARTIAL"
    UNPROTECTED = "UNPROTECTED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


TERMINAL_ORDER_STATES = frozenset({
    OrderState.CANCELLED,
    OrderState.REJECTED,
    OrderState.CLOSED,
})

ACTIVE_RISK_ORDER_STATES = frozenset({
    OrderState.RISK_APPROVED,
    OrderState.SUBMITTING,
    OrderState.SUBMITTED,
    OrderState.PARTIALLY_FILLED,
    OrderState.UNKNOWN,
})

VALID_ORDER_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.CREATED: frozenset({OrderState.RISK_APPROVED, OrderState.REJECTED, OrderState.CANCELLED}),
    OrderState.RISK_APPROVED: frozenset({OrderState.SUBMITTING, OrderState.CANCELLED, OrderState.REJECTED}),
    OrderState.SUBMITTING: frozenset({
        OrderState.SUBMITTED,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
        OrderState.REJECTED,
        OrderState.UNKNOWN,
        OrderState.CANCELLED,
    }),
    OrderState.SUBMITTED: frozenset({
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.REJECTED,
        OrderState.UNKNOWN,
    }),
    OrderState.PARTIALLY_FILLED: frozenset({
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.UNKNOWN,
        OrderState.CLOSED,
    }),
    OrderState.FILLED: frozenset({OrderState.CLOSED}),
    OrderState.UNKNOWN: frozenset({
        OrderState.SUBMITTED,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
        OrderState.CANCELLED,
        OrderState.REJECTED,
        OrderState.CLOSED,
    }),
    OrderState.CANCELLED: frozenset(),
    OrderState.REJECTED: frozenset(),
    OrderState.CLOSED: frozenset(),
}


def can_transition_order(current: OrderState, target: OrderState) -> bool:
    if current == target:
        return True
    return target in VALID_ORDER_TRANSITIONS.get(current, frozenset())


def assert_order_transition(current: OrderState, target: OrderState) -> None:
    if not can_transition_order(current, target):
        raise ValueError(f"非法订单状态迁移: {current.value} -> {target.value}")
