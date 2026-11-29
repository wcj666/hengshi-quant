"""Evaluate the user's daily maxims from completed A-share candles."""
from dataclasses import dataclass
from datetime import date
from math import isfinite
from statistics import mean


DAILY_CONDITIONS = {
    7: '高开、收长阴且收在全天振幅中线下。指数高开≥0.3%、阴线实体≥1%；个股和ETF分别为1%、3%。',
    8: '低开后翻红收阳、转涨且放量。指数低开≥0.3%、成交额较前一日增≥5%；个股和ETF分别为1%、成交量增≥20%。',
    9: '连续三日收阳且收盘价连涨，或连续两日涨幅均达指数1.5%、个股及ETF 4%。',
    10: '连续五个交易日收盘价下跌。',
    11: '此前五日上涨至少指数1.5%、个股及ETF 4%，随后三日最高价均未越过前五日高点。',
    12: '连续三日收盘价上涨或下跌。',
    13: '前面连续三根小阳且收盘价依次走高，今天出现大阳。指数小阳≤0.6%、大阳≥1%；个股和ETF分别为2%、3%。',
    14: '上一交易日涨跌绝对幅度达到指数1.5%、个股及ETF 4%。',
    15: '收盘价、5日、10日、20日均线依次排列，区分上行和下行。',
    16: '收盘位于近20日区间上20%且量能≥前5日均值1.3倍，或位于下20%且量能≤均值0.75倍。',
    17: '指数成交额较上一交易日增加≥5%而涨跌幅在−0.30%至+0.50%；个股和ETF成交量增加≥25%而涨跌幅在±1%内。缩量企稳需前面三日连跌、当天收盘近乎持平且量能减少≥20%。',
    18: '创前20日价格新高、当日量能为期间极值且≥前5日均值1.5倍，或量能低于前20日最小值且≤前5日均值0.65倍。',
    19: '盘中最高价处于前20日区间上20%，上影至少为实体两倍且占全日振幅55%以上。指数上影≥昨收0.5%，个股和ETF≥1.5%。',
    20: '盘中新高超过前20日最高价，当日量能≤前5日均值0.8倍。',
    21: '收盘跌破此前10日最低价且量能≥前5日均值1.3倍；或昨日已放量破位、今天缩量反弹但收盘未收复支撑。',
    22: '以MA20作线，开盘与收盘均在线上且收阴，或均在线下且收阳。',
    23: '五日收盘区间幅度不超过指数1.5%、个股及ETF 4%；或上行排列中三日回撤达到该幅度。三日涨幅达到指数3%、个股及ETF 9%，或单日大涨伴随量能达到前5日均值1.5倍时提醒过热。',
    25: '单根阳线实体或连续两根阴线实体达到指数1%、个股及ETF 3%。',
    27: '以昨日MA20为参考，昨日均线与收盘顺序为上行或下行结构。今天回踩或上探至距参考线指数0.5%、个股及ETF 1.5%以内，收盘回到原侧。',
    30: '仅看指数。收盘位于上行MA20之上且近5日至少3日上涨，或位于下行MA20之下且近5日至少3日下跌。',
}


@dataclass(frozen=True)
class Candle:
    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    amount: float | None


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and value > 0 else None


def _candles(rows):
    candles = []
    for row in rows:
        try:
            day = date.fromisoformat(str(row['date'])[:10])
            opened, high, low, close = [_number(row[key]) for key in ('open', 'high', 'low', 'close')]
            valid_prices = None not in (opened, high, low, close) and low <= min(opened, close) <= max(opened, close) <= high
            if not valid_prices or (candles and day <= candles[-1].day):
                return []
            candles.append(Candle(day, opened, high, low, close,
                                  _number(row.get('volume')), _number(row.get('amount'))))
        except (KeyError, TypeError, ValueError):
            return []
    return candles


def _pct(value, base):
    return (value / base - 1) * 100


def _mean(values, length):
    return mean(values[-length:]) if len(values) >= length else None


def _activity(candles, index):
    """Keep units consistent: RMB turnover for indexes, traded shares otherwise."""
    field = 'amount' if index else 'volume'
    return [getattr(bar, field) for bar in candles]


def _ratio(values, offset=-1, prior=1):
    pos = len(values) + offset
    if pos < prior:
        return None
    comparison = values[pos - prior:pos]
    if values[pos] is None or None in comparison:
        return None
    return values[pos] / mean(comparison)


def _trend(closes):
    if len(closes) < 20:
        return 0
    close = closes[-1]
    fast, middle, slow = [_mean(closes, window) for window in (5, 10, 20)]
    if close > fast > middle > slow:
        return 1
    if close < fast < middle < slow:
        return -1
    return 0


def _stall_hit(activity_ratio, change, *, index, label):
    minimum, low, high = (1.05, -0.30, 0.50) if index else (1.25, -1.0, 1.0)
    if activity_ratio is not None and activity_ratio >= minimum and low <= change <= high:
        growth = (activity_ratio - 1) * 100
        return 17, 'risk', f'放量滞涨：{label}较上一交易日增{growth:.2f}%，收盘涨跌{change:+.2f}%。'
    return None


def market_stall(amount, previous_amount, change_pct):
    """Apply rule 17 to matched沪深 aggregate amounts and a reference index return."""
    amount = _number(amount)
    previous_amount = _number(previous_amount)
    try:
        change_pct = float(change_pct)
    except (TypeError, ValueError, OverflowError):
        return None
    if amount is None or previous_amount is None or not isfinite(change_pct):
        return None
    hit = _stall_hit(amount / previous_amount, change_pct, index=True, label='沪深两市成交额')
    if hit:
        return hit[0], hit[1], hit[2].replace('收盘涨跌', '参考指数（沪指）收盘涨跌')
    return None


def _price_hits(candles, *, index, day_activity, volume_ratio, five_ratio):
    last, prior = candles[-1], candles[-2]
    closes = [bar.close for bar in candles]
    returns = [_pct(current, previous) for previous, current in zip(closes, closes[1:])]
    bodies = [_pct(bar.close, bar.open) for bar in candles]
    today = returns[-1]
    gap = _pct(last.open, prior.close)
    body = bodies[-1]
    body_big, gap_big, jump, body_small = (1, 0.3, 1.5, 0.6) if index else (3, 1, 4, 2)
    volume_name = '成交额' if index else '成交量'
    hits = []

    if gap >= gap_big and body <= -body_big and last.close <= (last.high + last.low) / 2:
        hits.append((7, 'risk', f'高开低走收长阴：高开{gap:+.2f}%，阴线实体{body:.2f}%，收于日内振幅中线下。'))
    if (gap <= -gap_big and body > 0 and today > 0 and volume_ratio is not None
            and volume_ratio >= (1.05 if index else 1.20)):
        hits.append((8, 'watch', f'低开高走且放量：开盘{gap:+.2f}%，收盘{today:+.2f}%，{volume_name}较上一交易日增{(volume_ratio-1)*100:.2f}%。'))

    up_three = len(returns) >= 3 and all(value > 0 for value in returns[-3:])
    down_three = len(returns) >= 3 and all(value < 0 for value in returns[-3:])
    if up_three and all(value > 0 for value in bodies[-3:]):
        hits.append((9, 'risk', f'三连阳且收盘连涨，三日累计{_pct(last.close, closes[-4]):+.2f}%。'))
    elif len(returns) >= 2 and all(value >= jump for value in returns[-2:]):
        hits.append((9, 'risk', f'连续两日大涨，涨幅分别为{return_pct(returns[-2:])}。'))
    if len(returns) >= 5 and all(value < 0 for value in returns[-5:]):
        hits.append((10, 'risk', f'连续五日收盘走低，累计{_pct(last.close, closes[-6]):+.2f}%。'))
    if len(candles) >= 9:
        prior_peak = max(bar.high for bar in candles[-8:-3])
        prior_run = _pct(closes[-4], closes[-9])
        if prior_run >= jump and max(bar.high for bar in candles[-3:]) <= prior_peak:
            hits.append((11, 'risk', f'前五日累计上涨{prior_run:.2f}%后，近三日最高价均未越过{prior_peak:.3f}。'))
    if up_three or down_three:
        direction = '上涨' if up_three else '下跌'
        hits.append((12, 'risk', f'连续三日收盘{direction}，累计{_pct(last.close, closes[-4]):+.2f}%。'))
    if (len(returns) >= 4 and body >= body_big and all(0 < value <= body_small for value in bodies[-4:-1])
            and all(value > 0 for value in returns[-4:-1])):
        hits.append((13, 'risk', f'三根小阳后出现大阳，今日日内实体{body:+.2f}%。'))
    if len(returns) >= 2 and abs(returns[-2]) >= jump:
        context = '大涨后' if returns[-2] > 0 else '大跌后'
        hits.append((14, 'risk', f'昨日{context}的次日观察：昨日收盘{returns[-2]:+.2f}%，今日{today:+.2f}%。'))

    trend = _trend(closes)
    if trend:
        name = '上行' if trend > 0 else '下行'
        hits.append((15, 'watch' if trend > 0 else 'risk',
                     f'{name}排列：收盘{last.close:.3f}，MA5/10/20为{"/".join(f"{_mean(closes, n):.3f}" for n in (5, 10, 20))}。'))

    stall = _stall_hit(volume_ratio, today, index=index, label=volume_name)
    if stall:
        hits.append(stall)
    elif (len(returns) >= 4 and all(value < 0 for value in returns[-4:-1])
          and abs(today) <= (0.3 if index else 1) and volume_ratio is not None and volume_ratio <= 0.8):
        hits.append((17, 'watch', f'缩量企稳观察：前面三日连跌，今日收盘{today:+.2f}%，{volume_name}降{(1-volume_ratio)*100:.2f}%。'))

    if len(candles) >= 20:
        high = max(bar.high for bar in candles[-20:])
        low = min(bar.low for bar in candles[-20:])
        if high > low and five_ratio is not None:
            position = (last.close - low) / (high - low)
            if position >= 0.8 and five_ratio >= 1.3:
                hits.append((16, 'risk', f'高位放量：处于近20日高低区间的{position:.0%}位置，{volume_name}是前五日均值的{five_ratio:.2f}倍。'))
            elif position <= 0.2 and five_ratio <= 0.75:
                hits.append((16, 'watch', f'低位缩量：处于近20日高低区间的{position:.0%}位置，{volume_name}是前五日均值的{five_ratio:.2f}倍。'))
    if len(candles) >= 21:
        prior_high = max(bar.high for bar in candles[-21:-1])
        prior_low = min(bar.low for bar in candles[-21:-1])
        new_high = last.high > prior_high
        activities = day_activity[-21:]
        if None not in activities and five_ratio is not None:
            if new_high and five_ratio >= 1.5 and activities[-1] > max(activities[:-1]):
                hits.append((18, 'risk', f'价格与量能同创新高：盘中刷新前20日高点，{volume_name}是前五日均值的{five_ratio:.2f}倍。'))
            elif five_ratio <= 0.65 and activities[-1] < min(activities[:-1]):
                hits.append((18, 'watch', f'出现低量：{volume_name}低于前20日最低值，仅为前五日均值的{five_ratio:.2f}倍。'))
        wick = last.high - max(last.open, last.close)
        if (prior_high > prior_low and last.high >= prior_low + 0.8 * (prior_high - prior_low)
                and last.high > last.low and wick >= 2 * abs(last.close - last.open)
                and wick >= 0.55 * (last.high - last.low)
                and wick / prior.close * 100 >= (0.5 if index else 1.5)):
            hits.append((19, 'risk', f'高位长上影：上影占全天振幅{wick/(last.high-last.low):.0%}，日内高点{last.high:.3f}。'))
        if new_high and five_ratio is not None and five_ratio <= 0.8:
            hits.append((20, 'risk', f'缩量创新高：盘中超过前20日高点{prior_high:.3f}，{volume_name}为前五日均值的{five_ratio:.2f}倍。'))

    if len(candles) >= 11:
        support = min(bar.low for bar in candles[-11:-1])
        if last.close < support and five_ratio is not None and five_ratio >= 1.3:
            hits.append((21, 'risk', f'放量破位：收盘{last.close:.3f}跌破前十日最低{support:.3f}，{volume_name}为前五日均值的{five_ratio:.2f}倍。'))
        elif len(candles) >= 12:
            prior_support = min(bar.low for bar in candles[-12:-2])
            prior_ratio = _ratio(day_activity, -2, 5)
            if (prior.close < prior_support and prior_ratio is not None and prior_ratio >= 1.3
                    and prior.close < last.close < prior_support and volume_ratio is not None and volume_ratio < 1):
                hits.append((21, 'risk', f'破位后缩量反抽：反弹{today:+.2f}%，收盘{last.close:.3f}仍低于原支撑{prior_support:.3f}。'))

    ma20 = _mean(closes, 20)
    if ma20 is not None:
        if min(last.open, last.close) > ma20 and body < 0:
            hits.append((22, 'watch', f'线上阴线：开盘与收盘均高于MA20（{ma20:.3f}），日内收阴{body:.2f}%。'))
        elif max(last.open, last.close) < ma20 and body > 0:
            hits.append((22, 'watch', f'线下阳线：开盘与收盘均低于MA20（{ma20:.3f}），日内收阳{body:+.2f}%。'))

    if len(returns) >= 3:
        change_three = _pct(last.close, closes[-4])
        if change_three >= (3 if index else 9) or (today >= jump and five_ratio is not None and five_ratio >= 1.5):
            hits.append((23, 'risk', f'上涨过快：三日累计{change_three:+.2f}%，今日收盘{today:+.2f}%。'))
        elif _trend(closes[:-3]) > 0 and change_three <= -jump and ma20 is not None and last.close > ma20:
            hits.append((23, 'watch', f'上行结构内回踩：三日累计回撤{abs(change_three):.2f}%，收盘仍在MA20（{ma20:.3f}）之上。'))
        elif len(closes) >= 5:
            five_range = _pct(max(closes[-5:]), min(closes[-5:]))
            if five_range <= jump:
                hits.append((23, 'watch', f'横向整理：近五日收盘区间幅度仅{five_range:.2f}%。'))
    if body >= body_big:
        hits.append((25, 'risk', f'单根大阳：收盘高于开盘{body:.2f}%。'))
    elif all(value <= -body_big for value in bodies[-2:]):
        hits.append((25, 'risk', f'连续两根大阴：日内实体分别为{return_pct(bodies[-2:])}。'))

    prior_trend = _trend(closes[:-1])
    prior_ma20 = _mean(closes[:-1], 20)
    if prior_trend:
        tolerance = 0.5 if index else 1.5
        if prior_trend > 0 and abs(_pct(last.low, prior_ma20)) <= tolerance and last.close > prior_ma20:
            hits.append((27, 'watch', f'强势回踩支撑：最低{last.low:.3f}触及昨日MA20（{prior_ma20:.3f}）附近，收盘重回其上。'))
        elif prior_trend < 0 and abs(_pct(last.high, prior_ma20)) <= tolerance and last.close < prior_ma20:
            hits.append((27, 'risk', f'弱势反弹遇压：最高{last.high:.3f}触及昨日MA20（{prior_ma20:.3f}）附近，收盘仍位于其下。'))
    if index and prior_ma20 is not None:
        up_days = sum(value > 0 for value in returns[-5:])
        down_days = sum(value < 0 for value in returns[-5:])
        if last.close > ma20 > prior_ma20 and up_days >= 3:
            hits.append((30, 'watch', f'当前指数技术结构偏强：站在上行MA20之上，近五日{up_days}日上涨。'))
        elif last.close < ma20 < prior_ma20 and down_days >= 3:
            hits.append((30, 'risk', f'当前指数技术结构偏弱：收在下行MA20之下，近五日{down_days}日下跌。'))
    return hits


def return_pct(values):
    return '、'.join(f'{value:+.2f}%' for value in values)


def daily_hits(bars, *, kind):
    """Return (rule number, severity, observed evidence) for the last candle."""
    if kind not in ('index', 'stock', 'etf'):
        return []
    candles = _candles(bars)
    if len(candles) < 2:
        return []
    index = kind == 'index'
    activity = _activity(candles, index)
    return sorted(_price_hits(candles, index=index, day_activity=activity,
                              volume_ratio=_ratio(activity), five_ratio=_ratio(activity, prior=5)))
