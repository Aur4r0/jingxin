"""进程级运行状态与展示用只读来源标记；重启后为未知，不伪造历史成功。"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock

_lock = Lock()
_status = {}
_position_provenance = {}
POSITION_PROVENANCE_TTL_SECONDS = 600


def record(name, ok, message=''):
    with _lock:
        previous = _status.get(name, {})
        now_iso = datetime.now(timezone.utc).isoformat()
        _status[name] = {
            'ok': ok,
            'checked_at': now_iso,
            'last_success': now_iso if ok else previous.get('last_success'),
            'message': message,
        }


def snapshot():
    with _lock:
        return {k: dict(v) for k, v in _status.items()}


def has_explicit_finite_number(value) -> bool:
    """Return True only when raw exchange payload explicitly provides a finite numeric value."""
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str) and not value.strip():
        return False
    try:
        return Decimal(str(value)).is_finite()
    except (InvalidOperation, TypeError, ValueError):
        return False


def _norm_scope(scope) -> tuple[str, str, str] | None:
    if not scope or len(scope) != 3:
        return None
    ex = (scope[0] or '').strip().lower()
    env = (scope[1] or '').strip().lower()
    acct = (scope[2] or '').strip()
    if not ex or not env or not acct:
        return None
    return (ex, env, acct)


def _is_unconfirmed_account(account_id: str) -> bool:
    acct = (account_id or '').strip()
    return not acct or acct in ('LEGACY', 'UNKNOWN') or acct.startswith('UNCONFIGURED:')


def record_position_sync_provenance(
    scope,
    *,
    ok: bool,
    batch_id: str = '',
    positions_meta: dict | None = None,
    message: str = '',
    exchange_fallback: str = 'okx',
    source_scope=None,
):
    """Record process-local display provenance per (exchange, environment, account_id) sync batch."""
    norm = _norm_scope(scope)
    norm_source = _norm_scope(source_scope) if source_scope is not None else None
    now_iso = datetime.now(timezone.utc).isoformat()
    with _lock:
        if norm is None:
            if not ok:
                ex_key = (exchange_fallback or 'okx').strip().lower()
                for sc, prev in list(_position_provenance.items()):
                    if sc[0] == ex_key:
                        _position_provenance[sc] = {
                            'ok': False,
                            'batch_id': prev.get('batch_id', ''),
                            'checked_at': now_iso,
                            'last_success': prev.get('last_success'),
                            'message': message,
                            'positions': {},
                            'expected_keys': frozenset(),
                            'expected_count': None,
                            'source_scope': prev.get('source_scope'),
                            'has_verified_source': False,
                            'scope_mismatch': False,
                        }
            return
        prev = _position_provenance.get(norm, {})
        scope_mismatch = bool(ok and norm_source is not None and norm_source != norm)
        has_verified_source = bool(
            ok
            and norm_source is not None
            and norm_source == norm
            and not _is_unconfirmed_account(norm[2])
        )
        pos_dict = dict(positions_meta or {}) if (ok and has_verified_source) else {}
        _position_provenance[norm] = {
            'ok': bool(ok) and not scope_mismatch,
            'batch_id': batch_id if ok else prev.get('batch_id', ''),
            'checked_at': now_iso,
            'last_success': now_iso if (ok and has_verified_source) else prev.get('last_success'),
            'message': message,
            'positions': pos_dict,
            'expected_keys': frozenset(pos_dict.keys()) if has_verified_source else frozenset(),
            'expected_count': len(pos_dict) if has_verified_source else None,
            'source_scope': norm_source,
            'has_verified_source': has_verified_source,
            'scope_mismatch': scope_mismatch,
        }


def invalidate_position_sync_provenance(scope) -> None:
    """Best-effort invalidate cached provenance for a scope (e.g., if post-commit recording fails)."""
    norm = _norm_scope(scope)
    if norm is None:
        return
    with _lock:
        _position_provenance.pop(norm, None)


def _is_provenance_fresh(prov: dict, ttl_seconds: int = POSITION_PROVENANCE_TTL_SECONDS) -> bool:
    checked = prov.get('checked_at')
    if not checked:
        return False
    try:
        dt = datetime.fromisoformat(checked)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        return age <= ttl_seconds
    except (ValueError, TypeError):
        return False


def get_position_sync_provenance(scope) -> dict | None:
    norm = _norm_scope(scope)
    if norm is None:
        return None
    with _lock:
        entry = _position_provenance.get(norm)
        if entry is None:
            return None
        out = dict(entry)
        out['positions'] = dict(entry.get('positions') or {})
        return out


def clear_position_sync_provenance():
    with _lock:
        _position_provenance.clear()


def snapshot_position_sync_provenance() -> dict[tuple[str, str, str], dict]:
    with _lock:
        out = {}
        for sc, entry in _position_provenance.items():
            copied = dict(entry)
            copied['positions'] = dict(entry.get('positions') or {})
            out[sc] = copied
        return out


def evaluate_positions_pnl_trust(positions, *, scope=None) -> dict:
    """Unified read-only position source trust and unrealized PnL trust evaluator.

    Separates position source trustworthiness (source_trusted / source_status) from whether
    the exchange explicitly returned unrealizedPnl (known / status). Verifies complete batch
    key-set integrity across every scope (including expected non-empty scopes in aggregate/overview
    even when an entire scope's rows disappear without a confirmed empty batch).
    """
    req_scope = _norm_scope(scope) if scope is not None else None
    all_prov = snapshot_position_sync_provenance()
    per_position = {}
    if not positions:
        if req_scope is not None:
            prov = all_prov.get(req_scope)
            if _is_unconfirmed_account(req_scope[2]):
                status = 'UNSYNCED' if prov is None else 'UNKNOWN'
                source_confirmed = False
            elif prov is None:
                status = 'UNSYNCED'
                source_confirmed = False
            elif prov.get('scope_mismatch'):
                status = 'SCOPE_MISMATCH'
                source_confirmed = False
            elif not prov.get('ok'):
                status = 'SYNC_FAILED'
                source_confirmed = False
            elif not prov.get('has_verified_source'):
                status = 'UNKNOWN'
                source_confirmed = False
            elif not _is_provenance_fresh(prov):
                status = 'STALE'
                source_confirmed = False
            elif prov.get('expected_count') != 0:
                status = 'UNKNOWN'
                source_confirmed = False
            else:
                status = 'NO_POSITIONS'
                source_confirmed = True
        else:
            # Aggregate / overview empty check: if any verified non-empty batch disappeared without confirmed empty sync -> UNKNOWN
            missing_expected = [
                sc for sc, p in all_prov.items()
                if p.get('ok') and p.get('has_verified_source') and not p.get('scope_mismatch')
                and (p.get('expected_count') or 0) > 0
            ]
            if missing_expected:
                status = 'UNKNOWN'
                source_confirmed = False
            else:
                status = 'NO_POSITIONS'
                source_confirmed = False
        return {
            'source_confirmed': source_confirmed,
            'source_status': status,
            'known': False,
            'status': status,
            'total_pnl': None,
            'per_position': per_position,
        }

    # Collect observed keys per scope
    observed_keys_by_scope: dict[tuple[str, str, str], set] = {}
    pos_scopes: dict[int, tuple[str, str, str]] = {}
    pos_keys: dict[int, tuple] = {}
    for p in positions:
        p_scope = (
            (getattr(p, 'exchange', '') or '').strip().lower(),
            (getattr(p, 'environment', '') or '').strip().lower(),
            (getattr(p, 'account_id', '') or '').strip(),
        )
        key = (getattr(p, 'id', None), getattr(p, 'symbol', ''), getattr(p, 'side', ''))
        pos_scopes[id(p)] = p_scope
        pos_keys[id(p)] = key
        observed_keys_by_scope.setdefault(p_scope, set()).add(key)

    incomplete_scopes: set[tuple[str, str, str]] = set()
    missing_whole_scopes: set[tuple[str, str, str]] = set()
    scopes_to_check = set(observed_keys_by_scope.keys())
    if req_scope is not None:
        scopes_to_check.add(req_scope)
    else:
        # In aggregate / overview mode, union with ALL expected non-empty provenanced scopes
        for sc, prov in all_prov.items():
            if prov.get('ok') and prov.get('has_verified_source') and not prov.get('scope_mismatch') and (prov.get('expected_count') or 0) > 0:
                scopes_to_check.add(sc)

    for sc in scopes_to_check:
        prov = all_prov.get(sc)
        if prov is not None and prov.get('ok') and prov.get('has_verified_source') and not prov.get('scope_mismatch'):
            expected_keys = prov.get('expected_keys') or frozenset()
            observed_keys = observed_keys_by_scope.get(sc, set())
            if expected_keys != observed_keys:
                incomplete_scopes.add(sc)
                if req_scope is None and expected_keys and not observed_keys:
                    missing_whole_scopes.add(sc)

    confirmed_values = []
    source_statuses = []
    pnl_statuses = []
    for p in positions:
        raw_pnl = getattr(p, 'unrealized_pnl', None)
        p_scope = pos_scopes[id(p)]
        key = pos_keys[id(p)]
        if req_scope is not None and p_scope != req_scope:
            item = {
                'source_trusted': False,
                'source_status': 'SCOPE_MISMATCH',
                'known': False,
                'status': 'SCOPE_MISMATCH',
            }
        elif _is_unconfirmed_account(p_scope[2]):
            item = {
                'source_trusted': False,
                'source_status': 'UNKNOWN',
                'known': False,
                'status': 'UNKNOWN',
            }
        else:
            prov = all_prov.get(p_scope)
            if prov is None:
                item = {
                    'source_trusted': False,
                    'source_status': 'UNKNOWN',
                    'known': False,
                    'status': 'UNKNOWN',
                }
            elif prov.get('scope_mismatch') or (prov.get('source_scope') is not None and prov.get('source_scope') != p_scope):
                item = {
                    'source_trusted': False,
                    'source_status': 'SCOPE_MISMATCH',
                    'known': False,
                    'status': 'SCOPE_MISMATCH',
                }
            elif not prov.get('ok'):
                item = {
                    'source_trusted': False,
                    'source_status': 'SYNC_FAILED',
                    'known': False,
                    'status': 'SYNC_FAILED',
                }
            elif not prov.get('has_verified_source') or p_scope in incomplete_scopes:
                item = {
                    'source_trusted': False,
                    'source_status': 'UNKNOWN',
                    'known': False,
                    'status': 'UNKNOWN',
                }
            elif not _is_provenance_fresh(prov):
                item = {
                    'source_trusted': False,
                    'source_status': 'STALE',
                    'known': False,
                    'status': 'STALE',
                }
            else:
                meta = (prov.get('positions') or {}).get(key)
                if meta is None:
                    item = {
                        'source_trusted': False,
                        'source_status': 'UNKNOWN',
                        'known': False,
                        'status': 'UNKNOWN',
                    }
                elif meta.get('updated_at') is not None and getattr(p, 'updated_at', None) != meta.get('updated_at'):
                    item = {
                        'source_trusted': False,
                        'source_status': 'UNKNOWN',
                        'known': False,
                        'status': 'UNKNOWN',
                    }
                elif not has_explicit_finite_number(raw_pnl) or not meta.get('unrealized_pnl_explicit'):
                    item = {
                        'source_trusted': True,
                        'source_status': 'CONFIRMED',
                        'known': False,
                        'status': 'MISSING_VALUE',
                    }
                else:
                    item = {
                        'source_trusted': True,
                        'source_status': 'CONFIRMED',
                        'known': True,
                        'status': 'CONFIRMED',
                    }
                    confirmed_values.append(Decimal(str(raw_pnl)))
        per_position[id(p)] = item
        source_statuses.append(item['source_status'])
        pnl_statuses.append(item['status'])

    if missing_whole_scopes:
        # Another expected non-empty scope vanished without a confirmed empty batch:
        # preserve remaining valid rows individually, but propagate PARTIAL failure to top-level totals!
        return {
            'source_confirmed': False,
            'source_status': 'PARTIAL',
            'known': False,
            'status': 'PARTIAL',
            'total_pnl': None,
            'per_position': per_position,
        }

    if all(s == 'CONFIRMED' for s in source_statuses):
        source_confirmed = True
        agg_source_status = 'CONFIRMED'
    elif 'SCOPE_MISMATCH' in source_statuses:
        source_confirmed = False
        agg_source_status = 'SCOPE_MISMATCH'
    elif 'SYNC_FAILED' in source_statuses:
        source_confirmed = False
        agg_source_status = 'SYNC_FAILED'
    elif 'STALE' in source_statuses:
        source_confirmed = False
        agg_source_status = 'STALE'
    else:
        source_confirmed = False
        agg_source_status = 'UNKNOWN'

    if all(s == 'CONFIRMED' for s in pnl_statuses):
        return {
            'source_confirmed': source_confirmed,
            'source_status': agg_source_status,
            'known': True,
            'status': 'CONFIRMED',
            'total_pnl': sum(confirmed_values, Decimal('0')),
            'per_position': per_position,
        }
    if 'SCOPE_MISMATCH' in pnl_statuses:
        agg_status = 'SCOPE_MISMATCH'
    elif 'SYNC_FAILED' in pnl_statuses:
        agg_status = 'SYNC_FAILED'
    elif 'STALE' in pnl_statuses:
        agg_status = 'STALE'
    elif 'MISSING_VALUE' in pnl_statuses:
        agg_status = 'MISSING_VALUE'
    else:
        agg_status = 'UNKNOWN'
    return {
        'source_confirmed': source_confirmed,
        'source_status': agg_source_status,
        'known': False,
        'status': agg_status,
        'total_pnl': None,
        'per_position': per_position,
    }
