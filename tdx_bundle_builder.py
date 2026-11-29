"""Build a verified raw-price V1 backtest bundle from local Tongdaxin .day and .lc1 files.

No network access or account mutations. All output bundles are validated with
v1_backtest_data.validate_bundle before saving and include per-file SHA-256 input_digests.
"""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import struct

from strategy_v1 import asset_type_for
from v1_backtest_data import MINUTE_ENDS, validate_bundle

_DAY_STRUCT = struct.Struct('<IIIIIfII')
_LC1_STRUCT = struct.Struct('<HHfffffII')
_MINUTE_SET = frozenset(MINUTE_ENDS)


def market_prefix(code: str, *, is_index: bool = False) -> str:
    code = str(code).zfill(6)
    if is_index:
        return 'sz' if code.startswith('39') else 'sh'
    return 'sh' if code.startswith(('5', '6', '9')) else 'sz'


def _sha256_file(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def parse_tdx_day(path: Path, *, price_divisor: float = 100.0, require_amount: bool = True) -> list[dict]:
    """Parse a local Tongdaxin .day binary file (32 bytes per bar) into raw daily records."""
    raw = Path(path).read_bytes()
    if len(raw) % _DAY_STRUCT.size != 0:
        raise ValueError(f'{path.name} 文件长度不是 32 字节整数倍')
    rows = []
    divisor = Decimal(str(price_divisor))
    for offset in range(0, len(raw), _DAY_STRUCT.size):
        day_int, o, h, l, c, amount, volume, _ = _DAY_STRUCT.unpack_from(raw, offset)
        year, rem = divmod(day_int, 10000)
        month, day = divmod(rem, 100)
        try:
            iso = date(year, month, day).isoformat()
        except ValueError:
            continue
        prices = [float(Decimal(v) / divisor) for v in (o, h, l, c)]
        if any(v <= 0 or not isfinite(v) for v in prices) or volume <= 0:
            continue
        opened, high, low, close = prices
        if not (low <= min(opened, close) <= max(opened, close) <= high):
            continue
        row = {'date': iso, 'open': opened, 'high': high, 'low': low, 'close': close, 'volume': int(volume)}
        if require_amount:
            if not isfinite(amount) or amount <= 0:
                continue
            row['amount'] = round(float(amount), 2)
        elif isfinite(amount) and amount > 0:
            row['amount'] = round(float(amount), 2)
        rows.append(row)
    rows.sort(key=lambda item: item['date'])
    deduped = {}
    for row in rows:
        deduped[row['date']] = row
    return [deduped[k] for k in sorted(deduped)]


def parse_tdx_lc1(path: Path, *, tick_decimals: int = 2) -> dict[str, list[dict]]:
    """Parse a local Tongdaxin .lc1 binary file (32 bytes per 1-minute bar) grouped by ISO date."""
    raw = Path(path).read_bytes()
    if len(raw) % _LC1_STRUCT.size != 0:
        raise ValueError(f'{path.name} 文件长度不是 32 字节整数倍')
    by_day: dict[str, dict[str, dict]] = {}
    for offset in range(0, len(raw), _LC1_STRUCT.size):
        raw_date, minute_of_day, o, h, l, c, amount, volume, _ = _LC1_STRUCT.unpack_from(raw, offset)
        year = raw_date // 2048 + 2004
        month = (raw_date % 2048) // 100
        day = (raw_date % 2048) % 100
        try:
            iso = date(year, month, day).isoformat()
        except ValueError:
            continue
        label = f'{minute_of_day // 60:02d}:{minute_of_day % 60:02d}'
        if label not in _MINUTE_SET:
            continue
        prices = [round(float(v), tick_decimals) for v in (o, h, l, c)]
        if any(v <= 0 or not isfinite(v) for v in prices) or volume < 0:
            continue
        opened, high, low, close = prices
        if not (low <= min(opened, close) <= max(opened, close) <= high):
            continue
        bar = {'time': label, 'open': opened, 'high': high, 'low': low, 'close': close, 'volume': int(volume)}
        if isfinite(amount) and amount >= 0:
            bar['amount'] = round(float(amount), 2)
        by_day.setdefault(iso, {})[label] = bar
    return {day: [bars[t] for t in sorted(bars)] for day, bars in sorted(by_day.items())}


def _price_limits(previous_close: float, kind: str, *, limit_pct: float = 10.0) -> tuple[float, float]:
    tick = Decimal('0.001') if kind == 'etf' else Decimal('0.01')
    base = Decimal(str(previous_close))
    ratio = Decimal(str(limit_pct)) / Decimal('100')
    lower = float(((base * (Decimal('1') - ratio)) / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick)
    upper = float(((base * (Decimal('1') + ratio)) / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick)
    return lower, upper


def _find_tdx_file(tdx_dir: Path, prefix: str, code: str, kind: str) -> Path | None:
    ext = '.day' if kind == 'day' else '.lc1'
    sub = 'lday' if kind == 'day' else 'minline'
    candidates = [
        tdx_dir / 'vipdoc' / prefix / sub / f'{prefix}{code}{ext}',
        tdx_dir / prefix / sub / f'{prefix}{code}{ext}',
        tdx_dir / f'{prefix}{code}{ext}',
    ]
    return next((p for p in candidates if p.is_file()), None)


def build_bundle_from_tdx(
    tdx_dir: Path,
    codes: list[str],
    *,
    benchmark_code: str = '000300',
    reviews: dict | None = None,
    etf_price_divisor: float = 100.0,
    corporate_action_clear_dates: dict[str, set[str]] | None = None,
    assume_corporate_action_clear: bool = False,
    source: str = '本地通达信未复权历史行情',
) -> dict:
    """Assemble and validate a V1 raw-price replay bundle from local Tongdaxin files."""
    tdx_dir = Path(tdx_dir)
    bench_prefix = market_prefix(benchmark_code, is_index=True)
    bench_path = _find_tdx_file(tdx_dir, bench_prefix, benchmark_code.zfill(6), 'day')
    if bench_path is None:
        raise FileNotFoundError(f'未找到沪深300基准日线文件：{bench_prefix}{benchmark_code.zfill(6)}.day')
    digests = {f'benchmark/{bench_path.name}': _sha256_file(bench_path)}
    benchmark = parse_tdx_day(bench_path, price_divisor=100.0, require_amount=False)
    calendar = [row['date'] for row in benchmark if date.fromisoformat(row['date']).weekday() < 5]
    cal_set = frozenset(calendar)
    benchmark = [row for row in benchmark if row['date'] in cal_set]

    securities = {}
    reviews_map = reviews or {}
    clear_map = corporate_action_clear_dates or {}
    for raw_code in codes:
        code = str(raw_code).zfill(6)
        kind = asset_type_for(code)
        prefix = market_prefix(code)
        day_path = _find_tdx_file(tdx_dir, prefix, code, 'day')
        if day_path is None:
            raise FileNotFoundError(f'未找到 {code} 日线文件：{prefix}{code}.day')
        digests[f'{code}/{day_path.name}'] = _sha256_file(day_path)
        divisor = etf_price_divisor if kind == 'etf' else 100.0
        daily = [row for row in parse_tdx_day(day_path, price_divisor=divisor, require_amount=True)
                 if row['date'] in cal_set]
        lc1_path = _find_tdx_file(tdx_dir, prefix, code, 'lc1')
        minute_map = {}
        if lc1_path is not None:
            digests[f'{code}/{lc1_path.name}'] = _sha256_file(lc1_path)
            minute_map = parse_tdx_lc1(lc1_path, tick_decimals=3 if kind == 'etf' else 2)

        prev_close_by_day = {}
        for idx in range(1, len(daily)):
            prev_close_by_day[daily[idx]['date']] = daily[idx - 1]['close']

        limit_pct = 20.0 if code.startswith(('30', '68', '588')) else 10.0
        sessions = {}
        daily_by_day = {row['date']: row for row in daily}
        for day, bars in minute_map.items():
            if day not in cal_set or day not in prev_close_by_day or not bars:
                continue
            lower, upper = _price_limits(prev_close_by_day[day], kind, limit_pct=limit_pct)
            opened = daily_by_day[day]['open'] if day in daily_by_day else bars[0]['open']
            # Only include sessions whose raw prices stay within computed unadjusted price limits.
            if not (lower <= opened <= upper):
                continue
            if any(b['low'] < lower or b['high'] > upper for b in bars):
                continue
            ca_clear = assume_corporate_action_clear or (day in clear_map.get(code, set()))
            sessions[day] = {
                'status': 'open',
                'open': opened,
                'upper_limit': upper,
                'lower_limit': lower,
                'corporate_action_clear': bool(ca_clear),
                'minutes': bars,
            }
        sec_reviews = {day: rv for day, rv in (reviews_map.get(code) or {}).items() if day in cal_set}
        securities[code] = {'type': kind, 'daily': daily, 'sessions': sessions, 'reviews': sec_reviews}

    bundle = {
        'version': 1,
        'demo': False,
        'price_basis': 'raw',
        'source': source,
        'calendar_source': f'通达信基准日线({bench_prefix}{benchmark_code.zfill(6)}.day)',
        'input_digests': digests,
        'calendar': calendar,
        'benchmark': benchmark,
        'securities': securities,
    }
    return validate_bundle(bundle)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tdx-dir', type=Path, required=True, help='通达信根目录或包含 vipdoc/ 数据的目录')
    parser.add_argument('--codes', nargs='+', required=True, help='6 位股票或股票 ETF 代码列表')
    parser.add_argument('--benchmark', default='000300', help='基准指数代码，默认 000300（沪深300）')
    parser.add_argument('--reviews', type=Path, help='可选：已归档的时点复核证据 JSON（按代码->日期映射）')
    parser.add_argument('--etf-price-divisor', type=float, default=100.0, help='ETF 日线价格除数（默认 100，若为千分之一元填 1000）')
    parser.add_argument('--assume-ca-clear', action='store_true', help='仅当你已离线核实样本期无未处理除权时启用')
    parser.add_argument('--output', type=Path, required=True, help='输出数据包 JSON 路径')
    args = parser.parse_args()

    reviews = json.loads(args.reviews.read_text(encoding='utf-8')) if args.reviews else None
    bundle = build_bundle_from_tdx(
        args.tdx_dir, args.codes, benchmark_code=args.benchmark,
        reviews=reviews, etf_price_divisor=args.etf_price_divisor,
        assume_corporate_action_clear=args.assume_ca_clear,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print(json.dumps({
        'output': str(args.output),
        'calendar_days': len(bundle['calendar']),
        'securities': {code: {'daily': len(sec['daily']), 'sessions': len(sec['sessions'])}
                       for code, sec in bundle['securities'].items()},
        'input_files': len(bundle['input_digests']),
    }, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
