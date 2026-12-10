"""Offline checks for A-share auction and US/Japan/Korea temporal integrity."""
from __future__ import annotations
import datetime as dt
import pandas as pd
from zoneinfo import ZoneInfo
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
from market_context import (
    classify_vix_regime, current_auction_phase, dispatch_vix_alert,
    evaluate_vix_alert, load_active_vix_alert, parse_auction,
    parse_cboe_vix_csv, parse_global, parse_yahoo_vix, match_index,
)
from intraday_monitor import single_cycle
from portfolio_test_fixture import account_fixture

CST=ZoneInfo('Asia/Shanghai')

# Sunday/weekday and auction timing boundaries
for h,m,expected in [(9,14,'closed'),(9,15,'cancellable'),(9,19,'cancellable'),(9,20,'locked'),(9,24,'locked'),(9,25,'confirmation'),(9,29,'confirmation'),(9,30,'closed')]:
    assert current_auction_phase(dt.datetime(2026,11,9,h,m,tzinfo=CST))==expected,(h,m)
assert current_auction_phase(dt.datetime(2026,11,8,9,20,tzinfo=CST))=='closed'

now=dt.datetime(2026,11,9,9,24,tzinfo=CST)
bars=pd.DataFrame([{'时间':'2026-11-06 09:22:00','收盘':100},
 {'时间':'2026-11-09 09:21:00','收盘':24.1},
 {'时间':'2026-11-09 09:23:00','收盘':24.2},
 {'时间':'2026-11-09 09:26:00','收盘':24.3}])
res=parse_auction(bars,'600406','国电南瑞',now)
assert res['price']==24.2 and res['usable'] and res['indicative_change_pct'] is None
assert res['auction_volume_lots'] is None and not res['matching_volume_verified']
res=parse_auction(bars,'600406','国电南瑞',dt.datetime(2026,11,9,9,27,tzinfo=CST))
assert res['price']==24.3 and '非交易所认证' in res['quality']
res=parse_auction(bars,'600406','国电南瑞',dt.datetime(2026,11,10,9,24,tzinfo=CST))
assert res['price'] is None and not res['usable']  # reject prior-day quote

# Beijing 9:24 Mon is Sunday evening New York: latest completed cash session is Friday.
global_frame=pd.DataFrame([
 {'名称':'标普500指数','代码':'SPX','最新价':6000,'涨跌幅':1.2,'最新行情时间':'2026-11-06 16:01:00'},
 {'名称':'日经225','代码':'N225','最新价':40000,'涨跌幅':-1.0,'最新行情时间':'2026-11-09 10:22:00'},
 {'名称':'韩国综合指数','代码':'KOSPI','最新价':3000,'涨跌幅':0.7,'最新行情时间':'2026-11-09 10:21:00'},
 {'名称':'纳斯达克指数','代码':'IXIC','最新价':22000,'涨跌幅':1.5,'最新行情时间':'2026-10-01 16:00:00'},
])
vals={x['key']:x for x in parse_global(global_frame,now)}
assert vals['SP500']['usable'] and vals['SP500']['source_time'].startswith('2026-11-06')
assert vals['NIKKEI']['usable'] and vals['KOSPI']['usable']
assert not vals['NASDAQ']['usable']
assert vals['TOPIX']['price'] is None
assert match_index('纳斯达克100指数','NDX') is None
assert match_index('韩国KOSPI200','KOSPI200') is None

# No stale prior-day auction data can trigger risk alarms in demonstration mode.
with patch('intraday_monitor.load_config',side_effect=lambda _: account_fixture()), patch('intraday_monitor.store_json'):
    state=single_cycle(mode='demo',interval=180)
assert state['mode']=='demo' and not state.get('notifications_attempted')

# VIX parser & water-level classification checks (Yahoo + CBOE failover)
assert classify_vix_regime(15.2)['level']=='calm'
assert classify_vix_regime(20.5)['level']=='elevated'
assert classify_vix_regime(26.1)['level']=='caution'
assert classify_vix_regime(30.4)['level']=='panic'
assert classify_vix_regime(36.8)['level']=='extreme'
vix_yahoo=parse_yahoo_vix({
    'chart':{'result':[{
        'meta':{'regularMarketPrice':31.2,'regularMarketTime':1796332501},
        'timestamp':[1796159700,1796246100,1796332501],
        'indicators':{'quote':[{'open':[20.0,27.0,29.5],'high':[22.0,30.5,36.2],'low':[19.0,26.0,29.0],'close':[21.0,28.5,31.2]}]}
    }]}
}, now)
assert vix_yahoo['usable'] and vix_yahoo['price']==31.2 and vix_yahoo['prev_close']==28.5
assert vix_yahoo['high_30d']==36.2 and vix_yahoo['days_over_28']==2 and vix_yahoo['days_over_35']==1
assert vix_yahoo['regime']['level']=='panic'
vix_cboe=parse_cboe_vix_csv("DATE,OPEN,HIGH,LOW,CLOSE\n12/02/2026,19.86,19.93,18.19,18.38\n12/03/2026,18.61,21.87,18.06,18.46\n", now)
assert vix_cboe['usable'] and vix_cboe['price']==18.46 and vix_cboe['prev_close']==18.38 and vix_cboe['regime']['level']=='elevated'

# VIX >= 28 / 30 / 35 3-channel alert (bottom popup + Mac desktop + WeChat queue) & dedup/escalation
alert_now=dt.datetime(2026,12,4,23,15,tzinfo=CST)  # US Friday 10:15 AM
src_fresh='2026-12-04T10:14:00-05:00'
assert evaluate_vix_alert({'usable':True,'price':27.9,'source_time':src_fresh}, now=alert_now) is None
assert evaluate_vix_alert({'usable':True,'price':30.5,'source_time':'2026-12-01T16:00:00-05:00'}, now=alert_now) is None
with TemporaryDirectory() as tmp:
    out=Path(tmp)
    (out/'wechat_notification_queue').mkdir()
    desktop_calls=[]
    fake_desktop=lambda t,s,b,sound=False: (desktop_calls.append((t,s,sound)) or True)
    v28={'usable':True,'price':28.6,'pct':12.5,'day_high':28.9,'day_low':25.1,'source':'Yahoo','source_time':src_fresh,'regime':classify_vix_regime(28.6)}
    res1=dispatch_vix_alert(out, v28, cfg={'execution_preferences':{'native_sound':True}}, now=alert_now, send_desktop=fake_desktop)
    assert res1['tier']==28 and res1['wechat_enqueued'] is True and res1['desktop_submitted'] is True
    assert load_active_vix_alert(out, now=alert_now)['id']=='vix-2026-12-04-28'
    # Duplicate at same tier must NOT re-send WeChat or desktop
    res2=dispatch_vix_alert(out, v28, cfg={}, now=alert_now+dt.timedelta(minutes=5), send_desktop=fake_desktop)
    assert res2['wechat_enqueued'] is False and res2['desktop_submitted'] is False
    # Escalating to >= 30 triggers new tier alert on all 3 channels
    v30={**v28,'price':30.4,'regime':classify_vix_regime(30.4)}
    res3=dispatch_vix_alert(out, v30, cfg={}, now=alert_now+dt.timedelta(minutes=10), send_desktop=fake_desktop)
    assert res3['tier']==30 and res3['wechat_enqueued'] is True and res3['desktop_submitted'] is True
    assert load_active_vix_alert(out, now=alert_now+dt.timedelta(minutes=10))['id']=='vix-2026-12-04-30'
    assert len(list((out/'wechat_notification_queue').glob('*.json')))==2
    assert len(desktop_calls)==2

print('PASS: auction schedule, date/stale exclusion, global timezone, missing indices, demo safety, VIX 3-channel alerts')
