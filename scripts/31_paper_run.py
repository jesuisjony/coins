import argparse, csv, json, os, statistics, sys
import pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from final_common import COST
from whale_adapter import load_whale_adapter

REFERENCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'final_reference_values.csv')
EXCHANGES = {
    'upbit': dict(log='upbit_poll_log.csv', id='notice_id', notice='notice_first_listed_ms',
                  reference='Upbit KRW tick 1 s 5 min: median'),
    'bithumb': dict(log='bithumb_poll_log.csv', id='pc_url', notice='published_ms',
                    reference='Bithumb official tick 1 s 5 min: median'),
    'binance': dict(log='binance_poll_log.csv', id='code', notice='release_date_ms',
                    reference='Binance spot prior perp tick 1 s: median'),
}
VENUES = ('binance_spot', 'binance_perp')


def playbook(reference_path=REFERENCE):
    with open(reference_path) as f:
        rows = {r['item']: r for r in csv.DictReader(f)}
    out = {}
    for ex, spec in EXCHANGES.items():
        filters = dict(f.split('=', 1) for f in rows[spec['reference']]['filters'].split('&&'))
        out[ex] = dict(delay_ms=round(float(filters['L']) * 1000), hold_ms=round(float(filters['hold_min']) * 60_000))
    return out


def notices(data_dir):
    for ex, spec in EXCHANGES.items():
        path = os.path.join(data_dir, spec['log'])
        if not os.path.exists(path):
            continue
        with open(path) as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            if r['is_listing'] != 'True':
                continue
            yield dict(exchange=ex, notice_id=r[spec['id']], event_id=r['forward_event_id'],
                       symbols=[s for s in r['symbols'].split('|') if s],
                       notice_ms=int(r[spec['notice']]), first_seen_ms=int(r['first_seen_ms']))


def mids(book_dir, event_id, symbol):
    for venue in VENUES:
        path = os.path.join(book_dir, f'{event_id}_{venue}_{symbol}USDT.parquet')
        if not os.path.exists(path):
            continue
        top = pd.read_parquet(path).query('level == 1').pivot_table(index='timestamp_ms', columns='side', values='price')
        if {'bid', 'ask'} <= set(top.columns):
            top = top.dropna()
            return venue, ((top['bid'] + top['ask']) / 2).sort_index()
    return None, None


def first_at_or_after(series, ts):
    later = series[series.index >= ts]
    return (int(later.index[0]), float(later.iloc[0])) if len(later) else None


def paper_trade(notice, symbol, params, book_dir):
    venue, series = mids(book_dir, notice['event_id'], symbol)
    if series is None:
        return None
    entry = first_at_or_after(series, max(notice['notice_ms'] + params['delay_ms'], notice['first_seen_ms']))
    exit_ = entry and first_at_or_after(series, entry[0] + params['hold_ms'])
    if not exit_:
        return None
    return dict(exchange=notice['exchange'], notice_id=notice['notice_id'], event_id=notice['event_id'],
                symbol=symbol, venue=venue, notice_ms=notice['notice_ms'], first_seen_ms=notice['first_seen_ms'],
                entry_ms=entry[0], entry_price=entry[1], exit_ms=exit_[0], exit_price=exit_[1],
                cost=COST, net_return=exit_[1] / entry[1] - 1 - COST)


def key(t):
    return (t['exchange'], t['notice_id'], t['symbol'])


def run(data_dir, book_dir, ledger_path, reference_path=REFERENCE, whale=None):
    params = playbook(reference_path)
    ledger = []
    if os.path.exists(ledger_path):
        with open(ledger_path) as f:
            ledger = [json.loads(line) for line in f]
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
        with open(ledger_path, 'a') as f:
            f.writelines(json.dumps(t, ensure_ascii=False) + '\n' for t in added)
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
