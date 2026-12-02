"""Fetch real completed historical OHLC for stocks, ETFs, and convertible bonds."""
from datetime import date, datetime, timedelta
import math
import re
from zoneinfo import ZoneInfo
import pandas as pd


_TX_URL = 'https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get'
_TX_LEGACY_URL = 'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get'
_CST = ZoneInfo('Asia/Shanghai')


def _tx_symbol(code, asset_type):
    code = str(code)
    if not re.fullmatch(r'\d{6}', code):
        raise ValueError('历史行情代码必须为6位数字')
    if asset_type == 'index':
        if code != '000300':
            raise ValueError('仅支持已核验的沪深300指数')
        return 'sh000300'
    if asset_type not in ('stock', 'etf'):
        raise ValueError('腾讯日线仅用于已核验类型')
    if asset_type == 'etf':
        if code.startswith(('5', '6')):return 'sh'+code
        if code.startswith(('1', '0', '3')):return 'sz'+code
        raise ValueError('ETF市场代码待核验')
    if code.startswith('6'):return 'sh'+code
    if code.startswith(('0', '3')):return 'sz'+code
    if code.startswith(('4', '8', '9')):return 'bj'+code
    raise ValueError('股票市场代码待核验')


def _tx_frame(payload, symbol, *, adjust, begin, end, today):
    """Parse one provider response without mixing adjusted and raw candles."""
    if not isinstance(payload, dict) or isinstance(payload.get('code'),bool) or payload.get('code') != 0:
        raise ValueError('腾讯历史行情返回失败状态')
    data = payload.get('data')
    if not isinstance(data, dict) or not isinstance(data.get(symbol), dict):
        raise ValueError('腾讯历史行情证券身份不匹配')
    key = 'qfqday' if adjust == 'qfq' else 'day'
    rows = data[symbol].get(key)
    # In particular, raw `day` is NEVER accepted for a stock qfq request.
    if not isinstance(rows, list) or not rows or len(rows) > 641:
        raise ValueError('腾讯历史行情为空、过量或缺少所需复权字段')
    records = []
    amount_complete = True
    seen = set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 6 or not isinstance(row[0], str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',row[0]):
            raise ValueError('腾讯真实OHLCV字段不完整')
        day = date.fromisoformat(row[0])
        if day > today or day in seen:
            raise ValueError('腾讯历史日线包含未来或重复日期')
        seen.add(day)
        values = []
        for value in row[1:6]:
            if isinstance(value, bool):raise ValueError('腾讯日线数值无效')
            number = float(value)
            if not math.isfinite(number):raise ValueError('腾讯日线数值非有限')
            values.append(number)
        opened, close, high, low, volume = values
        if (min(opened,close,high,low) <= 0 or volume < 0 or
                high < max(opened,close,low) or low > min(opened,close,high)):
            raise ValueError('腾讯日线价格或成交量关系无效')
        # Same newfqkline schema/units as AKShare stock_hist_tx: column 5 is
        # shares for STAR 688/689, lots for other securities and indexes.
        multiplier = 1 if symbol.startswith(('sh688','sh689')) else 100
        if not math.isfinite(volume*multiplier):raise ValueError('腾讯成交量单位换算溢出')
        record = {'date':pd.Timestamp(day),'open':opened,'close':close,
                  'high':high,'low':low,'volume':volume*multiplier}
        if len(row) > 8 and row[8] not in (None, ''):
            amount = float(row[8])
            if isinstance(row[8],bool) or not math.isfinite(amount) or amount < 0:
                raise ValueError('腾讯成交额字段无效')
            if not math.isfinite(amount*10000):raise ValueError('腾讯成交额单位换算溢出')
            record['amount'] = amount*10000  # provider's unit is RMB 10,000
        else:
            amount_complete = False
        if begin <= day <= end:records.append(record)
    if not records:raise ValueError('腾讯历史行情在请求日期内为空')
    frame = pd.DataFrame(records).sort_values('date').reset_index(drop=True)
    # No price*volume fabrication: missing amount keeps liquidity entry checks
    # blocked while real OHLCV still supports historical structure research.
    if not amount_complete and 'amount' in frame:frame = frame.drop(columns=['amount'])
    frame.attrs.update(source='腾讯公开历史日K',adjust=adjust,
                       volume_unit='shares',amount_unit='CNY',max_source_rows=641)
    return frame


def tencent_history(code, asset_type, begin, end=None, *, url=_TX_URL):
    """One bounded HTTPS call; Tencent caps a response at ~640 daily bars.

    It replaces, rather than appends to, another provider's adjusted history.
    Completion/calendar checks remain with callers; today's intraday candle is
    not automatically certified complete merely because it exists here.
    """
    import requests
    today = datetime.now(_CST).date()
    start = pd.to_datetime(begin,format='%Y%m%d',errors='raise').date()
    finish = pd.to_datetime(end,format='%Y%m%d',errors='raise').date() if end else today
    finish = min(finish,today)
    if start > finish:raise ValueError('历史日线开始日期不能晚于结束日期')
    symbol = _tx_symbol(code,asset_type)
    adjust = 'qfq' if asset_type == 'stock' else ''
    # Tencent's explicit end boundary is exclusive and can omit the current
    # closing candle. An empty endpoint gets its latest series; filter locally.
    boundary = '' if finish == today else (finish+timedelta(days=1)).isoformat()
    response = requests.get(url,params={'param':f'{symbol},day,,{boundary},640,{adjust}'},timeout=(3,5))
    response.raise_for_status()
    if len(response.content) > 2_000_000:raise ValueError('腾讯历史行情响应超过限额')
    return _tx_frame(response.json(),symbol,adjust=adjust,begin=start,end=finish,today=today)


def _norm(df):
    if df is None or df.empty:raise ValueError('上游历史行情为空')
    if 'date' not in df and df.index.name=='date':df=df.reset_index()
    df=df.rename(columns={'日期':'date','开盘':'open','收盘':'close','最高':'high','最低':'low','成交量':'volume','成交额':'amount'}).copy()
    need={'date','open','close','high','low','volume'}
    if not need.issubset(df.columns):raise ValueError('数据源缺少真实OHLCV字段，暂停分析')
    df['date']=pd.to_datetime(df['date'],errors='coerce')
    for x in ('open','close','high','low','volume'):df[x]=pd.to_numeric(df[x],errors='coerce')
    if 'amount' in df:df['amount']=pd.to_numeric(df['amount'],errors='coerce')
    df=df.dropna(subset=list(need)).sort_values('date')
    if df['date'].duplicated().any():raise ValueError('数据源包含重复交易日期，暂停分析')
    if (df[['open','close','high','low']] <= 0).any().any() or (df['volume'] < 0).any():
        raise ValueError('数据源包含非正价格或负成交量，暂停分析')
    return df.reset_index(drop=True)


def _filter_date_range(df, begin, end):
    start = pd.to_datetime(begin, format='%Y%m%d', errors='raise')
    finish = pd.to_datetime(end, format='%Y%m%d', errors='raise')
    out = df[(df['date'] >= start) & (df['date'] <= finish)].reset_index(drop=True)
    if out.empty:
        raise ValueError('备用历史行情在请求日期内为空')
    return out


def _sina_history(code, asset_type, begin, end):
    import akshare as ak
    symbol = _tx_symbol(code, asset_type)
    if asset_type == 'stock':
        raw = ak.stock_zh_a_daily(symbol=symbol, start_date=begin, end_date=end, adjust='qfq')
        df = _filter_date_range(_norm(raw), begin, end)
        df.attrs.update(source='新浪前复权日K', adjust='qfq')
        return df
    if asset_type == 'etf':
        raw = ak.fund_etf_hist_sina(symbol=symbol)
        df = _filter_date_range(_norm(raw), begin, end)
        df.attrs.update(source='新浪ETF日K', adjust='')
        return df
    if asset_type == 'index':
        raw = ak.stock_zh_index_daily(symbol=symbol)
        df = _filter_date_range(_norm(raw), begin, end)
        df.attrs.update(source='新浪指数日K', adjust='')
        return df
    raise ValueError('新浪备用源不支持该证券类型')


def _attach_failover_attrs(df, meta):
    df.attrs['provider'] = meta['provider']
    df.attrs['degraded'] = meta['degraded']
    df.attrs['failover_attempts'] = len(meta['attempts'])
    if not df.attrs.get('source'):
        df.attrs['source'] = meta['label']
    return df


def history_by_asset(code:str,asset_type:str,begin:str,end:str|None=None):
    from data_source_failover import HISTORY_FAILOVER
    end=end or datetime.now(_CST).strftime('%Y%m%d')
    if asset_type in ('stock','etf'):
        def _eastmoney():
            if asset_type=='stock':
                from app import eastmoney_stock_history
                df = _norm(eastmoney_stock_history(code,begin,end))
                df.attrs.setdefault('source', '东方财富日K')
                return df
            import akshare as ak
            df = _norm(ak.fund_etf_hist_em(symbol=code,period='daily',start_date=begin,end_date=end,adjust=''))
            df.attrs.setdefault('source', '东方财富ETF日K')
            return df
        providers = [
            ('tencent_primary', '腾讯主源日K', lambda: tencent_history(code, asset_type, begin, end)),
            (f'eastmoney_{asset_type}', f'东方财富{asset_type}日K', _eastmoney),
            ('tencent_backup', '腾讯备用网关日K', lambda: tencent_history(code, asset_type, begin, end, url=_TX_LEGACY_URL)),
            (f'sina_{asset_type}', f'新浪{asset_type}日K', lambda: _sina_history(code, asset_type, begin, end)),
        ]
        df, meta = HISTORY_FAILOVER.execute(providers, context=f'{asset_type}:{code}')
        return _attach_failover_attrs(df, meta)
    if asset_type=='convertible':
        import akshare as ak
        prefix='sh' if code.startswith('11') else 'sz'
        def _conv():
            df=_norm(ak.bond_zh_hs_cov_daily(symbol=prefix+code))
            out = _filter_date_range(df, begin, end)
            out.attrs.setdefault('source', '新浪可转债日K')
            return out
        df, meta = HISTORY_FAILOVER.execute([('sina_convertible', '新浪可转债日K', _conv)], context=f'convertible:{code}')
        return _attach_failover_attrs(df, meta)
    raise ValueError('未知证券类型，不能请求股票历史行情作为替代')


def benchmark_history(begin, end=None):
    """Real unadjusted CSI300 daily candles with 4-tier failover, never a stock with the same code."""
    from data_source_failover import HISTORY_FAILOVER
    end_str = end or datetime.now(_CST).strftime('%Y%m%d')
    def _em_index():
        import akshare as ak
        df = _norm(ak.index_zh_a_hist(symbol='000300',period='daily',start_date=begin,end_date=end_str))
        df.attrs.setdefault('source', '东方财富沪深300日K')
        return df
    providers = [
        ('tencent_primary', '腾讯主源沪深300日K', lambda: tencent_history('000300', 'index', begin, end)),
        ('eastmoney_index', '东方财富沪深300日K', _em_index),
        ('tencent_backup', '腾讯备用沪深300日K', lambda: tencent_history('000300', 'index', begin, end, url=_TX_LEGACY_URL)),
        ('sina_index', '新浪沪深300日K', lambda: _sina_history('000300', 'index', begin, end_str)),
    ]
    df, meta = HISTORY_FAILOVER.execute(providers, context='index:000300')
    return _attach_failover_attrs(df, meta)
