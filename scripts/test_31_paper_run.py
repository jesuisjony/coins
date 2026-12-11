import csv, importlib.util, json, os, sys, tempfile, unittest
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from whale_adapter import WhalePaperAdapter

spec = importlib.util.spec_from_file_location('paper_run', os.path.join(HERE, '31_paper_run.py'))
paper_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(paper_run)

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
T = 1_800_000_000_000


def notice(notice_id, symbols, is_listing=True):
    return dict(notice_id=notice_id, title='listing', first_seen_ms=T + 500, notice_first_listed_ms=T,
                notice_listed_ms=T, is_listing=is_listing, symbols='|'.join(symbols),
                forward_event_id=f'FU{notice_id}')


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

    def write_log(self, rows):
        with open(os.path.join(self.data, 'upbit_poll_log.csv'), 'w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=UPBIT_COLS)
            w.writeheader()
            [w.writerow({c: r.get(c, '') for c in UPBIT_COLS}) for r in rows]

    def read_ledger(self):
        with open(self.ledger) as f:
            return [json.loads(line) for line in f]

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
