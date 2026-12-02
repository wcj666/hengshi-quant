"""Multi-source market data failover and circuit-breaker registry.

Inspired by daily_stock_analysis multi-source degradation:
- Tries providers in strict priority order.
- Opens a short cooldown circuit breaker after consecutive failures so batch
  scans do not stall repeatedly on a rate-limited or unreachable upstream.
- Supports half-open probing when cooldown expires or all providers are open.
- Records transparent provenance, latency, and failover traces without
  fabricating or blending incompatible data sources.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime
import threading
import time
from zoneinfo import ZoneInfo

CST = ZoneInfo('Asia/Shanghai')


class SourceFailoverRegistry:
    """Thread-safe priority failover coordinator with per-provider circuit breakers."""

    def __init__(self, *, failure_threshold=3, cooldown_seconds=120.0, max_events=40):
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self._lock = threading.RLock()
        self._stats = {}
        self._events = deque(maxlen=max_events)

    def _entry(self, name):
        item = self._stats.get(name)
        if item is None:
            item = {
                'name': name,
                'success_count': 0,
                'failure_count': 0,
                'consecutive_failures': 0,
                'circuit_open_until': 0.0,
                'last_error': None,
                'last_ok_at': None,
                'last_fail_at': None,
                'last_latency_ms': None,
            }
            self._stats[name] = item
        return item

    def reset(self):
        with self._lock:
            self._stats.clear()
            self._events.clear()

    def is_circuit_open(self, name, now_mono=None):
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            item = self._stats.get(name)
            return bool(item and item['circuit_open_until'] > now_m)

    def record_success(self, name, latency_ms, *, now_dt=None):
        stamp = (now_dt or datetime.now(CST)).isoformat(timespec='seconds')
        with self._lock:
            item = self._entry(name)
            item['success_count'] += 1
            item['consecutive_failures'] = 0
            item['circuit_open_until'] = 0.0
            item['last_error'] = None
            item['last_ok_at'] = stamp
            item['last_latency_ms'] = round(float(latency_ms), 1)

    def record_failure(self, name, error_text, latency_ms, *, now_mono=None, now_dt=None):
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        stamp = (now_dt or datetime.now(CST)).isoformat(timespec='seconds')
        with self._lock:
            item = self._entry(name)
            item['failure_count'] += 1
            item['consecutive_failures'] += 1
            item['last_error'] = str(error_text)[:180]
            item['last_fail_at'] = stamp
            item['last_latency_ms'] = round(float(latency_ms), 1)
            opened = False
            if item['consecutive_failures'] >= self.failure_threshold:
                item['circuit_open_until'] = now_m + self.cooldown_seconds
                opened = True
            return opened

    def execute(self, providers, *, context='', now_mono=None):
        """Run [(name, label, callable), ...] in priority order with circuit breaking.

        Returns (result, meta_dict) where meta_dict carries:
          provider, label, degraded, attempts, skipped
        Raises RuntimeError summarizing all failed providers if none succeed.
        """
        if not providers:
            raise ValueError('未配置可用行情数据源')
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        active = []
        skipped = []
        with self._lock:
            for item in providers:
                name = item[0]
                entry = self._entry(name)
                if entry['circuit_open_until'] > now_m:
                    skipped.append((entry['circuit_open_until'], item))
                else:
                    active.append(item)
        # Half-open safety valve: if every provider is currently cooled down,
        # probe the ones whose cooldown expires soonest rather than failing blind.
        ordered = active + [item for _, item in sorted(skipped, key=lambda x: x[0])]
        skipped_names = [item[0] for _, item in skipped] if active else []
        attempts = []
        primary_name = providers[0][0]
        last_exc = None

        for name, label, fn in ordered:
            started = time.monotonic()
            try:
                value = fn()
                elapsed = (time.monotonic() - started) * 1000.0
                self.record_success(name, elapsed)
                attempts.append({'name': name, 'label': label, 'ok': True, 'latency_ms': round(elapsed, 1)})
                degraded = name != primary_name
                if degraded:
                    with self._lock:
                        self._events.append({
                            'at': datetime.now(CST).isoformat(timespec='seconds'),
                            'context': context,
                            'from': primary_name,
                            'to': name,
                            'label': label,
                            'failed': [a['name'] for a in attempts if not a['ok']] + skipped_names,
                        })
                return value, {
                    'provider': name,
                    'label': label,
                    'degraded': degraded,
                    'attempts': attempts,
                    'skipped': skipped_names,
                }
            except Exception as exc:
                elapsed = (time.monotonic() - started) * 1000.0
                last_exc = exc
                opened = self.record_failure(name, f'{type(exc).__name__}: {exc}', elapsed, now_mono=now_m)
                attempts.append({
                    'name': name,
                    'label': label,
                    'ok': False,
                    'error': f'{type(exc).__name__}: {exc}'[:160],
                    'circuit_opened': opened,
                    'latency_ms': round(elapsed, 1),
                })

        summary = '；'.join(f"{a['label']}失败({a.get('error', 'unknown')})" for a in attempts)
        raise RuntimeError(f'全部行情数据源不可用（{context or "历史日线"}）：{summary}') from last_exc

    def health_snapshot(self, now_mono=None):
        now_m = time.monotonic() if now_mono is None else float(now_mono)
        with self._lock:
            providers = []
            for name, item in sorted(self._stats.items()):
                total = item['success_count'] + item['failure_count']
                cooldown_left = max(0.0, item['circuit_open_until'] - now_m)
                providers.append({
                    'name': name,
                    'status': 'circuit_open' if cooldown_left > 0 else ('degraded' if item['consecutive_failures'] > 0 else 'healthy'),
                    'success_count': item['success_count'],
                    'failure_count': item['failure_count'],
                    'success_rate_pct': round(item['success_count'] / total * 100.0, 1) if total else None,
                    'consecutive_failures': item['consecutive_failures'],
                    'cooldown_remaining_seconds': round(cooldown_left, 1),
                    'last_latency_ms': item['last_latency_ms'],
                    'last_ok_at': item['last_ok_at'],
                    'last_fail_at': item['last_fail_at'],
                    'last_error': item['last_error'],
                })
            return {
                'failure_threshold': self.failure_threshold,
                'cooldown_seconds': self.cooldown_seconds,
                'providers': providers,
                'recent_failovers': list(self._events)[-15:],
            }


HISTORY_FAILOVER = SourceFailoverRegistry(failure_threshold=3, cooldown_seconds=120.0)
