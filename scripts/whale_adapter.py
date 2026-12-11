import json
import urllib.parse
import requests

PAPER_MODE = 'paper'
ASSET_FIELDS = ('chain', 'chainKey', 'address', 'symbol', 'decimals')


def _require_paper_mode(mode):
    if mode == 'live':
        raise ValueError('live mode is refused')
    if mode != PAPER_MODE:
        raise ValueError(f'unsupported swap mode: {mode}')


def _validate_asset(asset, label):
    if not isinstance(asset, dict):
        raise ValueError(f'{label} asset must be a dict')
    missing = [k for k in ASSET_FIELDS if k not in asset]
    if missing:
        raise ValueError(f'{label} asset missing fields: {", ".join(missing)}')
    return dict(asset)


def idempotency_key(trade):
    return f"paper:{trade['exchange']}:{trade['notice_id']}:{trade['symbol']}"


def build_swap_command(trade, sell, buy, sell_amount, slippage_bps, mode=PAPER_MODE):
    _require_paper_mode(mode)
    amount = str(sell_amount)
    if not amount.isdigit() or int(amount) <= 0:
        raise ValueError('sell_amount must be a positive integer string')
    if not isinstance(slippage_bps, int) or isinstance(slippage_bps, bool) or slippage_bps < 0:
        raise ValueError('slippage_bps must be a non-negative integer')
    return {
        'kind': 'swap',
        'idempotencyKey': idempotency_key(trade),
        'sell': _validate_asset(sell, 'sell'),
        'buy': _validate_asset(buy, 'buy'),
        'sellAmount': amount,
        'slippageBps': slippage_bps,
        'mode': mode,
    }


class WhaleMcpClient:
    def __init__(self, endpoint, timeout=20, post=None):
        parsed = urllib.parse.urlparse(endpoint)
        local = parsed.scheme == 'http' and parsed.hostname in ('localhost', '127.0.0.1', '::1')
        if parsed.scheme != 'https' and not local:
            raise ValueError('endpoint must use https (or http on localhost)')
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('endpoint must not include credentials, query, or fragment')
        path = parsed.path if parsed.path.endswith('/mcp') else '/mcp'
        self.endpoint = urllib.parse.urlunparse((parsed.scheme, parsed.netloc, path, '', '', ''))
        self.timeout = timeout
        self._post = post or requests.post
        self._id = 0

    def call(self, tool, arguments):
        if tool == 'swap':
            _require_paper_mode(arguments.get('mode'))
        self._id += 1
        payload = {
            'jsonrpc': '2.0',
            'id': self._id,
            'method': 'tools/call',
            'params': {'name': tool, 'arguments': arguments},
        }
        headers = {
            'content-type': 'application/json',
            'accept': 'application/json, text/event-stream',
            'mcp-protocol-version': '2025-06-18',
        }
        response = self._post(self.endpoint, json=payload, headers=headers, timeout=self.timeout)
        response.raise_for_status()
        body = response.json()
        if 'error' in body and body['error']:
            raise RuntimeError(body['error'].get('message', 'whale mcp error'))
        result = body.get('result', {})
        content = result.get('content') or []
        text = next((p.get('text', '') for p in content if p.get('type') == 'text'), '')
        if result.get('isError'):
            raise RuntimeError(text or 'whale tool error')
        return json.loads(text) if text else {}

    def swap(self, command):
        _require_paper_mode(command.get('mode'))
        args = {k: v for k, v in command.items() if k != 'kind'}
        return self.call('swap', args)


class WhalePaperAdapter:
    def __init__(self, client, sell, buy_assets, sell_amount, slippage_bps, mode=PAPER_MODE):
        _require_paper_mode(mode)
        self.client = client
        self.sell = _validate_asset(sell, 'sell')
        self.buy_assets = buy_assets
        self.sell_amount = str(sell_amount)
        if not self.sell_amount.isdigit() or int(self.sell_amount) <= 0:
            raise ValueError('sell_amount must be a positive integer string')
        if not isinstance(slippage_bps, int) or isinstance(slippage_bps, bool) or slippage_bps < 0:
            raise ValueError('slippage_bps must be a non-negative integer')
        self.slippage_bps = slippage_bps
        self.mode = mode

    def _resolve_buy(self, symbol):
        if callable(self.buy_assets):
            return self.buy_assets(symbol)
        return self.buy_assets.get(symbol)

    def _dispatch(self, command):
        if hasattr(self.client, 'swap'):
            return self.client.swap(command)
        if hasattr(self.client, 'call'):
            args = {k: v for k, v in command.items() if k != 'kind'}
            return self.client.call('swap', args)
        if callable(self.client):
            return self.client(command)
        raise TypeError('whale client must define swap, call, or be callable')

    def swap_entry(self, trade, mode=None):
        active_mode = self.mode if mode is None else mode
        _require_paper_mode(active_mode)
        buy = self._resolve_buy(trade['symbol'])
        if buy is None:
            return {
                'idempotencyKey': idempotency_key(trade),
                'status': 'skipped',
                'fill': None,
                'reason': f"no buy asset configured for {trade['symbol']}",
            }
        command = build_swap_command(
            trade,
            sell=self.sell,
            buy=buy,
            sell_amount=self.sell_amount,
            slippage_bps=self.slippage_bps,
            mode=active_mode,
        )
        result = self._dispatch(command)
        if not isinstance(result, dict):
            raise ValueError('whale client returned non-dict result')
        return {
            'idempotencyKey': command['idempotencyKey'],
            'status': result.get('status'),
            'fill': result.get('fill'),
            'reason': result.get('reason'),
        }


def load_whale_adapter(config_path):
    with open(config_path) as f:
        cfg = json.load(f)
    client = WhaleMcpClient(cfg['mcp_url'])
    return WhalePaperAdapter(
        client=client,
        sell=cfg['sell'],
        buy_assets=cfg.get('buy_assets', {}),
        sell_amount=cfg['sell_amount'],
        slippage_bps=cfg['slippage_bps'],
        mode=cfg.get('mode', PAPER_MODE),
    )
