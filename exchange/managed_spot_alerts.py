"""Detailed, deduplicated Discord alerts for Managed Spot (Dual Long V1.1.5).

Reuses discord_embed.py visual formatting and strict verified-vs-unverified separation.
Delivery failures or malformed hooks never mutate order or position ledger state.
"""
from __future__ import annotations

from decimal import Decimal
import json
import logging
import time

from .managed_spot import ENTRY, FINAL, PARTIAL, parse_strategy_metadata, quantity
from .utility.discord_embed import (
    COLOR_BUY_COMPLETED,
    COLOR_ORDER_AMBIGUOUS,
    COLOR_ORDER_FAILED,
    COLOR_SELL_COMPLETED,
    Embed,
    enforce_embed_bounds,
    format_kst_full,
    format_price_display,
    format_quantity_display,
    format_roi_display,
    normalize_display_symbol,
    sanitize_discord_text,
)

COLOR_RECOVERY_INFO = 0x2563EB  # #2563EB (Blue)


def _fmt_num_trim(val: Decimal) -> str:
    s = format(val, 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s or '0'


def compute_position_realized_pnl(
    store,
    position: str,
    *,
    quote: str,
    base: str,
    sell_filled: Decimal,
    sell_base_fee: Decimal,
    sell_quote_total: Decimal | None,
    sell_fees: dict[str, str] | None,
) -> tuple[Decimal | None, Decimal | None, bool]:
    """Compute exact pro-rata realized quote PnL & ROI% ONLY when full entry+exit evidence exists."""
    if sell_quote_total is None or sell_quote_total <= 0 or sell_filled <= 0 or sell_fees is None:
        return None, None, False
    allowed_ccy = {base.upper(), quote.upper()}
    if any(k.upper() not in allowed_ccy for k in sell_fees):
        return None, None, False

    with store.connect() as c:
        row = c.execute(
            "SELECT e.evidence, m.quote_cost, m.fees_json "
            "FROM managed_spot_events e LEFT JOIN managed_spot_event_meta m ON m.event=e.id "
            "WHERE e.position=? AND e.reason IN ('HL_ENTRY','LL_ENTRY') AND e.evidence IS NOT NULL "
            "ORDER BY e.rowid LIMIT 1",
            (position,),
        ).fetchone()
    if not row or not row[0] or not row[1]:
        return None, None, False
    try:
        _, entry_filled_raw, entry_base_fee_raw = json.loads(row[0])
        entry_filled = quantity(entry_filled_raw)
        entry_base_fee = quantity(entry_base_fee_raw)
        entry_net = entry_filled - entry_base_fee
        entry_quote_cost = quantity(row[1])
        entry_fees = json.loads(row[2]) if row[2] else None
    except Exception:
        return None, None, False
    if entry_net <= 0 or entry_quote_cost <= 0 or not isinstance(entry_fees, dict):
        return None, None, False
    if any(k.upper() not in allowed_ccy for k in entry_fees):
        return None, None, False

    try:
        entry_quote_fee = quantity(entry_fees.get(quote.upper(), '0'))
        exit_quote_fee = quantity(sell_fees.get(quote.upper(), '0'))
        total_entry_cost = entry_quote_cost + entry_quote_fee
        consumed_ratio = (sell_filled + sell_base_fee) / entry_net
        allocated_cost = total_entry_cost * consumed_ratio
        if allocated_cost <= 0:
            return None, None, False
        realized = sell_quote_total - exit_quote_fee - allocated_cost
        roi_pct = (realized / allocated_cost) * Decimal(100)
        return realized, roi_pct, True
    except Exception:
        return None, None, False


def _color_and_title(
    code: str,
    *,
    exchange: str,
    symbol: str,
    side: str | None,
    reason: str | None,
    pos_state: str | None,
) -> tuple[int, str]:
    ex = sanitize_discord_text(exchange, max_len=24).upper()
    sym = sanitize_discord_text(normalize_display_symbol(symbol), max_len=32)
    if code == 'FILL_SETTLED':
        if side == 'buy':
            return COLOR_BUY_COMPLETED, f'🟢 {ex} · {sym} · 현물 매수 체결'
        if reason in PARTIAL:
            return COLOR_SELL_COMPLETED, f'🔴 {ex} · {sym} · 부분 익절 체결'
        if pos_state == 'CLOSED' or reason in FINAL:
            return COLOR_SELL_COMPLETED, f'🔴 {ex} · {sym} · 전량 청산 체결'
        return COLOR_SELL_COMPLETED, f'🔴 {ex} · {sym} · 현물 매도 체결'
    if code == 'FILL_REVIEW':
        return COLOR_ORDER_AMBIGUOUS, f'⚪ {ex} · {sym} · 부분 체결 / 수동 검토 (REVIEW)'
    if code in ('ORDER_REJECTED', 'SIGNAL_EXPIRED', 'INSUFFICIENT_QUOTE_BALANCE'):
        label = '신호 만료 차단' if code == 'SIGNAL_EXPIRED' else '주문 거절'
        return COLOR_ORDER_FAILED, f'⚠️ {ex} · {sym} · 현물 {label}'
    if code.startswith('RECOVERY_'):
        return COLOR_RECOVERY_INFO, f'🔵 {ex} · {sym} · 관리자 복구 ({sanitize_discord_text(code, max_len=32)})'
    if code in ('SUBMISSION_REVIEW', 'REVIEW_NO_SAFE_ROW', 'REVIEW_NO_SAFE_ROW_UNPROVEN', 'RECONCILIATION_REVIEW', 'UNKNOWN'):
        return COLOR_ORDER_AMBIGUOUS, f'⚪ {ex} · {sym} · 주문 결과 미확정 (UNKNOWN/REVIEW)'
    return COLOR_ORDER_AMBIGUOUS, f'⚪ {ex} · {sym} · 관리형 현물 상태 알림 ({sanitize_discord_text(code, max_len=32)})'


def build_managed_spot_embed(
    *,
    code: str,
    event: str,
    exchange: str,
    base: str,
    quote: str,
    strategy_id: str,
    reason: str | None = None,
    side: str | None = None,
    exit_type: str | None = None,
    lifecycle: str | None = None,
    avg_price: Decimal | None = None,
    filled_qty: Decimal | None = None,
    quote_total: Decimal | None = None,
    fees: dict[str, str] | None = None,
    remaining_qty: Decimal | None = None,
    dust_qty: Decimal | None = None,
    realized_pnl: Decimal | None = None,
    roi_pct: Decimal | None = None,
    cost_basis_complete: bool | None = None,
    pos_state: str | None = None,
    detail: str = '',
    timestamp: float | None = None,
) -> tuple[str, Embed]:
    symbol = f'{base.upper()}/{quote.upper()}'
    meta = parse_strategy_metadata(strategy_id, lifecycle)
    leg = meta.get('leg') or ('HL' if (reason or '').startswith('HL_') or reason == 'TR HL' else 'LL' if (reason or '').startswith('LL_') else None)
    color, title = _color_and_title(
        code, exchange=exchange, symbol=symbol, side=side, reason=reason, pos_state=pos_state,
    )

    lines: list[str] = []
    lines.append(f'거래소: {sanitize_discord_text(exchange.upper(), max_len=24)}')
    lines.append(f'종목: {sanitize_discord_text(symbol, max_len=32)}')
    lines.append(f'전략: {sanitize_discord_text(strategy_id, max_len=128)}')
    if meta.get('instance_id'):
        lines.append(f'인스턴스: {sanitize_discord_text(meta["instance_id"], max_len=48)}')
    if leg:
        lines.append(f'레그: {leg}')
    if side:
        lines.append('방향: ' + ('매수 (BUY)' if side == 'buy' else '매도 (SELL)'))
    if reason:
        reason_disp = sanitize_discord_text(reason, max_len=48)
        if exit_type and exit_type != reason:
            reason_disp += f' ({sanitize_discord_text(exit_type, max_len=48)})'
        lines.append(f'주문 사유: {reason_disp}')

    if side == 'sell' and cost_basis_complete and realized_pnl is not None:
        pnl_str = format_price_display(realized_pnl, currency=quote.upper(), signed=True)
        roi_str = format_roi_display(roi_pct) if roi_pct is not None else None
        lines.append(f'실현손익 (실체결): {pnl_str}' + (f' ({roi_str})' if roi_str else ''))
    elif side == 'sell' and code in ('FILL_SETTLED', 'FILL_REVIEW', 'RECOVERY_CLEANUP_SELL', 'RECOVERY_RECONCILED'):
        lines.append('실현손익: 미확정 (실체결 원가/수수료 근거 확인 필요)')

    if filled_qty is not None:
        lines.append(f'실제 체결수량: {format_quantity_display(filled_qty, base_asset=base.upper())}')
    elif code in ('SUBMISSION_REVIEW', 'RECONCILIATION_REVIEW', 'UNKNOWN'):
        lines.append('실제 체결수량: 미확인 (거래소 조회 필요)')

    if avg_price is not None and avg_price > 0:
        lines.append(f'실제 평균 체결가: {format_price_display(avg_price, currency=quote.upper())}')
    elif filled_qty is not None and filled_qty > 0:
        lines.append('실제 평균 체결가: 미확인 (거래소 체결 가격 미제공)')

    if quote_total is not None and quote_total > 0:
        lines.append(f'실제 체결총액: {format_price_display(quote_total, currency=quote.upper())}')
    elif filled_qty is not None and filled_qty > 0:
        lines.append('실제 체결총액: 미확인')

    if fees is not None:
        if fees:
            fee_str = ', '.join(f'{sanitize_discord_text(str(v), max_len=32)} {sanitize_discord_text(str(k), max_len=16)}' for k, v in sorted(fees.items()))
            lines.append(f'수수료: {fee_str}')
        else:
            lines.append('수수료: 0')
    elif filled_qty is not None and filled_qty > 0:
        lines.append('수수료: 미확인')

    if remaining_qty is not None:
        lines.append(f'순보유량: {format_quantity_display(remaining_qty, base_asset=base.upper())}')
    if dust_qty is not None and dust_qty > 0:
        lines.append(f'격리 Dust 잔량: {format_quantity_display(dust_qty, base_asset=base.upper())}')

    if pos_state:
        lines.append(f'포지션 상태: {sanitize_discord_text(pos_state, max_len=32)}')
    if detail:
        lines.append(f'상세: {sanitize_discord_text(detail, max_len=160)}')

    evidence_note = (
        '체결 근거: 거래소 실체결·수수료 검증 완료'
        if code in ('FILL_SETTLED', 'FILL_REVIEW', 'RECOVERY_RECONCILED', 'RECOVERY_CLEANUP_SELL')
        else '근거: 로컬 원장 상태 기록 (추정치 미사용)'
    )
    lines.append(evidence_note)
    lines.append(f'🕒 {format_kst_full(timestamp if timestamp is not None else time.time())}')

    embed = enforce_embed_bounds(Embed(title=title[:256], description='\n'.join(lines)[:4096], color=color))
    content = f'[MANAGED SPOT] {code} | {event[:12]}' + (f' | {detail}' if detail else '')
    return content, embed


def queue_managed_alert(
    c,
    *,
    dedup_key: str,
    code: str,
    event: str,
    exchange: str,
    base: str,
    quote: str,
    strategy_id: str,
    reason: str | None = None,
    side: str | None = None,
    exit_type: str | None = None,
    lifecycle: str | None = None,
    avg_price: Decimal | None = None,
    filled_qty: Decimal | None = None,
    quote_total: Decimal | None = None,
    fees: dict[str, str] | None = None,
    remaining_qty: Decimal | None = None,
    dust_qty: Decimal | None = None,
    realized_pnl: Decimal | None = None,
    roi_pct: Decimal | None = None,
    cost_basis_complete: bool | None = None,
    pos_state: str | None = None,
    detail: str = '',
    timestamp: float | None = None,
) -> None:
    """Record the rendered payload in the caller’s transaction."""
    now_ts = time.time() if timestamp is None else float(timestamp)
    content, embed = build_managed_spot_embed(
        code=code, event=event, exchange=exchange, base=base, quote=quote,
        strategy_id=strategy_id, reason=reason, side=side, exit_type=exit_type,
        lifecycle=lifecycle, avg_price=avg_price, filled_qty=filled_qty,
        quote_total=quote_total, fees=fees, remaining_qty=remaining_qty,
        dust_qty=dust_qty, realized_pnl=realized_pnl, roi_pct=roi_pct,
        cost_basis_complete=cost_basis_complete, pos_state=pos_state,
        detail=detail, timestamp=now_ts,
    )
    payload_json = json.dumps({'content': content, 'embed': getattr(embed, 'data', None)}, ensure_ascii=True, sort_keys=True)
    c.execute(
        'INSERT OR IGNORE INTO managed_spot_notifications '
        '(dedup_key, event, kind, state, payload_json, created_at, sent_at) VALUES (?,?,?,?,?,?,NULL)',
        (dedup_key, event, code, pos_state or code, payload_json, now_ts),
    )


def send_managed_alert(store, notify, **alert):
    with store.connect() as c:
        queue_managed_alert(c, **alert)
    return deliver_managed_alerts(store, notify, dedup_key=alert['dedup_key'])


def deliver_managed_alerts(store, notify, *, dedup_key=None):
    """Retry persisted alerts. A crash after Discord accepts can duplicate delivery."""
    if notify is None:
        return False
    lm_globals = getattr(notify, '__globals__', None)
    hook = lm_globals.get('hook') if getattr(notify, '__name__', '') == 'log_message' and lm_globals else None
    if getattr(notify, '__name__', '') == 'log_message' and hook is None:
        return False
    now = time.time()
    with store.connect() as c:
        rows = c.execute(
            'SELECT dedup_key, kind, payload_json, attempts FROM managed_spot_notifications '
            'WHERE sent_at IS NULL AND attempts < 5 AND next_attempt_at <= ? '
            'AND (? IS NULL OR dedup_key=?) ORDER BY created_at LIMIT 20',
            (now, dedup_key, dedup_key),
        ).fetchall()
    sent = False
    for key, code, raw, attempts in rows:
        with store.connect() as c:
            claimed = c.execute(
                'UPDATE managed_spot_notifications SET attempts=attempts+1,next_attempt_at=? '
                'WHERE dedup_key=? AND attempts=? AND sent_at IS NULL',
                (now + 2 ** attempts, key, attempts),
            ).rowcount
        if not claimed:
            continue
        try:
            payload = json.loads(raw)
            embed = None
            if payload['embed'] is not None:
                embed = Embed(**payload['embed'])
            if hook is not None:
                hook.send(payload['content'], embed=embed)
            else:
                try:
                    notify(payload['content'], embed=embed)
                except TypeError:
                    notify(payload['content'])
        except Exception:
            logging.getLogger(__name__).warning('MANAGED_SPOT_DISCORD_FAILED %s', code)
            continue
        with store.connect() as c:
            c.execute('UPDATE managed_spot_notifications SET sent_at=? WHERE dedup_key=?', (time.time(), key))
        sent = True
    return sent
