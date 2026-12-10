"""Whether each Coinbase listing already traded on another venue at its announcement. Same rule as 04_metrics.find_ext
(first venue in EXT_ORDER, Coinbase excluded, with >=3 public 1m candles in the 3 h before the announcement).
Events with no announcement time are skipped; excluded_events already gives their reason.
Output: data/coinbase_ext_at_ann.parquet and .csv, collection_batch v4."""
import sys, importlib, pandas as pd
sys.path.insert(0,'scripts')
from concurrent.futures import ThreadPoolExecutor
find_ext=importlib.import_module('04_metrics').find_ext
m=pd.read_parquet('data/events_metrics.parquet')
c=m[(m.exchange=='Coinbase')&m.announcement_ms.notna()].sort_values('event_id')
def row(r):
    v,mk=find_ext(r.symbol,'coinbase',int(r.announcement_ms))
    return dict(event_id=r.event_id,symbol=r.symbol,announcement_ms=int(r.announcement_ms),ext_at_ann=v,ext_market=mk,already_trading_elsewhere=v is not None,collection_batch='v4')
with ThreadPoolExecutor(6) as tp: out=pd.DataFrame(list(tp.map(row,c.itertuples())))
out['announcement_ms']=out.announcement_ms.astype('Int64')
out.to_parquet('data/coinbase_ext_at_ann.parquet',index=False)
out.to_csv('data/coinbase_ext_at_ann.csv',index=False)
print(len(out),out.already_trading_elsewhere.sum(),out.ext_at_ann.value_counts().to_dict())
