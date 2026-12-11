import argparse, csv, json, os, re, statistics, sys
import pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from final_common import COST
from whale_adapter import load_whale_adapter

REFERENCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'final_reference_values.csv')
VENUES = ('binance_spot', 'binance_perp')
ENTRY_WINDOW_MS = 90_000
EXIT_WINDOW_MS = 5 * 60_000
EXCHANGES = {
    'upbit': dict(log='upbit_poll_log.csv', id='notice_id', notice='notice_first_listed_ms',
                  reference='Upbit KRW tick 1 s 5 min: median', venues=VENUES),
    'bithumb': dict(log='bithumb_poll_log.csv', id='pc_url', notice='published_ms',
                    reference='Bithumb official tick 1 s 5 min: median', venues=VENUES),
    'binance': dict(log='binance_poll_log.csv', id='code', notice='release_date_ms',
                    reference='Binance spot prior perp tick 1 s: median', venues=('binance_perp',)),
}


def playbook(reference_path=REFERENCE):
    with open(reference_path, encoding='utf-8') as f:
        rows = {r['item']: r for r in csv.DictReader(f)}
    out = {}
    for ex, spec in EXCHANGES.items():
        filters = dict(f.split('=', 1) for f in rows[spec['reference']]['filters'].split('&&'))
        out[ex] = dict(delay_ms=round(float(filters['L']) * 1000), hold_ms=round(float(filters['hold_min']) * 60_000))
    return out


def eligible_symbols(exchange, title, symbols):
    title = title or ''
    if exchange == 'upbit':
        if '거래지원 종료' in title or '유의' in title:
            return None
        per = re.findall(r'\(([A-Z0-9]{1,12})\)\(([^)]*마켓)\)', title)
        if per:
            krw_syms = set()
            all_per = set()
            for sym, mk in per:
                aliases = {sym, re.sub(r'(?<=[A-Z])2$', '', sym)}
                all_per |= aliases
                if re.search(r'\bKRW\b', mk):
                    krw_syms |= aliases
            filtered = [s for s in symbols if s in krw_syms or s not in all_per]
            return filtered if (filtered or not symbols) else None
        markets = {m for m in ('KRW', 'BTC', 'USDT') if re.search(rf'\b{m}\b', title)}
        if markets and 'KRW' not in markets:
            return None
    elif exchange == 'bithumb':
        clauses = list(re.finditer(r'(원화|\b(?:KRW|BTC|USDT)\b)\s*마켓', title))
        if clauses:
            krw_syms, non_krw_syms, pos = set(), set(), 0
            for m in clauses:
                seg_syms = set(re.findall(r'\(([A-Z0-9]{1,12})\)', title[pos:m.start()]))
                if m.group(1) in ('원화', 'KRW'):
                    krw_syms |= seg_syms
                else:
                    non_krw_syms |= seg_syms
                pos = m.end()
            if krw_syms or non_krw_syms:
                filtered = [s for s in symbols if s in krw_syms]
                return filtered if (filtered or not symbols) else None
        has_krw = bool(re.search(r'원화|\bKRW\b', title))
        has_other = bool(re.search(r'\b(?:BTC|USDT)\b', title))
        if has_other and not has_krw:
            return None
    elif exchange == 'binance':
        if title.startswith('Binance Futures') or 'RWUSD' in title or 'bStocks' in title:
            return None
    return symbols


def parse_int(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        try:
            f = float(s)
            return int(f) if f.is_integer() else None
        except ValueError:
            return None


def notices(data_dir):
    for ex, spec in EXCHANGES.items():
        path = os.path.join(data_dir, spec['log'])
        if not os.path.exists(path):
            continue
        with open(path, encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        parsed = []
        for r in rows:
            if str(r.get('is_listing', '')).strip().lower() != 'true':
                continue
            raw_symbols = list(dict.fromkeys(s.strip() for s in (r.get('symbols') or '').split('|') if s.strip()))
            symbols = eligible_symbols(ex, r.get('title', ''), raw_symbols)
            if symbols is None:
                continue
            event_id = (r.get('book_capture_event_id') or '').strip() or (r.get('forward_event_id') or '').strip()
            parsed.append(dict(exchange=ex, notice_id=(r.get(spec['id']) or '').strip(), event_id=event_id,
                               symbols=symbols, notice_ms=parse_int(r.get(spec['notice'])),
                               first_seen_ms=parse_int(r.get('first_seen_ms'))))
        parsed.sort(key=lambda n: (n['notice_ms'] is None, n['notice_ms'] or 0,
                                   n['first_seen_ms'] is None, n['first_seen_ms'] or 0, n['notice_id']))
        yield from parsed


def mids(book_dir, event_id, symbol, venues=VENUES):
    if not event_id or not symbol:
        return None, None
    for venue in venues:
        path = os.path.join(book_dir, f'{event_id}_{venue}_{symbol}USDT.parquet')
        if not os.path.exists(path):
            continue
        df = pd.read_parquet(path)
        if not len(df) or not {'timestamp_ms', 'side', 'level', 'price'} <= set(df.columns):
            continue
        lvl1 = df[df['level'] == 1]
        if not len(lvl1):
            continue
        top = lvl1.pivot_table(index='timestamp_ms', columns='side', values='price', aggfunc='last')
        if {'bid', 'ask'} <= set(top.columns):
            top = top[['bid', 'ask']].dropna()
            top = top[(top['bid'] > 0) & (top['ask'] > 0) & (top['bid'] <= top['ask'])]
            if len(top):
                return venue, ((top['bid'] + top['ask']) / 2).sort_index()
    return None, None


def first_at_or_after(series, ts, max_ts=None):
    later = series[series.index >= ts]
    if max_ts is not None:
        later = later[later.index <= max_ts]
    return (int(later.index[0]), float(later.iloc[0])) if len(later) else None


def paper_trade(notice, symbol, params, book_dir):
    if notice['notice_ms'] is None or notice['first_seen_ms'] is None:
        return None
    venues = EXCHANGES[notice['exchange']].get('venues', VENUES)
    entry_target = max(notice['notice_ms'] + params['delay_ms'], notice['first_seen_ms'])
    entry_max = notice['notice_ms'] + ENTRY_WINDOW_MS
    for venue in venues:
        found_venue, series = mids(book_dir, notice['event_id'], symbol, venues=(venue,))
        if series is None:
            continue
        entry = first_at_or_after(series, entry_target, entry_max)
        if not entry or entry[1] <= 0:
            continue
        exit_target = entry[0] + params['hold_ms']
        exit_ = first_at_or_after(series, exit_target, exit_target + EXIT_WINDOW_MS)
        if not exit_ or exit_[1] <= 0:
            continue
        return dict(exchange=notice['exchange'], notice_id=notice['notice_id'], event_id=notice['event_id'],
                    symbol=symbol, venue=found_venue, notice_ms=notice['notice_ms'], first_seen_ms=notice['first_seen_ms'],
                    entry_ms=entry[0], entry_price=entry[1], exit_ms=exit_[0], exit_price=exit_[1],
                    cost=COST, net_return=exit_[1] / entry[1] - 1 - COST)
    return None


def key(t):
    return (t['exchange'], t['notice_id'], t['symbol'])


def load_ledger(ledger_path):
    if not os.path.exists(ledger_path):
        return []
    ledger, seen = [], set()
    with open(ledger_path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            t = json.loads(line)
            k = key(t)
            if k not in seen:
                seen.add(k)
                ledger.append(t)
    return ledger


def run(data_dir, book_dir, ledger_path, reference_path=REFERENCE, whale=None):
    params = playbook(reference_path)
    ledger = load_ledger(ledger_path)
    done = {key(t) for t in ledger}
    added, skipped = [], {ex: 0 for ex in EXCHANGES}
    for n in notices(data_dir):
        if not n['symbols']:
            skipped[n['exchange']] += 1
        for symbol in n['symbols']:
            if (n['exchange'], n['notice_id'], symbol) in done:
                continue
            t = paper_trade(n, symbol, params[n['exchange']], book_dir)
            if t is None:
                skipped[n['exchange']] += 1
                continue
            if whale is not None:
                t['whale_fill'] = whale.swap_entry(t)
            added.append(t)
            done.add(key(t))
    if added:
        os.makedirs(os.path.dirname(ledger_path) or '.', exist_ok=True)
        with open(ledger_path, 'a', encoding='utf-8') as f:
            f.writelines(json.dumps(t, ensure_ascii=False, sort_keys=True) + '\n' for t in added)
    summary = {}
    for ex in EXCHANGES:
        rets = [t['net_return'] for t in ledger + added if t['exchange'] == ex]
        summary[ex] = dict(trades=len(rets), median_net_return=statistics.median(rets) if rets else None,
                           skipped_missing_price=skipped[ex])
    return added, summary


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--data', default='data')
    p.add_argument('--books', default='raw/forward/book')
    p.add_argument('--ledger', default='out/paper_ledger.jsonl')
    p.add_argument('--whale-config')
    a = p.parse_args()
    whale = load_whale_adapter(a.whale_config) if a.whale_config else None
    added, summary = run(a.data, a.books, a.ledger, whale=whale)
    print(f'new paper trades: {len(added)}')
    print(f"{'exchange':<10}{'trades':>8}{'median net %':>14}{'skipped':>9}")
    for ex, s in summary.items():
        med = '' if s['median_net_return'] is None else f"{s['median_net_return'] * 100:.2f}"
        print(f"{ex:<10}{s['trades']:>8}{med:>14}{s['skipped_missing_price']:>9}")


if __name__ == '__main__':
    main()
