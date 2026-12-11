import csv, importlib.util, inspect, json, os, sys, tempfile, unittest
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from whale_adapter import WhalePaperAdapter

spec = importlib.util.spec_from_file_location('paper_run', os.path.join(HERE, '31_paper_run.py'))
paper_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(paper_run)
poll_spec = importlib.util.spec_from_file_location('poll_common', os.path.join(HERE, 'poll_common.py'))
poll_common = importlib.util.module_from_spec(poll_spec)
poll_spec.loader.exec_module(poll_common)

SELL_ASSET = dict(chain=dict(kind='evm', chainId=1), chainKey='test-chain', address='sell-token', symbol='QUOTE', decimals=6)
BUY_ASSET = dict(chain=dict(kind='evm', chainId=1), chainKey='test-chain', address='buy-token', symbol='ABC', decimals=18)


class FakeWhaleClient:
    def __init__(self, response=None):
        self.commands = []
        self.response = response

    def swap(self, command):
        self.commands.append(command)
        if self.response is not None:
            return self.response
        return {
            'kind': 'swap',
            'status': 'paper_fill',
            'fill': {
                'chainKey': command['sell']['chainKey'],
                'sell': {
                    'address': command['sell']['address'],
                    'symbol': command['sell']['symbol'],
                    'amount': command['sellAmount'],
                },
                'buy': {
                    'address': command['buy']['address'],
                    'symbol': command['buy']['symbol'],
                    'amount': '2',
                    'quotedAmount': '2',
                },
                'route': ['QUOTE->ABC'],
                'quoteSource': 'fake-quoter',
                'slippageBps': command['slippageBps'],
            },
            'reason': 'paper simulated fill',
        }

UPBIT_COLS = ['notice_id', 'title', 'category', 'first_seen_ms', 'notice_first_listed_ms', 'notice_listed_ms',
              'seen_minus_first_listed_ms', 'poll_interval_s', 'http_elapsed_ms', 'region', 'is_listing', 'symbols',
              'forward_event_id', 'binance_spot_time_rtt_ms', 'binance_fapi_time_rtt_ms', 'test_order_status',
              'book_capture_event_id']
BINANCE_COLS = ['code', 'title', 'first_seen_ms', 'release_date_ms', 'seen_minus_release_ms', 'poll_interval_s',
                'http_elapsed_ms', 'region', 'is_listing', 'symbols', 'forward_event_id', 'binance_spot_time_rtt_ms',
                'binance_fapi_time_rtt_ms', 'test_order_status', 'book_capture_event_id']
BITHUMB_COLS = ['pc_url', 'title', 'categories', 'first_seen_ms', 'published_ms', 'seen_minus_published_ms',
                'poll_interval_s', 'http_elapsed_ms', 'region', 'is_listing', 'symbols', 'forward_event_id',
                'binance_spot_time_rtt_ms', 'binance_fapi_time_rtt_ms', 'test_order_status', 'book_capture_event_id']
T = 1_800_000_000_000


def notice(notice_id, symbols, is_listing=True, title='listing', first_seen_ms=None, notice_ms=None):
    return dict(notice_id=notice_id, title=title, first_seen_ms=T + 500 if first_seen_ms is None else first_seen_ms,
                notice_first_listed_ms=T if notice_ms is None else notice_ms,
                notice_listed_ms=T, is_listing=is_listing, symbols='|'.join(symbols),
                forward_event_id=f'FU{notice_id}')


def binance_notice(code, symbols, title, is_listing=True, first_seen_ms=T + 500, release_date_ms=T):
    return dict(code=code, title=title, first_seen_ms=first_seen_ms, release_date_ms=release_date_ms,
                is_listing=is_listing, symbols='|'.join(symbols), forward_event_id=f'FB{code[:12]}')


def bithumb_notice(url, symbols, title='마켓 추가 (ABC)', is_listing=True, first_seen_ms=T + 500, published_ms=T):
    return dict(pc_url=url, title=title, categories='마켓 추가', first_seen_ms=first_seen_ms,
                published_ms=published_ms, is_listing=is_listing, symbols='|'.join(symbols),
                forward_event_id='FT' + url.rstrip('/').split('/')[-1])


def book_rows(points):
    return [dict(event_id='', venue='', market='', timestamp_ms=ts, source='ws_depth20_100ms', side=side, level=1,
                 price=mid + (0.5 if side == 'ask' else -0.5), qty=1.0)
            for ts, mid in points for side in ('bid', 'ask')]


class PaperRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = os.path.join(self.tmp.name, 'data')
        self.books = os.path.join(self.tmp.name, 'books')
        self.ledger = os.path.join(self.tmp.name, 'out', 'ledger.jsonl')
        os.makedirs(self.data)
        os.makedirs(self.books)

    def tearDown(self):
        self.tmp.cleanup()

    def write_csv(self, filename, cols, rows):
        with open(os.path.join(self.data, filename), 'w', newline='', encoding='utf-8') as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            [w.writerow({c: r.get(c, '') for c in cols}) for r in rows]

    def write_log(self, rows):
        self.write_csv('upbit_poll_log.csv', UPBIT_COLS, rows)

    def read_ledger(self):
        with open(self.ledger, encoding='utf-8') as f:
            return [json.loads(line) for line in f if line.strip()]

    def write_book(self, event_id, symbol, points, venue='binance_spot'):
        pd.DataFrame(book_rows(points)).to_parquet(
            os.path.join(self.books, f'{event_id}_{venue}_{symbol}USDT.parquet'), index=False)

    def test_records_one_trade_with_expected_net_return(self):
        self.write_log([notice('1', ['ABC']), notice('2', [], is_listing=False)])
        self.write_book('FU1', 'ABC', [(T + 900, 99.0), (T + 1000, 100.0), (T + 200_000, 130.0), (T + 301_000, 110.0)])
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0]['entry_ms'], added[0]['exit_ms']), (T + 1000, T + 301_000))
        self.assertAlmostEqual(added[0]['net_return'], 110.0 / 100.0 - 1 - paper_run.COST)
        self.assertEqual(summary['upbit']['trades'], 1)
        self.assertAlmostEqual(summary['upbit']['median_net_return'], added[0]['net_return'])
        self.assertEqual(summary['upbit']['skipped_missing_price'], 0)
        self.assertEqual([t['event_id'] for t in self.read_ledger()], ['FU1'])

    def test_missing_price_skips_and_counts(self):
        self.write_log([notice('1', ['ABC']), notice('2', ['XYZ'])])
        self.write_book('FU1', 'ABC', [(T + 1000, 100.0), (T + 200_000, 105.0)])
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(added, [])
        self.assertEqual(summary['upbit'], dict(trades=0, median_net_return=None, skipped_missing_price=2))
        self.assertFalse(os.path.exists(self.ledger))

    def test_rerun_adds_no_duplicate(self):
        self.write_log([notice('1', ['ABC'])])
        self.write_book('FU1', 'ABC', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        paper_run.run(self.data, self.books, self.ledger)
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(added, [])
        self.assertEqual(summary['upbit']['trades'], 1)
        self.assertEqual(len(self.read_ledger()), 1)

    def test_playbook_comes_from_reference_values(self):
        self.assertEqual(paper_run.playbook()['upbit'], dict(delay_ms=1000, hold_ms=300_000))

    def test_upbit_filters_non_krw_and_caution_notices(self):
        self.write_log([
            notice('1', ['AAA'], title='KRW 마켓 디지털 자산 추가 (AAA)'),
            notice('2', ['BBB'], title='BTC, USDT 마켓 신규 거래지원 안내 (BBB)'),
            notice('3', ['CCC'], title='KRW 마켓 거래지원 종료 안내 (CCC)'),
            notice('4', ['DDD'], title='유의 촉구 안내 (DDD)'),
            notice('5', ['TIA', 'IO'], title='셀레스티아(TIA)(KRW, BTC, USDT 마켓), 아이오넷(IO)(BTC, USDT 마켓) 신규 거래지원 안내'),
        ])
        for nid, sym in (('1', 'AAA'), ('2', 'BBB'), ('3', 'CCC'), ('4', 'DDD'), ('5', 'TIA'), ('5', 'IO')):
            self.write_book(f'FU{nid}', sym, [(T + 1000, 100.0), (T + 301_000, 110.0)])
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual([(t['notice_id'], t['symbol']) for t in added], [('1', 'AAA'), ('5', 'TIA')])
        self.assertEqual(summary['upbit']['trades'], 2)
        self.assertEqual(summary['upbit']['skipped_missing_price'], 0)

    def test_binance_excludes_futures_and_uses_perp_venue(self):
        self.write_csv('binance_poll_log.csv', BINANCE_COLS, [
            binance_notice('spot1', ['AAA'], 'Binance Will List AAA (AAA)'),
            binance_notice('fut1', ['BBB'], 'Binance Futures Will Launch USDⓈ-Margined BBBUSDT Perpetual Contract'),
        ])
        self.write_book('FBspot1', 'AAA', [(T + 1000, 50.0), (T + 301_000, 60.0)], venue='binance_spot')
        self.write_book('FBspot1', 'AAA', [(T + 1000, 100.0), (T + 301_000, 115.0)], venue='binance_perp')
        self.write_book('FBfut1', 'BBB', [(T + 1000, 100.0), (T + 301_000, 120.0)], venue='binance_perp')
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(len(added), 1)
        self.assertEqual((added[0]['notice_id'], added[0]['venue']), ('spot1', 'binance_perp'))
        self.assertAlmostEqual(added[0]['net_return'], 115.0 / 100.0 - 1 - paper_run.COST)
        self.assertEqual(summary['binance']['trades'], 1)

    def test_bithumb_filters_btc_market_and_trades_krw(self):
        self.write_csv('bithumb_poll_log.csv', BITHUMB_COLS, [
            bithumb_notice('https://feed.bithumb.com/notice/99', ['ABC'], title='마켓 추가 (ABC)',
                           published_ms=T, first_seen_ms=T + 500),
            bithumb_notice('https://feed.bithumb.com/notice/100', ['HVH'], title='하바(HVH) BTC 마켓 추가',
                           published_ms=T + 1000, first_seen_ms=T + 1500),
            bithumb_notice('https://feed.bithumb.com/notice/101', ['KWENTA', 'EDU'],
                           title='크웬타(KWENTA) BTC 마켓, 오픈 캠퍼스(EDU) 원화 마켓 추가',
                           published_ms=T + 2000, first_seen_ms=T + 2500),
            bithumb_notice('https://feed.bithumb.com/notice/102', ['LINA', 'AQT'],
                           title='리니어파이낸스(LINA) 원화 마켓 추가 및 알파쿼크(AQT) BTC 마켓 상장 이벤트 지급 안내',
                           published_ms=T + 3000, first_seen_ms=T + 3500),
            bithumb_notice('https://feed.bithumb.com/notice/103', ['RLC', 'ASTA', 'DRM'],
                           title='아이젝(RLC) 원화 마켓 추가 및 아스타(ASTA), 두드림체인(DRM) BTC 마켓 상장 이벤트 안내',
                           published_ms=T + 4000, first_seen_ms=T + 4500),
            bithumb_notice('https://feed.bithumb.com/notice/104', ['ARDR', 'QKC'],
                           title='아더(ARDR) 원화 마켓 추가 및 쿼크체인(QKC) 재거래지원 안내',
                           published_ms=T + 5000, first_seen_ms=T + 5500),
        ])
        self.write_book('FT99', 'ABC', [(T + 1000, 100.0), (T + 301_000, 105.0)])
        self.write_book('FT100', 'HVH', [(T + 2000, 100.0), (T + 302_000, 105.0)])
        self.write_book('FT101', 'KWENTA', [(T + 3000, 100.0), (T + 303_000, 105.0)])
        self.write_book('FT101', 'EDU', [(T + 3000, 100.0), (T + 303_000, 105.0)])
        self.write_book('FT102', 'LINA', [(T + 4000, 100.0), (T + 304_000, 105.0)])
        self.write_book('FT102', 'AQT', [(T + 4000, 100.0), (T + 304_000, 105.0)])
        self.write_book('FT103', 'RLC', [(T + 5000, 100.0), (T + 305_000, 105.0)])
        self.write_book('FT103', 'ASTA', [(T + 5000, 100.0), (T + 305_000, 105.0)])
        self.write_book('FT103', 'DRM', [(T + 5000, 100.0), (T + 305_000, 105.0)])
        self.write_book('FT104', 'ARDR', [(T + 6000, 100.0), (T + 306_000, 105.0)])
        self.write_book('FT104', 'QKC', [(T + 6000, 100.0), (T + 306_000, 105.0)])
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual([(t['event_id'], t['symbol']) for t in added],
                         [('FT99', 'ABC'), ('FT101', 'EDU'), ('FT102', 'LINA'), ('FT103', 'RLC'), ('FT104', 'ARDR')])
        self.assertEqual(summary['bithumb']['trades'], 5)
        self.assertEqual(summary['bithumb']['skipped_missing_price'], 0)

    def test_stale_entry_and_exit_windows_rejected(self):
        self.write_log([notice('1', ['AAA']), notice('2', ['BBB'])])
        self.write_book('FU1', 'AAA', [(T + 91_000, 100.0), (T + 391_000, 110.0)])
        self.write_book('FU2', 'BBB', [(T + 1000, 100.0), (T + 301_000 + 300_001, 110.0)])
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(added, [])
        self.assertEqual(summary['upbit']['skipped_missing_price'], 2)

    def test_venue_fallback_and_invalid_quotes_filtered(self):
        self.write_log([notice('1', ['AAA']), notice('2', ['BBB'])])
        bad_spot = [
            dict(event_id='FU1', venue='binance_spot', market='AAAUSDT', timestamp_ms=T + 1000,
                 source='ws_depth20_100ms', side='bid', level=1, price=105.0, qty=1.0),
            dict(event_id='FU1', venue='binance_spot', market='AAAUSDT', timestamp_ms=T + 1000,
                 source='ws_depth20_100ms', side='ask', level=1, price=100.0, qty=1.0),
            dict(event_id='FU1', venue='binance_spot', market='AAAUSDT', timestamp_ms=T + 301_000,
                 source='ws_depth20_100ms', side='bid', level=1, price=0.0, qty=1.0),
            dict(event_id='FU1', venue='binance_spot', market='AAAUSDT', timestamp_ms=T + 301_000,
                 source='ws_depth20_100ms', side='ask', level=1, price=0.0, qty=1.0),
        ]
        pd.DataFrame(bad_spot).to_parquet(
            os.path.join(self.books, 'FU1_binance_spot_AAAUSDT.parquet'), index=False)
        self.write_book('FU1', 'AAA', [(T + 1000, 100.0), (T + 301_000, 112.0)], venue='binance_perp')
        self.write_book('FU2', 'BBB', [(T + 1000, 100.0)], venue='binance_spot')
        self.write_book('FU2', 'BBB', [(T + 1000, 100.0), (T + 301_000, 108.0)], venue='binance_perp')
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual([(t['notice_id'], t['venue']) for t in added],
                         [('1', 'binance_perp'), ('2', 'binance_perp')])
        self.assertEqual(summary['upbit']['trades'], 2)

    def test_malformed_timestamps_and_duplicate_symbols_handled(self):
        self.write_log([
            notice('1', ['AAA'], notice_ms=''),
            notice('2', ['BBB', 'BBB']),
        ])
        self.write_book('FU2', 'BBB', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        added, summary = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]['notice_id'], '2')
        self.assertEqual(summary['upbit']['trades'], 1)
        self.assertEqual(summary['upbit']['skipped_missing_price'], 1)

    def test_ledger_blank_lines_duplicates_and_deterministic_order(self):
        self.write_log([
            notice('2', ['BBB'], notice_ms=T + 10_000, first_seen_ms=T + 10_500),
            notice('1', ['AAA'], notice_ms=T, first_seen_ms=T + 500),
        ])
        self.write_book('FU1', 'AAA', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        self.write_book('FU2', 'BBB', [(T + 11_000, 100.0), (T + 311_000, 120.0)])
        added, _ = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual([t['notice_id'] for t in added], ['1', '2'])
        with open(self.ledger, 'r', encoding='utf-8') as f:
            first_lines = f.readlines()
        with open(self.ledger, 'a', encoding='utf-8') as f:
            f.write('\n' + first_lines[0])
        added2, summary2 = paper_run.run(self.data, self.books, self.ledger)
        self.assertEqual(added2, [])
        self.assertEqual(summary2['upbit']['trades'], 2)

    def test_capture_books_default_exceeds_five_minute_hold(self):
        sig = inspect.signature(poll_common.capture_books)
        self.assertGreater(sig.parameters['seconds'].default, 300)

    def test_configured_whale_client_receives_paper_swap_and_records_fill(self):
        self.write_log([notice('1', ['ABC'])])
        self.write_book('FU1', 'ABC', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        client = FakeWhaleClient()
        adapter = WhalePaperAdapter(client=client, sell=SELL_ASSET, buy_assets={'ABC': BUY_ASSET}, sell_amount='1', slippage_bps=0)
        added, summary = paper_run.run(self.data, self.books, self.ledger, whale=adapter)
        self.assertEqual(len(client.commands), 1)
        cmd = client.commands[0]
        self.assertEqual(cmd['kind'], 'swap')
        self.assertEqual(cmd['mode'], 'paper')
        self.assertEqual(cmd['idempotencyKey'], 'paper:upbit:1:ABC')
        self.assertEqual(cmd['sell'], SELL_ASSET)
        self.assertEqual(cmd['buy'], BUY_ASSET)
        self.assertEqual(cmd['sellAmount'], '1')
        self.assertEqual(cmd['slippageBps'], 0)
        self.assertEqual(len(added), 1)
        self.assertAlmostEqual(added[0]['net_return'], 110.0 / 100.0 - 1 - paper_run.COST)
        self.assertEqual(added[0]['whale_fill']['status'], 'paper_fill')
        self.assertEqual(added[0]['whale_fill']['idempotencyKey'], 'paper:upbit:1:ABC')
        self.assertEqual(added[0]['whale_fill']['fill']['quoteSource'], 'fake-quoter')
        self.assertEqual(summary['upbit']['trades'], 1)
        self.assertAlmostEqual(summary['upbit']['median_net_return'], added[0]['net_return'])
        stored = self.read_ledger()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['whale_fill']['status'], 'paper_fill')

    def test_no_whale_client_leaves_run_unchanged(self):
        self.write_log([notice('1', ['ABC'])])
        self.write_book('FU1', 'ABC', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        other_ledger = os.path.join(self.tmp.name, 'out', 'ledger_none.jsonl')
        added_default, summary_default = paper_run.run(self.data, self.books, self.ledger)
        added_none, summary_none = paper_run.run(self.data, self.books, other_ledger, whale=None)
        self.assertEqual(added_default, added_none)
        self.assertEqual(summary_default, summary_none)
        self.assertNotIn('whale_fill', added_default[0])
        self.assertEqual(self.read_ledger(), added_none)

    def test_rerun_with_whale_client_does_not_resend_recorded_trade(self):
        self.write_log([notice('1', ['ABC'])])
        self.write_book('FU1', 'ABC', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        client = FakeWhaleClient()
        adapter = WhalePaperAdapter(client=client, sell=SELL_ASSET, buy_assets={'ABC': BUY_ASSET}, sell_amount='1', slippage_bps=0)
        paper_run.run(self.data, self.books, self.ledger, whale=adapter)
        added, summary = paper_run.run(self.data, self.books, self.ledger, whale=adapter)
        self.assertEqual(added, [])
        self.assertEqual(len(client.commands), 1)
        self.assertEqual(summary['upbit']['trades'], 1)

    def test_unconfigured_symbol_records_skipped_whale_fill_without_calling_client(self):
        self.write_log([notice('1', ['ABC'])])
        self.write_book('FU1', 'ABC', [(T + 1000, 100.0), (T + 301_000, 110.0)])
        client = FakeWhaleClient()
        adapter = WhalePaperAdapter(client=client, sell=SELL_ASSET, buy_assets={}, sell_amount='1', slippage_bps=0)
        added, summary = paper_run.run(self.data, self.books, self.ledger, whale=adapter)
        self.assertEqual(client.commands, [])
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]['whale_fill']['status'], 'skipped')
        self.assertIsNone(added[0]['whale_fill']['fill'])
        self.assertEqual(summary['upbit']['trades'], 1)


if __name__ == '__main__':
    unittest.main()
