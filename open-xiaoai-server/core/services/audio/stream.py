import threading
import uuid
from typing import Any, Callable, ClassVar, Optional


class __GlobalStream:
    """麦克风音频的多路分发器。

    `input()` 由 Rust 原生回调线程调用（on_input_data），而 VAD / KWS 各自的
    检测线程会通过 `MyStream.start_stream()/stop_stream()` 注册或注销自己。
    两侧不是同一个线程，所以 readers 表必须加锁：否则会在遍历时被并发删除，
    抛 `RuntimeError: dictionary changed size during iteration`，导致这一帧
    音频（有时是连续多帧）被丢弃。
    """

    def __init__(self):
        self.readers = {}
        self.on_output_data = None
        self._lock = threading.RLock()

    def register_reader(self, reader):
        with self._lock:
            if reader.id not in self.readers:
                self.readers[reader.id] = reader

    def unregister_reader(self, reader) -> None:
        with self._lock:
            self.readers.pop(reader.id, None)

    def snapshot(self) -> list:
        """返回当前 reader 列表快照（在锁内完成）。"""
        with self._lock:
            return list(self.readers.values())

    def input(self, data: bytes) -> None:
        # 先在锁内取快照，再在锁外分发，避免持锁执行下游逻辑。
        for reader in self.snapshot():
            reader.input(data)

    def output(self, frames: bytes) -> None:
        callback = self.on_output_data
        if callback:
            callback(frames)


GlobalStream = __GlobalStream()


class MyStream:
    def __init__(
        self,
        rate: int,
        channels: int,
        format: int,
        input: bool = False,
        output: bool = False,
        frames_per_buffer: int = 1024,
        start: bool = True,
    ) -> None:
        self.id = uuid.uuid4()
        self._rate = rate
        self._channels = channels
        self._format = format
        self._frames_per_buffer = frames_per_buffer
        self._is_input = input
        self._is_output = output
        self._is_active = False

        self.input_bytes = bytearray()
        self._read_offset = 0
        # 写入方是 Rust 回调线程，读取方是 VAD / KWS 检测线程
        self._buffer_lock = threading.Lock()

        if start:
            self.start_stream()

    def close(self) -> None:
        self.stop_stream()

    def is_active(self) -> bool:
        return self._is_active

    def clear_input(self) -> None:
        """Drop all buffered input and reset the read cursor.

        Both must happen together: clearing input_bytes without resetting
        _read_offset leaves the cursor pointing past the (now shorter) buffer,
        which makes read() skip freshly-arrived audio until the buffer refills
        past the stale offset — corrupting every capture after the first.
        """
        with self._buffer_lock:
            self.input_bytes.clear()
            self._read_offset = 0

    def start_stream(self) -> None:
        if not self._is_active:
            self._is_active = True
            if self._is_input:
                GlobalStream.register_reader(self)

    def stop_stream(self) -> None:
        if self._is_active:
            self._is_active = False
            if self._is_input:
                GlobalStream.unregister_reader(self)
                self.clear_input()

    def write(self, frames: bytes) -> None:
        # 发送输出音频流到扬声器
        if not self._is_output or not self._is_active:
            return
        GlobalStream.output(frames)

    def input(self, data: bytes):
        # 收到麦克风输入音频流
        if not self._is_input or not self._is_active:
            return

        if len(data) > 0:
            with self._buffer_lock:
                self.input_bytes.extend(data)

    def read(self, num_frames=None, exception_on_overflow=False) -> bytes:
        # 整个读取过程持锁：写入方来自另一个线程，bytearray 的
        # extend() / del 切片并非线程安全，无保护时会读到撕裂的数据。
        with self._buffer_lock:
            if num_frames is None:
                data = bytes(self.input_bytes)
                self.input_bytes.clear()
                self._read_offset = 0
                return data

            bytes_needed = num_frames * 2
            if (
                not self._is_input
                or not self._is_active
                # 达不到预期长度时，返回空字节，等待下一次读取
                or len(self.input_bytes) - self._read_offset < bytes_needed
            ):
                return bytes([])

            # 偏移读：只取需要的部分，不删除剩余数据
            data = bytes(
                self.input_bytes[self._read_offset:self._read_offset + bytes_needed]
            )
            self._read_offset += bytes_needed

            # 延迟回收：累积偏移超过阈值才批量清理已读数据
            if self._read_offset > 262144:
                del self.input_bytes[:self._read_offset]
                self._read_offset = 0

            return data


class MyAudio:
    """PyAudio 替代品，用于创建和管理音频流"""

    Stream: ClassVar[type] = MyStream

    @classmethod
    def create(cls):
        # 使用小爱音箱音频（通过 Rust 补丁）
        return MyAudio()

    @classmethod
    def get_input_device_index(cls, audio):
        return 0

    @classmethod
    def get_output_device_index(cls, audio):
        return 0

    def __init__(self) -> None:
        self._is_terminated = False

    def open(
        self,
        rate: int,
        channels: int,
        format: int,
        input: bool = False,
        output: bool = False,
        input_device_index: Optional[int] = None,
        output_device_index: Optional[int] = None,
        frames_per_buffer: int = 1024,
        start: bool = True,
        input_host_api_specific_stream_info: Optional[Any] = None,
        output_host_api_specific_stream_info: Optional[Any] = None,
        stream_callback: Optional[Callable] = None,
    ) -> MyStream:
        if self._is_terminated:
            raise RuntimeError("MyAudio instance has been terminated")

        return MyStream(
            rate=rate,
            channels=channels,
            format=format,
            input=input,
            output=output,
            frames_per_buffer=frames_per_buffer,
            start=start,
        )

    def terminate(self) -> None:
        if not self._is_terminated:
            self._is_terminated = True
