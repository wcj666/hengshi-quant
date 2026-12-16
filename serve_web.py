"""LaunchAgent-safe loopback-only WSGI server for the local trading dashboard.

No broker connection; this is a research dashboard, not an exchange-real-time service.
"""
from __future__ import annotations
from waitress import serve
from web_dashboard import ROOT, create_app
from market_activity import MarketActivity, start_market_activity_worker
from market_context import start_vix_monitor_worker
from market_maxims import MarketMaxims
from maxim_notifications import start_notification_worker
from paper_runtime import start_quote_worker
from paper_contest import DEFAULT_STORE
from paper_short_term import start_short_term_worker

if __name__ == '__main__':
    print('Local research dashboard at http://127.0.0.1:8765/ (127.0.0.1 only)', flush=True)
    maxims = MarketMaxims()
    activity = MarketActivity(ROOT / 'output')
    app = create_app(market_maxim_service=maxims, market_activity_service=activity)
    stop = start_quote_worker(DEFAULT_STORE)
    stop_short_term = start_short_term_worker(ROOT / 'output', ROOT / 'config.json')
    stop_maxims = start_notification_worker(ROOT, maxims)
    stop_activity = start_market_activity_worker(activity, ROOT / 'config.json')
    stop_vix = start_vix_monitor_worker(ROOT / 'output', ROOT / 'config.json')
    try:
        serve(app, host='127.0.0.1', port=8765, threads=12, connection_limit=100)
    finally:
        stop_vix.set()
        stop_activity.set()
        stop_maxims.set()
        stop_short_term.set()
        stop.set()
