import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from whale_adapter import WhaleMcpClient, WhalePaperAdapter, build_swap_command, load_whale_adapter

SELL_ASSET = dict(chain=dict(kind='evm', chainId=1), chainKey='test-chain', address='sell-token', symbol='QUOTE', decimals=6)
BUY_ASSET = dict(chain=dict(kind='evm', chainId=1), chainKey='test-chain', address='buy-token', symbol='ABC', decimals=18)
TRADE = dict(exchange='upbit', notice_id='1', event_id='FU1', symbol='ABC')


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class WhaleAdapterTest(unittest.TestCase):
    def test_live_mode_is_refused_everywhere(self):
        calls = []

        def fake_swap(cmd):
            calls.append(cmd)
            return {}

        with self.assertRaises(ValueError):
            build_swap_command(TRADE, SELL_ASSET, BUY_ASSET, '1', 0, mode='live')
        with self.assertRaises(ValueError):
            WhalePaperAdapter(client=fake_swap, sell=SELL_ASSET, buy_assets={'ABC': BUY_ASSET}, sell_amount='1', slippage_bps=0, mode='live')
        adapter = WhalePaperAdapter(client=fake_swap, sell=SELL_ASSET, buy_assets={'ABC': BUY_ASSET}, sell_amount='1', slippage_bps=0)
        with self.assertRaises(ValueError):
            adapter.swap_entry(TRADE, mode='live')

        def fake_post(*args, **kwargs):
            calls.append((args, kwargs))
            return FakeResponse({})

        mcp = WhaleMcpClient('http://127.0.0.1:8788/mcp', post=fake_post)
        with self.assertRaises(ValueError):
            mcp.swap({'kind': 'swap', 'mode': 'live'})
        with self.assertRaises(ValueError):
            mcp.call('swap', {'mode': 'live'})
        self.assertEqual(calls, [])

    def test_config_with_live_mode_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'whale.json')
            with open(path, 'w') as f:
                json.dump(
                    {
                        'mcp_url': 'http://127.0.0.1:8788/mcp',
                        'sell': SELL_ASSET,
                        'buy_assets': {'ABC': BUY_ASSET},
                        'sell_amount': '1',
                        'slippage_bps': 0,
                        'mode': 'live',
                    },
                    f,
                )
            with self.assertRaises(ValueError):
                load_whale_adapter(path)

    def test_mcp_client_sends_paper_swap_jsonrpc(self):
        sent = []
        fill = {
            'kind': 'swap',
            'status': 'paper_fill',
            'fill': {
                'chainKey': 'test-chain',
                'sell': {'address': 'sell-token', 'symbol': 'QUOTE', 'amount': '1'},
                'buy': {'address': 'buy-token', 'symbol': 'ABC', 'amount': '2', 'quotedAmount': '2'},
                'route': ['QUOTE->ABC'],
                'quoteSource': 'fake-quoter',
                'slippageBps': 0,
            },
            'reason': 'paper simulated fill',
        }

        def fake_post(url, **kwargs):
            body = kwargs['json']
            sent.append((url, body, kwargs.get('headers'), kwargs.get('timeout')))
            return FakeResponse({'jsonrpc': '2.0', 'id': body['id'], 'result': {'content': [{'type': 'text', 'text': json.dumps(fill)}]}})

        mcp = WhaleMcpClient('http://127.0.0.1:8788', post=fake_post)
        adapter = WhalePaperAdapter(client=mcp, sell=SELL_ASSET, buy_assets={'ABC': BUY_ASSET}, sell_amount='1', slippage_bps=0)
        recorded = adapter.swap_entry(TRADE)
        self.assertEqual(len(sent), 1)
        url, body, _, _ = sent[0]
        self.assertEqual(url, 'http://127.0.0.1:8788/mcp')
        self.assertEqual(body['method'], 'tools/call')
        self.assertEqual(body['params']['name'], 'swap')
        self.assertEqual(body['params']['arguments']['mode'], 'paper')
        self.assertNotIn('kind', body['params']['arguments'])
        self.assertEqual(recorded['status'], 'paper_fill')
        self.assertEqual(recorded['fill'], fill['fill'])

    def test_adapter_supports_call_interface(self):
        seen = []

        class FakeCallClient:
            def call(self, tool, args):
                seen.append((tool, args))
                return {'kind': 'swap', 'status': 'paper_fill', 'fill': {'quoteSource': 'fake'}, 'reason': 'ok'}

        adapter = WhalePaperAdapter(client=FakeCallClient(), sell=SELL_ASSET, buy_assets={'ABC': BUY_ASSET}, sell_amount='1', slippage_bps=0)
        recorded = adapter.swap_entry(TRADE)
        self.assertEqual(seen[0][0], 'swap')
        self.assertEqual(seen[0][1]['mode'], 'paper')
        self.assertEqual(recorded['status'], 'paper_fill')

    def test_mcp_client_rejects_insecure_or_credentialed_urls(self):
        with self.assertRaises(ValueError):
            WhaleMcpClient('http://example.com/mcp')
        with self.assertRaises(ValueError):
            WhaleMcpClient('https://user:pass@example.com/mcp')


if __name__ == '__main__':
    unittest.main()
