# -*- coding: utf-8 -*-
"""
QMT 共享内存加载器（QMT 终端内挂载）

在 QMT 策略编辑器中挂载本文件并运行一次。它负责：
1. 创建定时器，周期轮询共享内存 SentinelQmtLoaderV1；
2. 从共享内存读取外部发布的服务策略代码，校验协议与 SHA256 后 exec；
3. 把 QMT 内的行情/交易函数注入策略命名空间。

协议版本 v1.0，与外部 client/services/qmt_shared_client.py 配套。
修改共享内存名时，两侧配置必须同步（settings.yaml data_source.qmt_shared）。
"""
import base64
import binascii
import hashlib
import json
import mmap
import struct
import threading
import time
from typing import Callable, Dict, Optional, Tuple

CONFIG = {
    'shared_memory_name': 'SentinelQmtLoaderV1',
    'memory_size': 1024 * 1024,
    'header_size': 24,
    'max_code_size': 512 * 1024,
    'magic_bytes': b'SQL1',
    'protocol_version': 1,
    'poll_interval': 2.0,
    'log_interval': 30.0,
}

PACKET_HEADER_FORMAT = '<4sIQII'


class LoaderException(Exception):
    """加载器异常基类。"""


class GatewayNotReady(LoaderException):
    """共享内存中尚无有效数据。"""


class ProtocolError(LoaderException):
    """协议字段不合法。"""


class SharedMemoryReader:
    """从共享内存读取数据包（seqlock 双读校验）。"""

    def __init__(self, memory_name: str, memory_size: int):
        self.memory_name = memory_name
        self.memory_size = memory_size

    def read_packet(self) -> bytes:
        mem = mmap.mmap(-1, self.memory_size, tagname=self.memory_name)
        try:
            return self._extract_data(mem)
        finally:
            mem.close()

    def _extract_data(self, mem) -> bytes:
        header_size = CONFIG['header_size']
        header_before = bytes(mem[:header_size])
        magic, version, seq, length, checksum = struct.unpack(PACKET_HEADER_FORMAT, header_before)

        if not seq or (seq & 1) or not length:
            raise GatewayNotReady('外部尚未发布有效数据包')
        if magic != CONFIG['magic_bytes'] or version != CONFIG['protocol_version']:
            raise ProtocolError('协议不匹配: magic=%s, version=%s' % (magic, version))
        if not (0 < length <= self.memory_size - header_size):
            raise ProtocolError('数据长度不合法: %s' % length)

        data = bytes(mem[header_size:header_size + length])

        header_after = bytes(mem[:header_size])
        if header_before != header_after:
            raise GatewayNotReady('读取过程中数据被修改')
        if binascii.crc32(data) & 0xffffffff != checksum:
            raise GatewayNotReady('数据校验失败')

        return data


class StrategyPacketParser:
    """解析并校验策略数据包。"""

    def __init__(self, max_code_size: int):
        self.max_code_size = max_code_size

    def parse(self, raw_data: bytes) -> Tuple[bytes, Dict]:
        if not isinstance(raw_data, bytes):
            raise ProtocolError('数据类型错误')
        if not (0 < len(raw_data) <= CONFIG['memory_size'] - CONFIG['header_size']):
            raise ProtocolError('数据包大小不合法: %s' % len(raw_data))

        try:
            packet = json.loads(raw_data.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ProtocolError('JSON 解析失败: %s' % exc)

        required_fields = {'abi', 'version', 'revision', 'code_length', 'sha256', 'code_b64'}
        if not isinstance(packet, dict) or set(packet.keys()) != required_fields:
            raise ProtocolError('数据包格式不对，需要字段: %s' % required_fields)

        self._validate_fields(packet)
        code = self._decode_code(packet)
        metadata = {'version': packet['version'], 'revision': packet['revision']}
        return code, metadata

    def _validate_fields(self, packet: dict):
        if not isinstance(packet['abi'], int) or packet['abi'] != 1:
            raise ProtocolError('不支持的 ABI 版本: %s' % packet['abi'])

        code_length = packet['code_length']
        if not isinstance(code_length, int) or not (0 < code_length <= self.max_code_size):
            raise ProtocolError('代码长度无效: %s' % code_length)

        revision = packet['revision']
        if not isinstance(revision, int) or not (1 <= revision <= 2 ** 31 - 1):
            raise ProtocolError('修订号无效: %s' % revision)

        version = packet['version']
        if not isinstance(version, str) or not (0 < len(version) <= 64):
            raise ProtocolError('版本字符串无效')
        if any(ord(ch) < 32 for ch in version):
            raise ProtocolError('版本字符串包含非法字符')

        if not isinstance(packet['code_b64'], str) or not isinstance(packet['sha256'], str):
            raise ProtocolError('代码字段类型错误')

    def _decode_code(self, packet: dict) -> bytes:
        try:
            code = base64.b64decode(packet['code_b64'], validate=True)
        except Exception as exc:
            raise ProtocolError('Base64 解码失败: %s' % exc)

        if len(code) != packet['code_length']:
            raise ProtocolError('代码长度不匹配: 期望 %s, 实际 %s'
                                % (packet['code_length'], len(code)))
        if hashlib.sha256(code).hexdigest() != packet['sha256']:
            raise ProtocolError('代码校验和不匹配')
        try:
            code.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ProtocolError('代码不是有效 UTF-8: %s' % exc)
        return code


class StrategyExecutor:
    """在 QMT 上下文中加载并执行注入策略。"""

    def __init__(self, qmt_context, vendor_functions: Dict[str, Callable], logger: Callable):
        self.qmt_context = qmt_context
        self.vendor_functions = vendor_functions.copy()
        self.logger = logger
        self.strategy_namespace = None
        self.owner_thread_id = threading.get_ident()

    def is_loaded(self) -> bool:
        return self.strategy_namespace is not None

    def load_and_execute(self, code: bytes, metadata: Dict) -> None:
        self._check_thread()
        if self.is_loaded():
            return

        namespace = self._build_namespace(metadata)
        try:
            code_str = code.decode('utf-8')
            compiled = compile(code_str, '<qmt-shared-service>', 'exec')
            exec(compiled, namespace)
            self._validate_callbacks(namespace)
            self.strategy_namespace = namespace
            namespace['init_loaded'](self.qmt_context)
            self.logger('[系统] 共享服务已加载: %s (修订 %s)'
                        % (metadata['version'], metadata['revision']))
        except Exception:
            self.strategy_namespace = None
            raise

    def _build_namespace(self, metadata: Dict) -> dict:
        namespace = self.vendor_functions.copy()
        namespace.update({
            '__name__': 'qmt_shared_service',
            '__file__': '<qmt-shared-service>',
            '__metadata__': metadata.copy(),
        })
        return namespace

    def _validate_callbacks(self, namespace: dict):
        for name in ('init_loaded', '_native_gateway_tick', 'handlebar', 'stop'):
            if not callable(namespace.get(name)):
                raise ProtocolError('缺少必需的回调函数: %s' % name)

    def tick(self):
        self._check_thread()
        if self.strategy_namespace:
            self.strategy_namespace['_native_gateway_tick'](self.qmt_context)

    def handle_bar(self):
        self._check_thread()
        if self.strategy_namespace:
            self.strategy_namespace['handlebar'](self.qmt_context)

    def shutdown(self):
        self._check_thread()
        if self.strategy_namespace:
            try:
                self.strategy_namespace['stop'](self.qmt_context)
            except Exception as exc:
                self.logger('[错误] 服务停止时异常: %s' % exc)
            finally:
                self.strategy_namespace = None

    def _check_thread(self):
        if threading.get_ident() != self.owner_thread_id:
            raise RuntimeError('策略执行器只能在创建线程中调用')


class GatewayLoaderService:
    """共享内存加载服务。"""

    def __init__(self, qmt_context, vendor_functions: Dict[str, Callable], logger: Callable = print):
        self.qmt_context = qmt_context
        self.logger = logger
        self.reader = SharedMemoryReader(CONFIG['shared_memory_name'], CONFIG['memory_size'])
        self.parser = StrategyPacketParser(CONFIG['max_code_size'])
        self.executor = StrategyExecutor(qmt_context, vendor_functions, logger)
        self.stop_event = threading.Event()
        self.data_lock = threading.Lock()
        self.worker_thread = None
        self.pending_strategy = None
        self.last_attempted_key = None
        self.is_started = False

    def start(self):
        if self.is_started or self.stop_event.is_set():
            raise RuntimeError('加载服务已启动或已停止')
        self.qmt_context.run_time('_native_gateway_tick', '20nMilliSecond',
                                  '1970-01-01 00:00:00', 'SH')
        self.worker_thread = threading.Thread(
            target=self._monitor_loop, name='qmt-shared-monitor', daemon=True)
        self.worker_thread.start()
        self.is_started = True

    def _monitor_loop(self) -> None:
        """持续轮询共享内存：首次加载 + 新版本热重载。"""
        last_log_time = -float('inf')
        while not self.stop_event.is_set():
            error_stage = None
            try:
                raw_data = self.reader.read_packet()
                error_stage = 'parse'
                code, metadata = self.parser.parse(raw_data)
                key = (metadata.get('version'), metadata.get('revision'))
                with self.data_lock:
                    if not self.stop_event.is_set() and key != self.last_attempted_key:
                        self.pending_strategy = (code, metadata)
                error_stage = None
            except (GatewayNotReady, FileNotFoundError, OSError):
                error_stage = 'waiting'
            except Exception as exc:
                self.logger('[错误] 加载异常: %s' % exc)

            current_time = time.monotonic()
            if current_time - last_log_time >= CONFIG['log_interval'] and not self.stop_event.is_set():
                last_log_time = current_time
                if error_stage == 'parse':
                    self.logger('[系统] 数据包解析失败，请检查发布端')
                elif error_stage == 'waiting' and not self.executor.is_loaded():
                    self.logger('[系统] 等待外部共享服务发布 (IPC)')
            self.stop_event.wait(CONFIG['poll_interval'])

    def _consume_pending(self) -> None:
        """在策略线程中每个修订只尝试一次，控制文件失败后等待新包。"""
        with self.data_lock:
            if not self.pending_strategy or self.stop_event.is_set():
                return
            code, metadata = self.pending_strategy
            self.pending_strategy = None
            key = (metadata.get('version'), metadata.get('revision'))
            if key == self.last_attempted_key:
                return
            self.last_attempted_key = key

        try:
            if self.executor.is_loaded():
                # 热重载前先释放旧服务的文件和互斥量。
                self.executor.shutdown()
            self.executor.load_and_execute(code, metadata)
        except OSError as exc:
            self.logger('[错误] 修订 %s 加载失败，等待新修订: %s' % (metadata['revision'], exc))
        except Exception as exc:
            self.logger('[错误] 服务加载失败: %s' % exc)
            self.stop_event.set()

    def process_tick(self):
        self._consume_pending()
        if not self.stop_event.is_set():
            self.executor.tick()

    def process_handlebar(self):
        self._consume_pending()
        if not self.stop_event.is_set():
            self.executor.handle_bar()

    def shutdown(self):
        self.stop_event.set()
        self.executor.shutdown()
        with self.data_lock:
            self.pending_strategy = None
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=0.1)


_service_instance: Optional[GatewayLoaderService] = None


def init(ContextInfo):
    """QMT 启动回调。"""
    global _service_instance
    if _service_instance is not None:
        raise RuntimeError('加载器已初始化')

    available_functions = {}
    function_names = [
        'get_trade_detail_data', 'passorder', 'cancel',
        'get_ipo_data', 'get_new_purchase_limit',
        'get_open_date', 'timetag_to_datetime', 'get_top10_share_holder',
        'is_sector_stock', 'is_typed_stock', 'get_industry_name_of_stock',
        'ext_data', 'ext_data_rank', 'get_factor_value', 'get_factor_rank',
        'get_etf_info', 'get_etf_iopv',
    ]
    for name in function_names:
        if name in globals():
            available_functions[name] = globals()[name]

    _service_instance = GatewayLoaderService(ContextInfo, available_functions)
    try:
        _service_instance.start()
    except Exception:
        _service_instance = None
        raise


def _get_service(context) -> Optional[GatewayLoaderService]:
    if _service_instance and context is not _service_instance.qmt_context:
        raise RuntimeError('上下文不匹配')
    return _service_instance


def _native_gateway_tick(ContextInfo):
    service = _get_service(ContextInfo)
    if service:
        service.process_tick()


def handlebar(ContextInfo):
    service = _get_service(ContextInfo)
    if service:
        service.process_handlebar()


def stop(ContextInfo):
    global _service_instance
    service = _get_service(ContextInfo)
    if service:
        try:
            service.shutdown()
        finally:
            _service_instance = None
