"""Read user-provided broker screenshots into an editable draft on this Mac."""
import csv
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


MAX_IMAGE_BYTES = 8 * 1024 * 1024
NUMBER = re.compile(r'^[+\-]?(?:\d[\d,]*)(?:\.\d+)?%?$')
SECURITY_NAME = re.compile(r'^(?:\*?ST)?[\u3400-\u9fff]{2,}[\u3400-\u9fff0-9A-Za-z]*$')


def compact(text):
    return re.sub(r'\s+', '', text)


def number(box):
    text = compact(box['text']).replace('−', '-').replace('–', '-').replace('，', ',')
    return text.replace(',', '') if NUMBER.fullmatch(text) else None


def nearest_number(boxes, x, y, *, width=.115, height=.009):
    candidates = [(abs(box['y'] - y), abs(box['x'] - x), value)
                  for box in boxes if abs(box['x'] - x) <= width and abs(box['y'] - y) <= height
                  if (value := number(box)) is not None and not value.endswith('%')]
    return min(candidates)[2] if candidates else None


def known_securities(cfg, output):
    references = {}

    def collect(code, name, kind=None):
        if isinstance(code, str) and re.fullmatch(r'\d{6}', code) and isinstance(name, str):
            references.setdefault(compact(name), {})[code] = kind or references.get(compact(name), {}).get(code)

    for row in cfg.get('positions', []) + cfg.get('watchlist', []):
        collect(row.get('code'), row.get('name'), row.get('type'))
    snapshot_dir = Path(output) / 'broker_snapshots'
    for path in sorted(snapshot_dir.glob('broker_*.json'), reverse=True)[:12]:
        try:
            for row in json.loads(path.read_text(encoding='utf-8')).get('positions', []):
                collect(row.get('code'), row.get('name'), row.get('type'))
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    for name in ('verified_top.csv', 'market_candidates.csv'):
        try:
            with (Path(output) / name).open(encoding='utf-8-sig', newline='') as source:
                for row in csv.DictReader(source):
                    collect(row.get('股票代码'), row.get('股票简称') or row.get('名称') or row.get('股票名称'), 'stock')
        except (OSError, UnicodeError, csv.Error):
            continue
    return {name: next(iter(codes.items())) for name, codes in references.items() if len(codes) == 1}


def _detect_columns(boxes, y_header):
    """Locate column centers dynamically from the header row with legacy fallbacks."""
    header_band = [box for box in boxes if abs(box['y'] - y_header) <= 0.025]
    def find_x(keywords):
        for box in header_band:
            text = compact(box['text'])
            if any(k in text for k in keywords):
                return box['x']
        return None
    cost_x = find_x(('成本/现价', '成本价', '成本/最新', '现价/成本'))
    qty_x = find_x(('持仓/可用', '股票余额', '数量/可用', '持仓/可卖', '可用余额'))
    market_x = find_x(('市值', '名称/市值', '证券/市值'))
    daily_pnl_x = find_x(('当日盈亏', '今日盈亏', '当日参考'))
    float_pnl_x = find_x(('浮动盈亏', '持有盈亏', '盈亏/比例', '盈亏'))
    quantity_view = bool(qty_x is not None or (cost_x is not None and cost_x > .64))
    return {
        'quantity_view': quantity_view,
        'market_x': market_x if market_x is not None else .11,
        'cost_x': cost_x if cost_x is not None else (.93 if quantity_view else .42),
        'qty_x': qty_x if qty_x is not None else .68,
        'pnl_x': (float_pnl_x if float_pnl_x is not None else .43) if quantity_view else (daily_pnl_x if daily_pnl_x is not None else (float_pnl_x if float_pnl_x is not None else .66)),
        'pnl_key': 'broker_floating_pnl' if quantity_view else 'broker_daily_pnl',
    }


def parse_screenshots(documents, references):
    draft = {}
    holdings = {}
    ambiguous = set()
    trading_details = False
    for boxes in documents:
        headers = [box for box in boxes if any(k in compact(box['text']) for k in ('成本/现价', '持仓/可用', '成本/最新', '持仓/可卖'))]
        if not headers:
            continue
        y_header = min(box['y'] for box in headers)
        cols = _detect_columns(boxes, y_header)
        quantity_view = cols['quantity_view']
        trading_details |= quantity_view
        name_max_x = min(.30, max(.22, cols['market_x'] + .14))
        rows = [box for box in boxes if box['x'] < name_max_x and y_header < box['y'] < .93
                and SECURITY_NAME.fullmatch(compact(box['text']))]

        for label, key, fallback_col in (
                ('总资产', 'total_assets', .115), ('总市值', 'total_market_value', .115),
                ('可用', 'available_cash', .42),
                ('总盈亏', 'broker_total_pnl', .42), ('可取', 'withdrawable_cash', .70),
                ('当日参考', 'broker_daily_reference_pnl', .73)):
            anchor = next((x for x in boxes if x['y'] < y_header - .04
                           and label in compact(x['text'])
                           and (label != '可用' or '持仓' not in compact(x['text']))
                           and abs(x['x'] - fallback_col) < .28), None)
            if anchor:
                col_x = anchor['x']
                value = nearest_number(boxes, col_x, anchor['y'] + .028, height=.014)
                if value is not None:
                    draft[key] = value
                if key == 'total_market_value' and 'available_cash' not in draft:
                    available = nearest_number(boxes, .42, anchor['y'] + .028, height=.014)
                    if available is not None:
                        draft['available_cash'] = available
        total = next((x for x in boxes if '总资产' in compact(x['text']) and x['x'] < .28
                      and x['y'] < y_header - .04), None)
        if total:
            daily = sorted((box['x'], value) for box in boxes
                           if box['x'] >= .60 and abs(box['y'] - total['y'] - .028) < .014
                           if (value := number(box)) is not None)
            if daily and not daily[0][1].endswith('%'):
                draft['broker_daily_reference_pnl'] = daily[0][1]
            if len(daily) == 2:
                draft['broker_daily_reference_pct'] = daily[-1][1].rstrip('%')

        for label in rows:
            name = compact(label['text'])
            y = label['y']
            market = nearest_number(boxes, cols['market_x'], y + .022, width=.095, height=.013)
            cost = nearest_number(boxes, cols['cost_x'], y)
            price = nearest_number(boxes, cols['cost_x'], y + .022, height=.012)
            if market is None or price is None or cost is None:
                continue
            try:
                ratio = Decimal(market) / Decimal(price)
                if ratio <= 0:
                    continue
                guess = ratio.to_integral_value() if abs(ratio - ratio.to_integral_value()) < Decimal('.02') else None
            except (ArithmeticError, InvalidOperation):
                continue
            row = holdings.get(name)
            if row is None:
                code, kind = references.get(name, ('', None))
                row = {'code': code, 'type': kind, 'name': name, 'cost': cost,
                       'screenshot_price': price, 'market_value': market,
                       'quantity': str(guess) if guess is not None else ''}
                holdings[name] = row
            elif any(Decimal(row[key]) != Decimal(value) for key, value in
                     (('cost', cost), ('screenshot_price', price), ('market_value', market))):
                ambiguous.add(name)
            if quantity_view:
                quantity = nearest_number(boxes, cols['qty_x'], y, width=.085)
                sellable = nearest_number(boxes, cols['qty_x'], y + .022, width=.085, height=.012)
                if quantity and quantity.isdigit():
                    row['quantity'] = quantity
                if sellable and sellable.isdigit():
                    row['available_quantity'] = sellable
            pnl = nearest_number(boxes, cols['pnl_x'], y)
            if pnl is not None:
                row[cols['pnl_key']] = pnl

    required = ('total_assets', 'total_market_value', 'available_cash')
    if all(key in draft for key in required):
        frozen = Decimal(draft['total_assets']) - Decimal(draft['total_market_value']) - Decimal(draft['available_cash'])
        if frozen >= 0:
            draft['frozen_cash'] = str(frozen)
    warnings = ['请核对证券代码、数量及金额，填写截图日期和北京时间。']
    if not holdings:
        warnings.append('未读到完整持仓行，可手工粘贴持仓表。')
    if not trading_details and holdings:
        warnings.append('未读到持仓/可用列，数量为市值÷现价的初填值，可卖数量请核对。')
    if unresolved := [name for name, row in holdings.items() if not row['code']]:
        warnings.append('以下证券需要补填代码和类型：' + '、'.join(unresolved))
    if ambiguous:
        warnings.append('截图中以下证券数值不一致：' + '、'.join(sorted(ambiguous)))
        for name in ambiguous:
            holdings[name]['market_value'] = ''
    return dict(draft, positions=list(holdings.values()), warnings=warnings)


def recognize_paths(paths, cfg, output):
    """Run local macOS Vision OCR directly on 1-2 validated local image paths."""
    paths = [Path(p) for p in paths]
    if not 1 <= len(paths) <= 2:
        raise ValueError('请选择一到两张持仓截图')
    swift = shutil.which('swift')
    script = Path(__file__).with_name('broker_screenshot_vision.swift')
    if not swift or not script.is_file():
        raise ValueError('本机图片文字识别不可用，请粘贴持仓表或手工填写')
    str_paths = []
    for path in paths:
        if not path.is_file():
            raise ValueError('截图文件不存在')
        data = path.read_bytes()
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError('单张截图不得超过 8 MB')
        if not (data.startswith(b'\xff\xd8\xff') or data.startswith(b'\x89PNG\r\n\x1a\n')):
            raise ValueError('请选择 JPG 或 PNG 格式的截图')
        str_paths.append(str(path))
    try:
        process = subprocess.run([swift, str(script), *str_paths], capture_output=True,
                                 check=True, timeout=30)
        documents = json.loads(process.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError('本机未能识别截图，请改用清晰截图或粘贴持仓表') from exc
    return parse_screenshots(documents, known_securities(cfg, output))


def recognize(uploaded, cfg, output):
    if not 1 <= len(uploaded) <= 2:
        raise ValueError('请选择一到两张持仓截图')
    with tempfile.TemporaryDirectory(prefix='hengshi-screenshot-') as directory:
        paths = []
        for index, image in enumerate(uploaded):
            data = image.stream.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                raise ValueError('单张截图不得超过 8 MB')
            if data.startswith(b'\xff\xd8\xff'):
                suffix = '.jpg'
            elif data.startswith(b'\x89PNG\r\n\x1a\n'):
                suffix = '.png'
            else:
                raise ValueError('请选择 JPG 或 PNG 格式的截图')
            path = Path(directory) / f'image-{index}{suffix}'
            path.write_bytes(data)
            paths.append(path)
        return recognize_paths(paths, cfg, output)
