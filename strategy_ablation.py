"""Controlled A/B ablation comparison for V1 risk overlays, signal filters and trailing exits.

Runs each enhancement independently and combined on the exact same bundle, window and costs,
so parameter/rule choices are grounded in objective risk-adjusted metrics rather than guesswork.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from strategy_defaults import initial_v1_rules
from v1_backtest import run_backtest
from v1_backtest_data import demo_bundle, load_bundle


def default_variants(base_rules=None):
    base = {**initial_v1_rules(), **(base_rules or {})}
    return [
        ('baseline_v1', '基准 V1（原规则）', dict(base), ()),
        ('risk_overlays', '+ 控回撤组合（三档市场+回撤降速+60日相关性）', {
            **base,
            'regime_sizing': True,
            'drawdown_scaling': True,
            'correlation_guard': True,
            'max_pair_correlation': 0.75,
            'correlation_action': 'halve',
        }, ()),
        ('signal_quality', '+ 选股质量（收盘≥60%位置+正RS+强度排序）', {
            **base,
            'min_close_position': 0.60,
            'require_positive_rs': True,
            'rank_by_strength': True,
        }, ()),
        ('profit_protection', '+ 浮盈保护（1.2R保本+TP1后2×ATR跟踪止盈）', {
            **base,
            'breakeven_r': 1.2,
            'trailing_mode': 'atr',
            'trailing_atr_mult': 2.0,
        }, ('take_profit_2',)),
        ('combined_v2', '全部叠加（控回撤 + 选股质量 + 浮盈保护）', {
            **base,
            'regime_sizing': True,
            'drawdown_scaling': True,
            'correlation_guard': True,
            'max_pair_correlation': 0.75,
            'correlation_action': 'halve',
            'min_close_position': 0.60,
            'require_positive_rs': True,
            'rank_by_strength': True,
            'breakeven_r': 1.2,
            'trailing_mode': 'atr',
            'trailing_atr_mult': 2.0,
        }, ('take_profit_2',)),
        ('modern_v2_dynamic', '现代 V2 动态版（0.5%净值风险+CPPI+15%波目标+VCP+EMA10跟踪）', {
            **base,
            'sizing_mode': 'percent',
            'per_trade_risk_pct': 0.5,
            'loss_budget_pct': 4.0,
            'pause_drawdown_pct': 2.0,
            'reduce_drawdown_pct': 3.2,
            'cppi_drawdown': True,
            'vol_target_pct': 15.0,
            'regime_sizing': True,
            'correlation_guard': True,
            'max_pair_correlation': 0.75,
            'correlation_action': 'halve',
            'dynamic_fee_reserve': True,
            'pullback_mode': 'vcp',
            'adaptive_stop_cap': True,
            'min_close_position': 0.60,
            'require_positive_rs': True,
            'rank_by_strength': True,
            'breakeven_r': 1.2,
            'trailing_mode': 'ema10',
        }, ('take_profit_2',)),
    ]


def compare_enhancements(bundle, start, end, initial_cash=100000.0, *, costs=None, base_rules=None, variants=None):
    """Run all variants under identical data and costs and compute deltas vs baseline."""
    specs = variants if variants is not None else default_variants(base_rules)
    rows = []
    baseline_ret = None
    baseline_dd = None
    for key, label, rules, disabled_targets in specs:
        report = run_backtest(
            bundle, start, end, initial_cash,
            costs=costs, rules=rules, disabled_profit_targets=disabled_targets,
        )
        s = report['summary']
        ret = s.get('return_pct')
        dd = s.get('max_drawdown_pct')
        if baseline_ret is None and key == 'baseline_v1':
            baseline_ret, baseline_dd = ret, dd
        rows.append({
            'key': key,
            'label': label,
            'return_pct': ret,
            'return_delta_pct': round(ret - baseline_ret, 4) if None not in (ret, baseline_ret) else None,
            'max_drawdown_pct': dd,
            'drawdown_delta_pct': round(dd - baseline_dd, 4) if None not in (dd, baseline_dd) else None,
            'calmar_ratio': s.get('calmar_ratio'),
            'sharpe_ratio': s.get('sharpe_ratio'),
            'closed_trade_count': s.get('closed_trade_count'),
            'win_rate_pct': s.get('win_rate_pct'),
            'win_loss_ratio': s.get('win_loss_ratio'),
            'avg_net_r': s.get('avg_net_r'),
            'avg_holding_days': s.get('avg_holding_days'),
            'avg_exposure_pct': s.get('avg_exposure_pct'),
            'fee_total': s.get('fee_total'),
            'execution_coverage_complete': s.get('execution_coverage_complete'),
        })
    return {
        'start': start,
        'end': end,
        'initial_cash': initial_cash,
        'demo': bundle.get('demo') is True,
        'variants': rows,
        'note': '开发/验证区间用于筛选有效增益；选定后请在未接触过的留出区间一次性核验，防止过拟合。',
    }


def format_markdown(comparison):
    header = '| 方案 | 净收益% | 收益变化 | 最大回撤% | 回撤变化 | Calmar | 胜率% | 盈亏比 | 平均净R | 平仓笔数 |\n'
    sep = '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n'
    fmt = lambda v: '—' if v is None else f'{v:g}'
    lines = [header, sep]
    for row in comparison['variants']:
        lines.append(
            f"| {row['label']} | {fmt(row['return_pct'])} | {fmt(row['return_delta_pct'])} | "
            f"{fmt(row['max_drawdown_pct'])} | {fmt(row['drawdown_delta_pct'])} | "
            f"{fmt(row['calmar_ratio'])} | {fmt(row['win_rate_pct'])} | {fmt(row['win_loss_ratio'])} | "
            f"{fmt(row['avg_net_r'])} | {fmt(row['closed_trade_count'])} |\n"
        )
    return ''.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument('--demo', action='store_true', help='用合成样例验证消融流程')
    src.add_argument('--bundle', type=Path, help='真实历史数据包 JSON')
    parser.add_argument('--start', help='开始交易日 YYYY-MM-DD')
    parser.add_argument('--end', help='结束交易日 YYYY-MM-DD')
    parser.add_argument('--initial-cash', type=float, default=100000.0)
    parser.add_argument('--json-out', type=Path, help='可选：保存 JSON 对比报告路径')
    args = parser.parse_args()

    if args.demo:
        bundle = demo_bundle()
        start = args.start or bundle['calendar'][-3]
        end = args.end or bundle['calendar'][-1]
    else:
        if not args.start or not args.end:
            parser.error('--bundle 须同时指定 --start 和 --end')
        bundle, _ = load_bundle(args.bundle)
        start, end = args.start, args.end

    result = compare_enhancements(bundle, start, end, args.initial_cash)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(format_markdown(result))


if __name__ == '__main__':
    main()
