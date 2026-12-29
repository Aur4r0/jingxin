"""OKX TP/SL algo order primitives shared by the adapter and the legacy exchange module."""

from __future__ import annotations

from typing import Any

from app.exceptions import OrderSubmissionError, OrderUnknownError, ProtectionError, redact_sensitive

PROTECTION_ORDER_TYPES = ("conditional", "oco")
_CANCEL_BATCH_LIMIT = 10


def is_pos_side_error(error: Exception) -> bool:
    # 51000 is OKX's generic "Parameter {x} error", so the parameter name must match too.
    message = str(error).lower()
    return "parameter posside error" in message or ("posside" in message and "51000" in message)


def normalize_side(side: Any) -> str:
    """Return 'long' or 'short'; anything else would silently flip the order direction."""
    norm = str(side or "").strip().lower()
    if norm not in ("long", "short"):
        raise ValueError(f"无效持仓方向: {side!r}")
    return norm


def protected_sides(order: dict[str, Any]) -> tuple[str, ...]:
    """Position side(s) an algo order closes.

    Net-mode orders all carry posSide=net, so only the order side tells long from short.
    """
    pos_side = str(order.get("posSide") or "").strip().lower()
    if pos_side in ("long", "short"):
        return (pos_side,)
    by_order_side = {"sell": ("long",), "buy": ("short",)}
    return by_order_side.get(str(order.get("side") or "").strip().lower(), ("long", "short"))


def _build_payload(
    client: Any,
    inst_id: str,
    side: str,
    size: Any,
    *,
    tp_price: str,
    sl_price: str,
    client_order_id: str,
) -> dict[str, Any]:
    if not tp_price and not sl_price:
        raise ValueError("保护单至少需要止盈或止损触发价")
    side = normalize_side(side)
    payload: dict[str, Any] = {
        "instId": inst_id,
        "tdMode": "isolated",
        "side": "sell" if side == "long" else "buy",
        "posSide": side,
        "ordType": "oco" if tp_price and sl_price else "conditional",
        "sz": str(client.amount_to_precision(inst_id, float(size))),
    }
    if tp_price:
        payload.update({"tpTriggerPx": tp_price, "tpOrdPx": "-1", "tpTriggerPxType": "last"})
    if sl_price:
        payload.update({"slTriggerPx": sl_price, "slOrdPx": "-1", "slTriggerPxType": "last"})
    if client_order_id:
        payload["algoClOrdId"] = client_order_id[:32]
    return payload


def _submit(client: Any, payload: dict[str, Any]) -> str:
    resp = client.privatePostTradeOrderAlgo(payload)
    data = resp.get("data") if isinstance(resp, dict) else None
    first = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
    s_code = str(first.get("sCode") or "0")
    if s_code != "0":
        raise OrderSubmissionError(f"OKX 拒绝保护单: {redact_sensitive(resp)}")
    algo_id = str(first.get("algoId") or "")
    if not algo_id:
        # Accepted without an ID: the order may be live, so resubmitting could duplicate it.
        raise OrderUnknownError(f"OKX 未返回保护单 ID，订单状态未知: {redact_sensitive(resp)}")
    return algo_id


def submit_protection(
    client: Any,
    inst_id: str,
    side: str,
    size: Any,
    *,
    tp_price: str = "",
    sl_price: str = "",
    client_order_id: str = "",
) -> str:
    """Place one closing algo order and return its algoId.

    With both prices this is a single OCO, so OKX itself cancels the other leg on a fill.
    Net mode has no posSide to mark the order as closing, so it must carry reduceOnly;
    otherwise a leftover order could open a position in the opposite direction.
    """
    payload = _build_payload(
        client, inst_id, side, size,
        tp_price=tp_price, sl_price=sl_price, client_order_id=client_order_id,
    )
    try:
        return _submit(client, payload)
    except OrderUnknownError:
        raise
    except Exception as exc:
        if not is_pos_side_error(exc):
            raise
    net_payload = {k: v for k, v in payload.items() if k != "posSide"}
    net_payload["reduceOnly"] = True
    return _submit(client, net_payload)


def cancel_algo_orders(client: Any, inst_id: str, algo_ids: list[str]) -> set[str]:
    """Cancel exactly `algo_ids` and return those OKX confirmed; the rest may still be live."""
    confirmed: set[str] = set()
    first_error: Exception | None = None
    for start in range(0, len(algo_ids), _CANCEL_BATCH_LIMIT):
        batch = algo_ids[start:start + _CANCEL_BATCH_LIMIT]
        try:
            resp = client.privatePostTradeCancelAlgos([{"algoId": i, "instId": inst_id} for i in batch])
        except Exception as exc:
            # Keep going: one failed batch must not leave the remaining orders live.
            first_error = first_error or exc
            continue
        # ccxt does not raise on code "2" (partial success), so each item must be checked.
        for item in (resp.get("data") or []) if isinstance(resp, dict) else []:
            if str(item.get("sCode") or "") == "0" and str(item.get("algoId") or "") in batch:
                confirmed.add(str(item["algoId"]))
    if first_error is not None and not confirmed:
        raise first_error
    return confirmed


def cancel_all_or_raise(client: Any, inst_id: str, algo_ids: list[str]) -> int:
    """Cancel every given order, raising ProtectionError if OKX leaves any unconfirmed."""
    unique_ids = list(dict.fromkeys(algo_ids))
    try:
        confirmed = cancel_algo_orders(client, inst_id, unique_ids)
    except Exception as exc:
        raise ProtectionError(f"OKX 取消保护单失败 ({inst_id}): {redact_sensitive(exc)}") from None
    if len(confirmed) < len(unique_ids):
        missing = len(unique_ids) - len(confirmed)
        raise ProtectionError(f"OKX 有 {missing}/{len(unique_ids)} 张保护单未确认撤销 ({inst_id})")
    return len(confirmed)
