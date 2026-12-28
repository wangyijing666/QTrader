# -*- coding: utf-8 -*-
"""
QMT 共享内存数据服务（由 qmt_shared_loader 注入执行）

不要直接在 QMT 里挂载本文件。它由 client/services/qmt_shared_client.py
打包后经共享内存注入。

职责：
1. 启动时写 ready 记录，之后每 5 秒写 heartbeat；
2. 每个定时器 tick 轮询请求共享内存，处理行情、账户和交易记录的只读查询；
3. 结果（含失败原因）写入结果共享内存，供外部按 id 读取。

控制文件只追加状态。QMT 拒绝文件访问时保留原始错误，释放本次启动占用的资源。
"""
import binascii
import json
import math
import mmap
import os
import struct
import sys
import time
from typing import Any, Dict, List, Optional

_REQUEST_MEMORY = __REQUEST_MEMORY__
_RESULT_MEMORY = __RESULT_MEMORY__
# 控制文件每次注入使用新的时间戳路径，当前路径由客户端指针记录。
_DATA_PATH = __DATA_PATH__

_POLL_INTERVAL = 0.0
_HEARTBEAT_INTERVAL = 5.0
_REQ_SIZE = 64 * 1024
_RESULT_SIZE = 16 * 1024 * 1024
_REQ_HEADER_SIZE = 24
_REQ_HEADER_FORMAT = '<4sIQII'
_REQ_MAGIC = b'PKR1'
_REQ_VERSION = 1
_MAX_RESULT_BYTES = _RESULT_SIZE - _REQ_HEADER_SIZE
_FIELDS = ['open', 'high', 'low', 'close', 'volume', 'amount']
_LIVE_MINUTE_LIMIT = 12
_LIVE_MINUTE_SECONDS = 90.0
_LIVE_MINUTE_IDLE_SECONDS = 12.0

#: 服务版本。客户端健康检查据此判断是否需要热重载（新代码注入后自动生效）。
_SERVICE_VERSION = 'qmt-shared-v5'

_STATE = {
    'req_mem': None,
    'res_mem': None,
    'res_seq': 0,
    'req_open_error': '',
    'last_seq': 0,
    'data_fh': None,
    'last_tick': 0.0,
    'last_error': '',
    'last_error_ts': 0.0,
    'last_heartbeat': 0.0,
    'heartbeats': 0,
    'served': 0,
    'errors': 0,
    'mutex': None,
    'subscribed': set(),
    'live_minutes': {},
    'live_minute_counts': {'opened': 0, 'released': 0, 'at_limit': 0, 'release_errors': 0, 'idle_replaced': 0},
}


def _acquire_single_instance():
    """命名互斥量保证只有一个 QMT 上下文执行注入代码。"""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        name = 'Local\\%s_Lock' % _REQUEST_MEMORY
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            return True
        if kernel32.GetLastError() == 183:
            kernel32.CloseHandle(handle)
            return False
        _STATE['mutex'] = handle
        return True
    except Exception as exc:
        _report('单实例互斥量不可用，继续启动: %s' % exc)
        return True


def _report(message):
    """通过 print 打到 QMT 日志，10 秒内不重复。"""
    now = time.time()
    if message == _STATE['last_error'] and now - _STATE['last_error_ts'] < 10.0:
        return
    _STATE['last_error'] = message
    _STATE['last_error_ts'] = now
    try:
        print('[qmt_shared] %s' % message)
    except Exception:
        pass


def _ensure_output() -> bool:
    """只追加控制记录，短暂打开失败时重试，保留已有心跳。"""
    handle = _STATE['data_fh']
    if handle is not None:
        return True
    last_error = None
    for attempt in range(10):
        if attempt:
            time.sleep(0.2)
        try:
            _STATE['data_fh'] = open(_DATA_PATH, 'a', encoding='utf-8')
            return True
        except Exception as exc:
            last_error = exc
            if isinstance(exc, PermissionError):
                break
    _report('打开控制文件失败: %s' % last_error)
    return False


def _open_result_memory():
    if _STATE['res_mem'] is not None:
        return _STATE['res_mem']
    try:
        handle = mmap.mmap(-1, _RESULT_SIZE, tagname=_RESULT_MEMORY)
    except Exception as exc:
        _report('打开结果共享内存失败: %s' % exc)
        return None
    _STATE['res_mem'] = handle
    return handle


def _published_result_sequence():
    """热重载时沿用结果段已发布序号，避免新服务从 0 开始导致客户端跳过首包。"""
    handle = _open_result_memory()
    if handle is None:
        return 0
    try:
        header = bytes(handle[:_REQ_HEADER_SIZE])
        magic, version, sequence, length, checksum = struct.unpack(
            _REQ_HEADER_FORMAT, header)
    except Exception:
        return 0
    if magic == _REQ_MAGIC and version == _REQ_VERSION and sequence:
        if sequence & 1:
            return sequence - 1 if sequence > 1 else 0
        return sequence
    return 0


def _write_result(record):
    if not isinstance(record, dict):
        _report('结果记录不是字典: %s' % type(record).__name__)
        return
    handle = _open_result_memory()
    if handle is None:
        return
    body = json.dumps(record, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(body) > _MAX_RESULT_BYTES:
        body = json.dumps({
            'type': record.get('type'),
            'id': record.get('id'),
            'client': record.get('client'),
            'ts': time.time(),
            'error': '响应超过 %d MB，请缩小批次或日期范围' % (_RESULT_SIZE // (1024 * 1024)),
        }, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    checksum = binascii.crc32(body) & 0xffffffff
    sequence = _STATE['res_seq']
    writing = sequence + 1
    published = writing + 1
    handle.seek(0)
    handle.write(struct.pack(_REQ_HEADER_FORMAT, _REQ_MAGIC, _REQ_VERSION, writing, 0, 0))
    handle.seek(_REQ_HEADER_SIZE)
    handle.write(body)
    handle.flush()
    handle.seek(0)
    handle.write(struct.pack(_REQ_HEADER_FORMAT, _REQ_MAGIC, _REQ_VERSION, published, len(body), checksum))
    handle.flush()
    _STATE['res_seq'] = published


def _emit_result(record):
    _write_result(record)


def _emit_control(record: Dict[str, Any]) -> bool:
    """写入并刷新控制记录，向初始化调用方报告是否成功。"""
    if not _ensure_output():
        return False
    handle = _STATE['data_fh']
    try:
        handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        handle.flush()
        return True
    except Exception as exc:
        _report('写控制文件失败: %s' % exc)
        try:
            handle.close()
        except Exception:
            pass
        _STATE['data_fh'] = None
        return False


def _close_files():
    for key in ('data_fh', 'req_mem', 'res_mem'):
        handle = _STATE[key]
        _STATE[key] = None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass
    mutex = _STATE['mutex']
    _STATE['mutex'] = None
    if mutex:
        try:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(mutex)
        except Exception:
            pass


def _open_request_memory():
    if _STATE['req_mem'] is not None:
        return _STATE['req_mem']
    try:
        handle = mmap.mmap(-1, _REQ_SIZE, tagname=_REQUEST_MEMORY)
    except Exception as exc:
        message = '打开请求共享内存失败: %s' % exc
        if message != _STATE['req_open_error']:
            _STATE['req_open_error'] = message
            _report(message)
        return None
    _STATE['req_mem'] = handle
    return handle


def _read_request():
    """读取外部写入的最新一条请求；无新数据返回 None。"""
    handle = _open_request_memory()
    if handle is None:
        return None
    try:
        header = bytes(handle[:_REQ_HEADER_SIZE])
        magic, version, seq, length, checksum = struct.unpack(_REQ_HEADER_FORMAT, header)
    except Exception as exc:
        _report('读取请求头失败: %s' % exc)
        return None

    if magic != _REQ_MAGIC or version != _REQ_VERSION:
        return None
    if not seq or (seq & 1) or not length or seq == _STATE['last_seq']:
        return None
    if not (0 < length <= _REQ_SIZE - _REQ_HEADER_SIZE):
        return None

    body = bytes(handle[_REQ_HEADER_SIZE:_REQ_HEADER_SIZE + length])
    if header != bytes(handle[:_REQ_HEADER_SIZE]):
        return None
    if binascii.crc32(body) & 0xffffffff != checksum:
        return None

    try:
        request = json.loads(body.decode('utf-8'))
    except Exception as exc:
        _report('请求 JSON 解析失败: %s' % exc)
        return None

    _STATE['last_seq'] = seq
    if not isinstance(request, dict):
        return None
    if (request.get('code') or request.get('codes')
            or request.get('kind') in ('position', 'account', 'order', 'deal', 'query', 'bars', 'names')):
        return request
    return None


def _to_float(value):
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value, default, low, high):
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _format_label(label, period):
    """把 K 线索引格式化为可读文本（同时保留原始索引供外部解析）。"""
    text = str(label)
    digits = ''.join(ch for ch in text if ch.isdigit())
    if period == '1d':
        if len(digits) >= 8:
            return '%s-%s-%s' % (digits[:4], digits[4:6], digits[6:8])
        return text
    if len(digits) >= 12:
        return '%s:%s' % (digits[8:10], digits[10:12])
    if len(text) >= 5:
        return text[-5:]
    return text


def _frame_series(frame, period):
    """把 DataFrame/Series 统一成 {index, labels, fields}。"""
    if frame is None:
        return None
    try:
        length = len(frame)
    except Exception:
        return None
    if not length:
        return None

    raw_index = []
    labels = []
    index = getattr(frame, 'index', None)
    if index is not None:
        try:
            raw_index = [str(item) for item in index]
            labels = [_format_label(item, period) for item in index]
        except Exception:
            raw_index = []
            labels = []

    fields = {}
    for name in _FIELDS:
        values = []
        try:
            column = frame[name]
            values = [_to_float(item) for item in column]
        except Exception:
            values = []
        fields[name] = values

    if not fields.get('close'):
        return None
    if len(raw_index) != len(fields['close']):
        raw_index = [str(i) for i in range(len(fields['close']))]
        labels = list(raw_index)
    return {'index': raw_index, 'labels': labels, 'fields': fields}


def _from_market_data(ctx, code, period, count, dividend_type):
    """退化路径：get_market_data 返回 {字段: DataFrame(索引=代码, 列=时间)}。"""
    raw = ctx.get_market_data(_FIELDS, [code], '', '', True, period,
                              dividend_type, count)
    if not isinstance(raw, dict):
        return None

    labels = []
    for name in _FIELDS:
        frame = raw.get(name)
        if frame is not None and hasattr(frame, 'columns'):
            labels = [str(item) for item in frame.columns]
            break

    fields = {}
    for name in _FIELDS:
        frame = raw.get(name)
        values = []
        if frame is not None:
            try:
                series = frame.loc[code]
                values = [_to_float(item) for item in series]
            except Exception:
                values = []
        fields[name] = values

    if not fields.get('close'):
        return None
    if len(labels) != len(fields['close']):
        labels = [str(i) for i in range(len(fields['close']))]
    return {
        'index': labels,
        'labels': [_format_label(item, period) for item in labels],
        'fields': fields,
    }


def _try_subscribe(ctx, code):
    if code in _STATE['subscribed']:
        return
    _STATE['subscribed'].add(code)
    subscribe = getattr(ctx, 'subscribe_quote', None)
    if not callable(subscribe):
        return
    try:
        subscribe(code, '1m')
    except Exception:
        pass


def _fetch_bars(ctx, code, period, count, dividend_type):
    _try_subscribe(ctx, code)

    get_ex = getattr(ctx, 'get_market_data_ex', None)
    if callable(get_ex):
        try:
            raw = get_ex(_FIELDS, [code], period, '', '', count, dividend_type)
        except Exception as exc:
            _report('get_market_data_ex(%s, %s) 异常: %s' % (period, dividend_type, exc))
            raw = None
        if isinstance(raw, dict):
            parsed = _frame_series(raw.get(code), period)
            if parsed:
                return parsed
        # 部分 QMT 版本不支持 dividend_type 参数，退化为默认口径并如实记录
        if dividend_type != 'none':
            try:
                raw = get_ex(_FIELDS, [code], period, '', '', count)
            except Exception:
                raw = None
            if isinstance(raw, dict):
                parsed = _frame_series(raw.get(code), period)
                if parsed:
                    _report('%s 不支持 dividend_type=%s，已回退默认口径'
                            % (period, dividend_type))
                    return parsed

    get_md = getattr(ctx, 'get_market_data', None)
    if callable(get_md):
        try:
            parsed = _from_market_data(ctx, code, period, count, dividend_type)
        except Exception as exc:
            _report('get_market_data(%s) 异常: %s' % (period, exc))
            parsed = None
        if parsed:
            return parsed

    raise RuntimeError('%s 数据为空，可能需要在 QMT 中下载历史数据' % period)


def _fetch_bars_multi(ctx, codes, period, count, dividend_type, strict=False):
    """一次取多只 K 线（QMT get_market_data_ex 原生支持批量）。"""
    get_ex = getattr(ctx, 'get_market_data_ex', None)
    if strict and not callable(get_ex):
        raise RuntimeError('QMT 未提供严格批量行情接口')
    if callable(get_ex):
        try:
            options = {'fill_data': False, 'subscribe': False} if strict else {}
            raw = get_ex(_FIELDS, codes, period, '', '', count, dividend_type, **options)
        except Exception as exc:
            if strict:
                raise
            _report('get_market_data_ex(%d 只, %s) 异常: %s' % (len(codes), period, exc))
            raw = None
        if strict and not isinstance(raw, dict):
            raise RuntimeError('QMT 批量行情响应不是代码字典')
        if isinstance(raw, dict) and raw:
            out = {}
            for code in codes:
                parsed = _frame_series(raw.get(code), period)
                if parsed:
                    out[code] = parsed
            if out:
                return out

    if strict:
        return {}

    # 页面兼容路径：逐只查询
    out = {}
    for code in codes:
        try:
            out[code] = _fetch_bars(ctx, code, period, count, dividend_type)
        except Exception:
            continue
    return out


def _serve_names(ctx, request):
    """批量股票名称（QMT 内部循环，避免外部逐只往返）。"""
    codes = request.get('codes') or []
    response = {
        'type': 'names',
        'id': request.get('id'),
        'client': request.get('client'),
        'ts': time.time(),
        'names': {},
        'error': None,
    }
    get_name = getattr(ctx, 'get_stock_name', None) or globals().get('get_stock_name')
    if not callable(get_name):
        response['error'] = 'QMT 未提供 get_stock_name'
        _emit_result(response)
        return

    names = {}
    for raw_code in codes:
        code = str(raw_code).strip()
        if not code:
            continue
        try:
            name = get_name(code)
        except Exception:
            continue
        if isinstance(name, str) and name:
            names[code] = name
    response['names'] = names
    _emit_result(response)


def _matches_instrument(code: str, item: Any) -> bool:
    """以合约资料中的证券代码及市场核对请求标的。"""
    symbol, separator, venue = code.partition('.')
    return bool(separator) and isinstance(item, dict) and (
        item.get('InstrumentID') == symbol and item.get('ExchangeID') == venue
    )


def _read_current_suspensions(ctx: Any, codes: List[str], bars: Dict[str, Any]) -> None:
    """仅用 QMT 的当日停牌模式排除全日停牌，范围未知时保留缺口。"""
    suspended = getattr(ctx, 'is_suspended_stock', None)
    detail = getattr(ctx, 'get_instrumentdetail', None) or globals().get('get_instrumentdetail')
    if not callable(suspended) or not callable(detail):
        return
    today = time.strftime('%Y%m%d')
    for code in codes:
        data = bars.get(code) or {}
        if any(str(stamp).startswith(today) for stamp in data.get('index', ())):
            continue
        try:
            if suspended(code, 1) is not True:
                continue
            item = detail(code)
        except (TypeError, ValueError, RuntimeError):
            continue
        if _matches_instrument(code, item) and str(item.get('TradingDay')) == today:
            bars[code] = dict(data, suspended_on=today)


def _release_minute_subscription(ctx: Any, code: str) -> bool:
    """只释放本服务持有的订阅号，供应商失败时仍计入占用。"""
    active = _STATE['live_minutes']
    try:
        if ctx.unsubscribe_quote(active[code][0]) is False:
            raise RuntimeError('QMT 拒绝释放订阅号')
    except Exception as exc:
        _STATE['live_minute_counts']['release_errors'] += 1
        _report('释放 %s 的分钟订阅失败: %s' % (code, exc))
        return False
    del active[code]
    _STATE['live_minute_counts']['released'] += 1
    return True


def _release_live_minutes(ctx: Any, deadline: float) -> None:
    """清理到期订阅，失败项留待下次处理。"""
    for code, (_, expiry) in list(_STATE['live_minutes'].items()):
        if expiry <= deadline:
            _release_minute_subscription(ctx, code)


def _in_live_minute_session() -> bool:
    """按策略终端本地时钟识别连续竞价时段。"""
    moment = time.strftime('%H%M')
    return '0930' <= moment < '1130' or '1300' <= moment < '1500'


def _renew_live_minutes(ctx: Any, code: str, day: Any) -> None:
    """为盘中正在查看的单个证券维持可释放的不复权分钟订阅。"""
    symbol, _, market = code.partition('.')
    if (day != time.strftime('%Y%m%d') or not _in_live_minute_session()
            or len(symbol) != 6 or any(char not in '0123456789' for char in symbol)
            or market not in ('SH', 'SZ', 'BJ')):
        return
    active = _STATE['live_minutes']
    now = time.monotonic()
    _release_live_minutes(ctx, now)
    if code in active:
        active[code] = (active[code][0], now + _LIVE_MINUTE_SECONDS)
        return
    if len(active) >= _LIVE_MINUTE_LIMIT:
        oldest = min(active, key=lambda symbol: active[symbol][1])
        if (active[oldest][1] > now + _LIVE_MINUTE_SECONDS - _LIVE_MINUTE_IDLE_SECONDS
                or not _release_minute_subscription(ctx, oldest)):
            _STATE['live_minute_counts']['at_limit'] += 1
            return
        _STATE['live_minute_counts']['idle_replaced'] += 1
    subscribe = getattr(ctx, 'subscribe_quote', None)
    if not callable(subscribe) or not callable(getattr(ctx, 'unsubscribe_quote', None)):
        return
    try:
        subscription = subscribe(code, '1m', 'none')
    except Exception as exc:
        _report('取得 %s 的分钟订阅失败: %s' % (code, exc))
        return
    if type(subscription) is int and subscription > 0:
        active[code] = (subscription, now + _LIVE_MINUTE_SECONDS)
        _STATE['live_minute_counts']['opened'] += 1
    else:
        _report('QMT 未返回 %s 的有效分钟订阅号' % code)


def _serve_bars(ctx, request):
    code = str(request.get('code', '')).strip()
    period = str(request.get('period') or '').strip()
    dividend_type = str(request.get('dividend_type') or 'front').strip() or 'front'

    codes = request.get('codes')
    if isinstance(codes, list) and codes:
        count = _to_int(request.get('count'), 100, 1, 5000)
        strict = request.get('strict') is True
        response = {
            'type': 'data',
            'id': request.get('id'),
            'client': request.get('client'),
            'period': period,
            'dividend_type': dividend_type,
            'ts': time.time(),
            'bars_map': {},
            'strict': strict,
            'error': None,
        }
        try:
            if strict and period == '1m' and dividend_type == 'none' and len(codes) == 1 and request.get('live_day'):
                _renew_live_minutes(ctx, str(codes[0]).strip(), request['live_day'])
            response['bars_map'] = _fetch_bars_multi(
                ctx, [str(item).strip() for item in codes if str(item).strip()],
                period, count, dividend_type, strict=strict)
            if strict and period == '1m' and request.get('check_suspension') is True:
                _read_current_suspensions(ctx, codes, response['bars_map'])
        except Exception as exc:
            response['error'] = str(exc)
        _emit_result(response)
        _STATE['served'] += 1
        return

    if period:
        count = _to_int(request.get('count'), 100, 1, 5000)
        response = {
            'type': 'data',
            'id': request.get('id'),
            'client': request.get('client'),
            'code': code,
            'period': period,
            'dividend_type': dividend_type,
            'ts': time.time(),
            'bars': None,
            'error': None,
        }
        try:
            response['bars'] = _fetch_bars(ctx, code, period, count, dividend_type)
        except Exception as exc:
            response['error'] = str(exc)
        _emit_result(response)
        _STATE['served'] += 1
        return

    # 兼容参考项目的 minute/day 双周期请求
    minute_count = _to_int(request.get('minute_count'), 240, 1, 2400)
    day_count = _to_int(request.get('day_count'), 60, 1, 500)
    response = {
        'type': 'data',
        'id': request.get('id'),
        'client': request.get('client'),
        'code': code,
        'ts': time.time(),
        'minute': None,
        'day': None,
        'error': None,
    }
    errors = []
    try:
        response['minute'] = _fetch_bars(ctx, code, '1m', minute_count, dividend_type)
    except Exception as exc:
        errors.append('分时: %s' % exc)
    try:
        response['day'] = _fetch_bars(ctx, code, '1d', day_count, dividend_type)
    except Exception as exc:
        errors.append('日K: %s' % exc)
    if errors:
        response['error'] = '；'.join(errors)
    _emit_result(response)
    _STATE['served'] += 1


_POSITION_FIELDS = {
    'volume': ('m_nVolume', 'nVolume', 'volume'),
    'can_use': ('m_nCanUseVolume', 'nCanUseVolume', 'can_use'),
    'cost': ('m_dOpenPrice', 'dOpenPrice', 'open_price', 'cost'),
    'market_value': ('m_dInstrumentValue', 'dInstrumentValue', 'market_value'),
    'pnl': ('m_dFloatProfit', 'dFloatProfit', 'float_profit', 'pnl'),
    # 券商持仓盈亏在当日清仓后仍可能有值。
    'position_profit': ('m_dPositionProfit',),
    'position_profit_rate': ('m_dProfitRate',),
}


def _attr(obj, names, default=None):
    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        else:
            try:
                value = getattr(obj, name)
            except Exception:
                continue
            if value is not None:
                return value
    return default


def _position_code(obj):
    code = _attr(obj, ('m_strInstrumentID', 'strInstrumentID', 'instrument_id', 'code'))
    exchange = _attr(obj, ('m_strExchangeID', 'strExchangeID', 'exchange_id', 'exchange'))
    if code is None:
        return ''
    text = str(code)
    if exchange and '.' not in text:
        return '%s.%s' % (text, str(exchange).upper())
    return text


def _normalize_position(obj):
    item = {
        'code': _position_code(obj),
        'name': str(_attr(obj, ('m_strInstrumentName', 'strInstrumentName',
                                'instrument_name', 'name'), '') or ''),
    }
    for key, names in _POSITION_FIELDS.items():
        value = _attr(obj, names)
        if key in ('volume', 'can_use'):
            item[key] = _to_int(value, 0, 0, 1000000000)
        else:
            item[key] = _to_float(value)
    return item


def _valid_position_volume(obj: Any) -> bool:
    """区分真实零数量与被兼容转换掩盖的异常值。"""
    value = _attr(obj, _POSITION_FIELDS['volume'])
    if isinstance(value, bool):
        return False
    try:
        number = int(value)
        return 0 <= number <= 1000000000 and number == float(value)
    except (TypeError, ValueError, OverflowError):
        return False


def _query_trade_detail(account, account_type, data_name):
    """按账户类型大小写多种组合尝试 get_trade_detail_data。"""
    query = globals().get('get_trade_detail_data')
    if not callable(query):
        return None, 'QMT 未提供 get_trade_detail_data', []

    attempts = []
    last_error = ''
    type_names = [account_type]
    for variant in (account_type.lower(), account_type.upper()):
        if variant not in type_names:
            type_names.append(variant)

    for type_name in type_names:
        for name in (data_name, data_name.upper()):
            try:
                result = query(account, type_name, name)
            except Exception as exc:
                last_error = str(exc)
                attempts.append('%s/%s -> 异常: %s' % (type_name, name, exc))
                continue
            if result is None:
                attempts.append('%s/%s -> None' % (type_name, name))
                continue
            if isinstance(result, (list, tuple)):
                attempts.append('%s/%s -> %d 条' % (type_name, name, len(result)))
                return list(result), last_error, attempts
            attempts.append('%s/%s -> 类型 %s' % (type_name, name, type(result).__name__))
    return None, last_error, attempts


def _matches_account(obj: Any, account: str) -> bool:
    """账户由请求指定，响应附带资金账号时必须一致。"""
    value = _attr(obj, ('m_strAccountID', 'strAccountID', 'account_id'))
    return value is None or str(value).strip() == account


def _verified_account(rows: Optional[List[Any]], account: str) -> bool:
    """只接受目标账户唯一且有可核验资产或现金的回执，零余额有效。"""
    if not rows or len(rows) != 1 or not _matches_account(rows[0], account):
        return False
    for name in ('total_asset', 'cash'):
        value = _attr(rows[0], _ACCOUNT_FIELDS[name])
        if isinstance(value, bool):
            continue
        number = _to_float(value)
        if number is not None and math.isfinite(number):
            return True
    return False


def _serve_position(request: Dict[str, Any]) -> None:
    """先核验请求账户，再返回同一账户的完整持仓。"""
    account = str(request.get('account') or '').strip()
    account_type = str(request.get('account_type') or 'STOCK').strip() or 'STOCK'
    response = {
        'type': 'position',
        'id': request.get('id'),
        'client': request.get('client'),
        'ts': time.time(),
        'account_type': account_type,
        'positions': [],
        'count': 0,
        'complete': False,
        'account_verified': False,
        'total_value': None,
        'total_pnl': None,
        'error': None,
        'attempts': [],
    }
    if not account:
        response['error'] = '请求缺少资金账号'
        _emit_result(response)
        return

    known, _, _ = _query_trade_detail(account, account_type, 'account')
    if not _verified_account(known, account):
        response['error'] = 'account_unavailable'
        _emit_result(response)
        return
    response['account_verified'] = True
    raw, last_error, attempts = _query_trade_detail(account, account_type, 'position')
    response['attempts'] = attempts
    if raw is None:
        response['error'] = '获取持仓失败' + ('：%s' % last_error if last_error else '')
        _emit_result(response)
        return

    if any(not _matches_account(obj, account) for obj in raw):
        response['error'] = 'position_account_mismatch'
        _emit_result(response)
        return
    if any(not _valid_position_volume(obj) or not _position_code(obj).strip() for obj in raw):
        response['error'] = 'invalid_position'
        _emit_result(response)
        return
    positions = [_normalize_position(obj) for obj in raw]
    market_value = _to_float(_attr(known[0], _ACCOUNT_FIELDS['market_value']))
    if market_value is not None and market_value != 0 and not any(item['volume'] for item in positions):
        response['error'] = 'position_value_mismatch'
        _emit_result(response)
        return
    response['complete'] = True
    total_value = 0.0
    total_pnl = 0.0
    for item in positions:
        if item['market_value'] is not None:
            total_value += item['market_value']
        if item['pnl'] is not None:
            total_pnl += item['pnl']

    response['positions'] = positions
    response['count'] = len(positions)
    response['total_value'] = total_value
    response['total_pnl'] = total_pnl
    _emit_result(response)


_ACCOUNT_FIELDS = {
    'total_asset': ('m_dBalance', 'dBalance', 'm_dTotalAsset', 'dTotalAsset', 'total_asset'),
    'cash': ('m_dAvailable', 'dAvailable', 'm_dCash', 'dCash', 'available', 'cash'),
    'market_value': ('m_dInstrumentValue', 'dInstrumentValue', 'market_value'),
    'frozen': ('m_dFrozenCash', 'dFrozenCash', 'frozen_cash', 'frozen'),
}


def _serve_account(request: Dict[str, Any]) -> None:
    """只向本地客户端提供已核实的指定账户资产。"""
    account = str(request.get('account') or '').strip()
    account_type = str(request.get('account_type') or 'STOCK').strip() or 'STOCK'
    response = {
        'type': 'account',
        'id': request.get('id'),
        'client': request.get('client'),
        'ts': time.time(),
        'account_type': account_type,
        'account': None,
        'error': None,
        'attempts': [],
    }
    if not account:
        response['error'] = '请求缺少资金账号'
        _emit_result(response)
        return

    raw, _, attempts = _query_trade_detail(account, account_type, 'account')
    response['attempts'] = attempts
    if not _verified_account(raw, account):
        response['error'] = 'account_unavailable'
        _emit_result(response)
        return

    obj = raw[0]
    result = {key: _to_float(_attr(obj, names)) for key, names in _ACCOUNT_FIELDS.items()}
    result['raw'] = _jsonable(obj)
    response['account'] = result
    _emit_result(response)


_ACTIVITY_FIELDS = {
    'order': ('Insert', 'm_nVolumeTotalOriginal', 'm_dLimitPrice'),
    'deal': ('Trade', 'm_nVolume', 'm_dPrice'),
}
_ORDER_STATES = {49: '待报', 50: '已报', 51: '已报待撤', 52: '部成待撤', 53: '部撤',
                 54: '已撤', 55: '部成', 56: '已成', 57: '废单'}


def _activity_date(value: Any) -> str:
    """校验 QMT 日期并统一为北京时间日期文本。"""
    raw = str(value or '')
    text = raw.replace('-', '')
    if len(text) != 8 or any(ch not in '0123456789' for ch in text):
        raise ValueError('交易记录缺少有效日期')
    day = time.strftime('%Y-%m-%d', time.strptime(text, '%Y%m%d'))
    if raw not in (text, day):
        raise ValueError('交易记录日期格式无效')
    return day


def _activity_row(obj: Any, kind: str, day: str, account: str) -> Optional[Dict[str, Any]]:
    """只投影指定日的公开展示字段，不传递账号、合同编号和投资备注。"""
    prefix, qty_key, price_key = _ACTIVITY_FIELDS[kind]
    if _activity_date(_attr(obj, ('m_str%sDate' % prefix,))) != day:
        return None
    symbol = _position_code(obj).strip()
    qty = _to_float(_attr(obj, (qty_key,)))
    price = _to_float(_attr(obj, (price_key,)))
    if (not _matches_account(obj, account) or not symbol
            or qty is None or not math.isfinite(qty) or not qty.is_integer() or qty <= 0
            or price is None or not math.isfinite(price) or price < 0 or (kind == 'deal' and price == 0)):
        raise ValueError('交易记录字段无效')
    raw_time = str(_attr(obj, ('m_str%sTime' % prefix,), '')).replace(':', '')
    try:
        clock = time.strftime('%H:%M:%S', time.strptime(raw_time, '%H%M%S')) if len(raw_time) == 6 else None
    except ValueError:
        clock = None
    offset = _to_float(_attr(obj, ('m_nOffsetFlag',)))
    row = {
        'stock_code': symbol,
        'stock_name': str(_attr(obj, ('m_strInstrumentName',), '') or ''),
        'side': {48: '买入', 49: '卖出'}.get(offset, '方向未识别'),
        'volume': int(qty), 'price': price, 'time': clock,
    }
    if kind == 'order':
        status = _to_float(_attr(obj, ('m_nOrderStatus',)))
        filled = _to_float(_attr(obj, ('m_nVolumeTraded',)))
        row.update(
            traded=int(filled) if filled is not None and 0 <= filled <= qty and filled.is_integer() else None,
            status=_ORDER_STATES.get(status, '状态未识别'),
            is_done=status in (53, 54, 56, 57) if status in _ORDER_STATES else None,
        )
    elif row['side'] == '卖出':
        amount = _to_float(_attr(obj, ('m_dTradeAmount',)))
        fee = _to_float(_attr(obj, ('m_dCommission', 'm_dComission')))
        row['sell_net_amount'] = (
            amount - fee if amount is not None and math.isfinite(amount) and amount > 0
            and fee is not None and math.isfinite(fee) and fee >= 0 else None
        )
    return row


def _serve_trade_activity(request: Dict[str, Any]) -> None:
    """经账户可用性核验后读取今日委托或成交，两种请求均为只读。"""
    kind = request.get('kind')
    day = request.get('trade_date')
    account = str(request.get('account') or '').strip()
    account_type = str(request.get('account_type') or 'STOCK').strip()
    response = {'type': kind, 'id': request.get('id'), 'client': request.get('client'),
                'trade_date': day, 'rows': None, 'error': None}
    try:
        if kind not in _ACTIVITY_FIELDS or not account or _activity_date(day) != day:
            raise ValueError('请求无效')
        known, _, _ = _query_trade_detail(account, account_type, 'account')
        if not _verified_account(known, account):
            response['error'] = 'account_unavailable'
        else:
            records, _, _ = _query_trade_detail(account, account_type, kind)
            if records is None:
                response['error'] = 'activity_unavailable'
            else:
                rows = [_activity_row(obj, kind, day, account) for obj in records]
                response['rows'] = sorted((row for row in rows if row is not None),
                                          key=lambda row: row['time'] or '', reverse=True)
    except (TypeError, ValueError, OverflowError):
        response['error'] = 'invalid_activity'
    response['ts'] = time.time()
    _emit_result(response)


# 通用只读查询白名单。交易类一律不在内。
_QUERY_METHODS = frozenset([
    'get_full_tick', 'get_market_data', 'get_market_data_ex', 'get_market_data_ex_ori',
    'get_local_data', 'get_history_data', 'get_bar_timetag', 'get_tick_timetag',
    'get_sector', 'get_industry', 'get_stock_list_in_sector', 'get_universe',
    'get_weight_in_index', 'get_industry_name_of_stock',
    'get_stock_name', 'get_instrumentdetail', 'get_last_volume', 'get_total_share',
    'get_trading_dates', 'get_date_location', 'get_divid_factors',
    'get_risk_free_rate', 'get_contract_multiplier', 'get_main_contract',
    'get_contract_expire_date', 'get_his_contract_list',
    'get_raw_financial_data', 'get_factor_data', 'get_financial_data',
    'get_longhubang', 'get_turnover_rate', 'get_his_index_data', 'get_his_st_data',
    'get_svol', 'get_bvol', 'get_etf_info', 'get_etf_iopv',
    'get_option_detail_data', 'get_option_undl_data', 'get_option_list',
    'get_option_iv', 'bsm_price', 'bsm_iv',
    'is_suspended_stock', 'is_last_bar', 'is_new_bar',
    'is_sector_stock', 'is_typed_stock', 'get_all_subscription',
    'ext_data', 'ext_data_rank', 'get_factor_value', 'get_factor_rank',
    'get_open_date', 'timetag_to_datetime', 'get_top10_share_holder',
    'get_float_volumes', 'get_instrument_limits',
])

_QUERY_ATTRIBUTES = frozenset([
    'period', 'barpos', 'stockcode', 'market', 'dividend_type',
    'do_back_test', 'benchmark', 'capital', 'time_tick_size',
])

_MAX_QUERY_BYTES = 4 * 1024 * 1024

_CTX_LAST_ARG = frozenset([
    'ext_data', 'ext_data_rank', 'get_factor_value', 'get_factor_rank',
])


def _jsonable(value, depth=0):
    """把任意返回值转成可 JSON 序列化的结构。"""
    if depth > 6:
        return str(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _jsonable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item, depth + 1) for item in value]
    for converter in ('to_dict', 'tolist', 'item'):
        method = getattr(value, converter, None)
        if callable(method):
            try:
                return _jsonable(method(), depth + 1)
            except Exception:
                pass
    attrs = {}
    try:
        for name in dir(value):
            if name.startswith('_'):
                continue
            try:
                attr = getattr(value, name)
            except Exception:
                continue
            if callable(attr):
                continue
            attrs[name] = _jsonable(attr, depth + 1)
    except Exception:
        return str(value)
    return attrs if attrs else str(value)


def _query_float_volumes(ctx, codes):
    """合并流通股本查询，只返回计算换手率需要的字段。"""
    if not isinstance(codes, list) or len(codes) > 50:
        raise ValueError('流通股本查询每批最多 50 只')
    detail = getattr(ctx, 'get_instrumentdetail', None) or globals().get('get_instrumentdetail')
    if not callable(detail):
        raise ValueError('QMT 未提供合约详情接口')
    result = {}
    for code in codes:
        item = detail(code)
        if isinstance(item, dict):
            volume = item.get('FloatVolume') or item.get('FloatVolumn')
            if volume and volume > 0:
                result[code] = int(volume)
    return result


def _query_instrument_limits(ctx: Any, codes: List[str]) -> Dict[str, Any]:
    """批量读取 QMT 当日合约详情中的实际涨跌停价。"""
    if not isinstance(codes, list) or len(codes) > 50:
        raise ValueError('涨跌停价每批最多 50 只')
    detail = getattr(ctx, 'get_instrumentdetail', None) or globals().get('get_instrumentdetail')
    if not callable(detail):
        raise ValueError('QMT 未提供合约详情接口')
    result = {}
    for code in codes:
        item = detail(code)
        if _matches_instrument(code, item):
            result[code] = {key: item.get(key) for key in ('TradingDay', 'UpStopPrice', 'DownStopPrice')}
    return result


def _serve_query(ctx, request):
    method = str(request.get('method') or '').strip()
    response = {
        'type': 'query',
        'id': request.get('id'),
        'client': request.get('client'),
        'ts': time.time(),
        'method': method,
        'result': None,
        'error': None,
    }
    if not method:
        response['error'] = '缺少 method'
        _emit_result(response)
        return
    if method not in _QUERY_METHODS and method not in _QUERY_ATTRIBUTES:
        response['error'] = '不在只读白名单内: %s' % method
        _emit_result(response)
        return

    args = request.get('args') or []
    kwargs = request.get('kwargs') or {}
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        response['error'] = 'args 必须是数组, kwargs 必须是对象'
        _emit_result(response)
        return

    if method == 'get_float_volumes':
        target = lambda codes: _query_float_volumes(ctx, codes)
    elif method == 'get_instrument_limits':
        target = lambda codes: _query_instrument_limits(ctx, codes)
    else:
        target = getattr(ctx, method, None)
    if target is None:
        target = globals().get(method)
    if target is None:
        response['error'] = 'QMT 未提供该接口: %s' % method
        _emit_result(response)
        return

    try:
        if callable(target):
            call_args = list(args)
            if method in _CTX_LAST_ARG:
                call_args.append(ctx)
            result = target(*call_args, **kwargs)
        else:
            if args or kwargs:
                raise ValueError('%s 是属性,不接受参数' % method)
            result = target
    except Exception as exc:
        response['error'] = '调用失败: %s' % exc
        _emit_result(response)
        return

    payload = _jsonable(result)
    try:
        text = json.dumps(payload, ensure_ascii=False)
    except Exception as exc:
        response['error'] = '结果序列化失败: %s' % exc
        _emit_result(response)
        return
    if len(text) > _MAX_QUERY_BYTES:
        response['error'] = '结果过大: %d 字节' % len(text)
        _emit_result(response)
        return

    response['result'] = payload
    _emit_result(response)


def init_loaded(ctx: Any) -> None:
    """写入就绪记录后才算启动成功，文件失败与单实例冲突分别报告。"""
    if not _acquire_single_instance():
        raise RuntimeError('已有实例在运行，本上下文退出')
    if _open_result_memory() is None:
        _close_files()
        raise RuntimeError('结果共享内存无法创建，本实例退出')
    _STATE['res_seq'] = _published_result_sequence()
    _STATE['last_heartbeat'] = time.time()
    ready = _emit_control({
        'type': 'ready',
        'ts': time.time(),
        'py': sys.version.split()[0],
        'ctx_type': type(ctx).__name__,
        'apis': [
            name for name in ('get_full_tick', 'get_market_data_ex', 'get_market_data')
            if callable(getattr(ctx, name, None))
        ],
        'request_memory': _REQUEST_MEMORY,
        'result_memory': _RESULT_MEMORY,
        'data': _DATA_PATH,
        'service_version': _SERVICE_VERSION,
        'cwd': os.getcwd(),
    })
    if not ready:
        _close_files()
        raise OSError(_STATE['last_error'])


def _native_gateway_tick(ctx):
    now = time.time()
    if now - _STATE['last_tick'] < _POLL_INTERVAL:
        return
    _STATE['last_tick'] = now

    if now - _STATE['last_heartbeat'] >= _HEARTBEAT_INTERVAL:
        _STATE['last_heartbeat'] = now
        _STATE['heartbeats'] += 1
        _release_live_minutes(ctx, time.monotonic() if _in_live_minute_session() else float('inf'))
        _emit_control({
            'type': 'heartbeat',
            'ts': now,
            'seq': _STATE['heartbeats'],
            'served': _STATE['served'],
            'errors': _STATE['errors'],
            'minute_subscriptions': dict(_STATE['live_minute_counts'], active=len(_STATE['live_minutes'])),
            'service_version': _SERVICE_VERSION,
        })

    request = _read_request()
    if request is None:
        return
    try:
        kind = request.get('kind')
        if kind == 'position':
            _serve_position(request)
        elif kind == 'account':
            _serve_account(request)
        elif kind in ('order', 'deal'):
            _serve_trade_activity(request)
        elif kind == 'query':
            _serve_query(ctx, request)
        elif kind == 'names':
            _serve_names(ctx, request)
        else:
            _serve_bars(ctx, request)
    except Exception as exc:
        _STATE['errors'] += 1
        _report('处理请求失败: %s' % exc)


def handlebar(ctx):
    pass


def stop(ctx: Any) -> None:
    _release_live_minutes(ctx, float('inf'))
    _emit_control({
        'type': 'stop',
        'ts': time.time(),
        'served': _STATE['served'],
    })
    _close_files()
