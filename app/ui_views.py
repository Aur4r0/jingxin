"""只读展示辅助函数；不执行交易或修改模型数据。"""
from datetime import timezone
from decimal import Decimal, InvalidOperation


def ui_number(value, digits=2, signed=False):
    if value is None:
        return '—'
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            return '—'
        text = format(result, f'+,.{digits}f' if signed else f',.{digits}f')
        return text.lstrip('+-') if Decimal(text.replace(',', '')) == 0 else text
    except (ValueError, TypeError, InvalidOperation):
        return '—'


def ui_tone(value):
    try:
        value = Decimal(str(value))
        return 'positive' if value.is_finite() and value > 0 else 'negative' if value.is_finite() and value < 0 else 'neutral'
    except (ValueError, TypeError, InvalidOperation):
        return 'neutral'


def utc_iso(value):
    if not value:
        return ''
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)).isoformat()


def position_pnl(positions):
    if not positions or any(p.unrealized_pnl is None for p in positions):
        return None
    try:
        values = [Decimal(str(p.unrealized_pnl)) for p in positions]
        return sum(values) if all(v.is_finite() for v in values) else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def execution_state(log):
    if log is None:
        return {'label': '暂无执行', 'kind': 'neutral', 'description': '尚无本地执行记录'}
    exec_status = str(getattr(log, 'execution_status', '') or '').strip().upper()
    risk_result = str(getattr(log, 'risk_result', '') or '').strip().upper()
    err_msg = getattr(log, 'error_message', '') or ''
    reasoning = getattr(log, 'parsed_reasoning', '') or ''

    if exec_status == 'PENDING' or risk_result == 'FILL_SYNC_PENDING':
        return {
            'label': '等待成交同步 · 暂缓平仓',
            'kind': 'neutral',
            'description': err_msg or '正在分页同步历史成交，本轮暂缓平仓',
        }
    if exec_status == 'PROTECTION_FAILED':
        return {
            'label': '保护单失败 · 需人工补挂',
            'kind': 'negative',
            'description': err_msg or '开仓后止盈止损保护单创建失败，请立即人工补挂',
        }
    if exec_status == 'UNKNOWN':
        return {
            'label': '状态未知 · 需人工核对',
            'kind': 'negative',
            'description': err_msg or '订单最终状态未知，请立即核对交易所实际持仓与挂单',
        }
    if exec_status == 'PARTIAL_SUCCESS':
        return {
            'label': '部分成交 · 保留保护单',
            'kind': 'warning',
            'description': err_msg or '订单部分成交，已保留保护单，请核对实际持仓',
        }
    if exec_status == 'RISK_REJECTED':
        if risk_result == 'ATTRIBUTION_UNPROVEN':
            return {
                'label': '归属未证实 · 暂缓平仓',
                'kind': 'warning',
                'description': err_msg or '策略持仓归属未证实，本轮暂缓平仓',
            }
        if risk_result == 'EMERGENCY_STOPPED':
            return {
                'label': '紧急停止拦截',
                'kind': 'warning',
                'description': err_msg or '当前作用域处于紧急停止状态，已拦截下单',
            }
        return {
            'label': '风控已拦截',
            'kind': 'warning',
            'description': err_msg or '已触发风控规则拦截',
        }
    if exec_status == 'DATA_ERROR':
        return {
            'label': '数据同步保护拦截',
            'kind': 'warning',
            'description': err_msg or '数据同步保护检查未通过，已暂停本轮操作',
        }
    if exec_status in ('AI_ERROR', 'ORDER_FAILED'):
        return {
            'label': '执行异常',
            'kind': 'negative',
            'description': err_msg or '执行过程中发生异常',
        }
    if exec_status == 'HOLD':
        if err_msg:
            skipped = '已跳过' in err_msg or ('本轮' in err_msg and '跳过' in err_msg)
            return {'label': '已跳过' if skipped else '观望', 'kind': 'neutral', 'description': err_msg}
        return {'label': '观望', 'kind': 'neutral', 'description': reasoning or '本轮观望，未下单'}
    if exec_status == 'SUCCESS':
        if log.order_placed:
            return {'label': '已执行', 'kind': 'positive', 'description': err_msg or reasoning or '订单已执行'}
        return {'label': '已完成', 'kind': 'neutral', 'description': reasoning or '已完成本轮执行'}
    if exec_status == 'CANCELLED':
        return {'label': '已取消', 'kind': 'neutral', 'description': err_msg or '订单或任务已取消'}

    # 兼容历史记录（execution_status 为空）
    if log.order_placed:
        return {'label': '已提交 · 待核对' if err_msg else '已提交 · 成交未确认',
                'kind': 'warning' if err_msg else 'neutral',
                'description': err_msg or '本记录只证明订单请求已提交，成交请查看历史交易'}
    if err_msg:
        skipped = '已跳过' in err_msg or '本轮' in err_msg and '跳过' in err_msg
        return {'label': '本轮跳过' if skipped else '执行异常', 'kind': 'warning' if skipped else 'negative', 'description': err_msg}
    return {'label': '持有 · 未下单' if log.parsed_action == 'hold' else '未记录下单', 'kind': 'neutral',
            'description': reasoning or '无补充说明，不代表执行失败'}
