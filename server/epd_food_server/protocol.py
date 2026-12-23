"""EPD 看板协议 v1 纯函数层。

依据：EPD-nRF5/docs/dashboard-protocol-v1.md（固件 v0x2C）与网页参考实现 html/js/main.js。
多字节整数一律大端；帧 = 命令字节 + [0x01 协议版本, ...]。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

SERVICE_UUID = "62750001-d828-918d-fb46-b6c11c675aec"
CHARACTERISTIC_UUID = "62750002-d828-918d-fb46-b6c11c675aec"
VERSION_CHARACTERISTIC_UUID = "62750003-d828-918d-fb46-b6c11c675aec"

PROTOCOL_VERSION = 0x01

CMD_INIT = 0x01  # 旧命令，连接后发送一次，固件回文本 mtu=<N>
CMD_CAPS = 0x40
CMD_BEGIN = 0x41
CMD_BITMAP = 0x42
CMD_COMMIT = 0x43
CMD_ABORT = 0x44
CMD_SYNC_TIME = 0x45
CMD_STATUS = 0x46  # 固件 v0x28+：诊断状态块（boot 计数/复位原因/连接计数）
CMD_RESPONSE = 0xC0

STATUS_OK = 0x00
STATUS_NAMES = {
    0x00: "OK",
    0x01: "BAD_VERSION",
    0x02: "BAD_LENGTH",
    0x03: "BAD_STATE",
    0x04: "BAD_TRANSACTION",
    0x05: "BAD_SLOT",
    0x06: "BAD_BITMAP",
    0x07: "BAD_CRC",
}

# 位图资源槽位：日程标题 0x00–0x02（按行从上到下）；食品名称 0x10–0x13
FOOD_SLOT_BASE = 0x10
MAX_FOODS = 4
MAX_SCHEDULES = 3

# 推荐尺寸（与固件网页布局一致）
FOOD_BITMAP_WIDTH = 152
FOOD_BITMAP_HEIGHT = 20
SCHEDULE_BITMAP_WIDTH = 320
SCHEDULE_BITMAP_HEIGHT = 20

# COMMIT 标志
COMMIT_REFRESH = 0x01
COMMIT_SLEEP_AFTER = 0x02
COMMIT_PARTIAL = 0x04  # 固件 v0x21+：仅局部刷新食品面板内容区（需 CAPS 特征位 1<<6）
COMMIT_DEFAULT = COMMIT_REFRESH | COMMIT_SLEEP_AFTER  # 0x03

# CAPS 特征位
FEATURE_PARTIAL_REFRESH = 1 << 6
FEATURE_RLE = 1 << 7  # 固件 v0x2C+：BITMAP 帧可携带 RLE 码流

# BITMAP 标志
BITMAP_FLAG_BEGIN = 0x01
BITMAP_FLAG_END = 0x02
BITMAP_FLAG_INVERT = 0x04
BITMAP_FLAG_RLE = 0x08  # 载荷是 RLE 码流，offset/CRC 仍按解压后字节算

# BITMAP 头 12 字节 + 末片 CRC 2 字节
BITMAP_HEADER_LEN = 12
BITMAP_CRC_LEN = 2

# 食品记录类型
FOOD_TYPE_FOOD = 0
FOOD_TYPE_DRINK = 1


class ProtocolError(RuntimeError):
    """协议层错误（含设备返回的非 OK 状态码）。"""

    def __init__(self, message: str, status: int | None = None, stage: str | None = None):
        super().__init__(message)
        self.status = status
        self.stage = stage


def crc16_ccitt(data: bytes) -> int:
    """CRC-16/CCITT-FALSE：poly 0x1021，初值 0xFFFF，不反射，xor-out 0。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


RLE_MAX_LITERAL = 128
RLE_MAX_RUN = 130
RLE_MIN_RUN = 3


def rle_compress(data: bytes, max_literal: int = RLE_MAX_LITERAL) -> bytes:
    """RLE 编码，与 html/js/rle.js、固件 EPD/EPD_rle.c 字节一致。

    重复码：`0x80 | (n - 3)` + 1 字节值，n ∈ [3, 130]
    字面码：`n - 1` + n 字节原文，n ∈ [1, max_literal]
    """
    out = bytearray()
    buf = bytes(data)
    i = 0
    while i < len(buf):
        run = 1
        while i + run < len(buf) and run < RLE_MAX_RUN and buf[i + run] == buf[i]:
            run += 1
        if run >= RLE_MIN_RUN:
            out += bytes([0x80 | (run - 3), buf[i]])
            i += run
            continue
        start = i
        literal = 0
        while i < len(buf) and literal < max_literal:
            if i + 2 < len(buf) and buf[i] == buf[i + 1] == buf[i + 2]:
                break
            literal += 1
            i += 1
        if literal == 0:  # run < 3 时至少能收一个字面字节，进不来
            out += bytes([0x00, buf[i]])
            i += 1
        else:
            out.append(literal - 1)
            out += buf[start : start + literal]
    return bytes(out)


def rle_decoded_length(codes: bytes) -> int:
    """一段完整 RLE 码流解压后多少字节。"""
    length = 0
    i = 0
    while i < len(codes):
        control = codes[i]
        if control & 0x80:
            length += (control & 0x7F) + 3
            i += 2
        else:
            length += control + 1
            i += control + 2
    return length


def rle_decompress(codes: bytes, limit: int | None = None) -> bytes:
    """解码 RLE 码流（服务端测试/调试用；固件侧是 EPD/EPD_rle.c）。"""
    out = bytearray()
    i = 0
    while i < len(codes):
        control = codes[i]
        if control & 0x80:
            if i + 1 >= len(codes):
                raise ValueError("RLE 重复码缺值")
            out += bytes([codes[i + 1]]) * ((control & 0x7F) + 3)
            i += 2
        else:
            count = control + 1
            if i + 1 + count > len(codes):
                raise ValueError("RLE 字面码截断")
            out += codes[i + 1 : i + 1 + count]
            i += 1 + count
        if limit is not None and len(out) > limit:
            raise ValueError(f"RLE 解压超出上限 {limit}")
    return bytes(out)


def rle_chunks(data: bytes, max_chunk: int) -> list[bytes]:
    """压成完整码流后只在码边界切帧：每帧都能独立解码（固件要求）。"""
    if max_chunk < 2:
        raise ValueError(f"帧太小，放不下 RLE 码: max_chunk={max_chunk}")
    codes = rle_compress(data, min(max_chunk - 1, RLE_MAX_LITERAL))
    chunks: list[bytes] = []
    start = 0
    i = 0
    while i < len(codes):
        control = codes[i]
        code_len = 2 if control & 0x80 else control + 2
        if i - start + code_len > max_chunk and i > start:
            chunks.append(codes[start:i])
            start = i
        i += code_len
    if i > start:
        chunks.append(codes[start:])
    return chunks


def status_name(status: int) -> str:
    return STATUS_NAMES.get(status, f"STATUS_{status:02X}")


@dataclass(frozen=True)
class Response:
    protocol: int
    transaction: int
    command: int
    status: int
    payload: bytes

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    def raise_if_error(self) -> "Response":
        if not self.ok:
            raise ProtocolError(
                f"设备返回 {status_name(self.status)}（cmd=0x{self.command:02X} tx={self.transaction}）",
                status=self.status,
            )
        return self


def parse_response(data: bytes) -> Response:
    if len(data) < 5 or data[0] != CMD_RESPONSE:
        raise ProtocolError(f"无法解析设备响应: {data.hex()}")
    return Response(
        protocol=data[1],
        transaction=data[2],
        command=data[3],
        status=data[4],
        payload=bytes(data[5:]),
    )


@dataclass(frozen=True)
class CapsInfo:
    firmware: int
    protocol: int
    max_schedules: int
    max_foods: int
    max_bitmap_bytes: int
    features: int
    max_data_len: int
    width: int
    height: int


def build_caps_request() -> bytes:
    """请求包必须恰好为 `40 01`。"""
    return bytes([CMD_CAPS, PROTOCOL_VERSION])


def build_status_request() -> bytes:
    """诊断状态请求（固件 v0x28+），恰好为 `46 01`。"""
    return bytes([CMD_STATUS, PROTOCOL_VERSION])


RESET_REASON_NAMES = (
    (0x00001, "RESETPIN"),
    (0x00002, "DOG"),
    (0x00004, "SREQ"),
    (0x00008, "LOCKUP"),
    (0x10000, "OFF"),
    (0x20000, "LPCOMP"),
    (0x40000, "DIF"),
)


def decode_reset_reason(reason: int) -> str:
    names = [name for mask, name in RESET_REASON_NAMES if reason & mask]
    return "|".join(names) if names else "POWER_ON" if reason == 0 else hex(reason)


def parse_status_response(resp: Response) -> dict:
    """诊断状态块 16 字节：app_version | proto | boot_count(16) |
    uptime_s(32) | resetreas(32) | connect_count(16) | last_disconnect |
    model_id。"""
    p = resp.payload
    # 默认 23B MTU、以及固件 v28 的 19B 应答缓冲都会把帧截短（14B 以上仍含
    # boot_count/uptime/resetreas/connect_count）；缺的尾部字段置 None，
    # 不要因诊断字段不齐就让整次推送失败。
    if len(p) < 14:
        raise ProtocolError(f"STATUS 载荷不足 14 字节: {p.hex()}")
    resetreas = struct.unpack_from(">I", p, 8)[0]
    return {
        "firmware": p[0],
        "boot_count": struct.unpack_from(">H", p, 2)[0],
        "uptime_s": struct.unpack_from(">I", p, 4)[0],
        "reset_reason": hex(resetreas),
        "reset_reason_names": decode_reset_reason(resetreas),
        "connect_count": struct.unpack_from(">H", p, 12)[0],
        "last_disconnect_reason": hex(p[14]) if len(p) >= 15 else None,
        "model_id": p[15] if len(p) >= 16 else None,
    }

def parse_caps_response(resp: Response) -> CapsInfo:
    if len(resp.payload) < 14:
        raise ProtocolError(f"CAPS 载荷不足 14 字节: {resp.payload.hex()}")
    p = resp.payload
    return CapsInfo(
        firmware=p[0],
        protocol=p[1],
        max_schedules=p[2],
        max_foods=p[3],
        max_bitmap_bytes=struct.unpack_from(">H", p, 4)[0],
        features=struct.unpack_from(">H", p, 6)[0],
        max_data_len=struct.unpack_from(">H", p, 8)[0],
        width=struct.unpack_from(">H", p, 10)[0],
        height=struct.unpack_from(">H", p, 12)[0],
    )


@dataclass(frozen=True)
class FoodRecord:
    slot: int  # 0–3
    type: int  # 0=食品 1=饮品
    expiry_utc: int  # 到期日当天 23:59:59（本地时区）的 UTC 秒


@dataclass(frozen=True)
class ScheduleRecord:
    slot: int  # 0–1
    start_utc: int
    end_utc: int | None = None  # None = 按 1 小时兜底（老调用方兼容）


def build_begin(
    transaction: int,
    now_utc: int,
    timezone_minutes: int,
    week_start: int = 1,
    schedules: list[ScheduleRecord] | None = None,
    foods: list[FoodRecord] | None = None,
) -> bytes:
    """`41 01 tx flags utc(4) tz(2) week_start sched_cnt food_cnt [日程×10B] [食品×6B]`"""
    schedules = schedules or []
    foods = foods or []
    if not 1 <= transaction <= 255:
        raise ValueError("事务 ID 必须为 1–255")
    if len(schedules) > MAX_SCHEDULES:
        raise ValueError(f"日程数超过上限 {MAX_SCHEDULES}")
    if len(foods) > MAX_FOODS:
        raise ValueError(f"食品数超过上限 {MAX_FOODS}")
    out = bytearray([CMD_BEGIN, PROTOCOL_VERSION, transaction, 0x00])
    out += struct.pack(">I", now_utc & 0xFFFFFFFF)
    out += struct.pack(">H", timezone_minutes & 0xFFFF)
    out.append(week_start)
    out.append(len(schedules))
    out.append(len(foods))
    for item in schedules:
        out += bytes([item.slot, 0x00])
        out += struct.pack(">I", item.start_utc & 0xFFFFFFFF)
        end_utc = item.end_utc if item.end_utc is not None else item.start_utc + 3600
        out += struct.pack(">I", end_utc & 0xFFFFFFFF)
    for item in foods:
        out += bytes([item.slot, item.type])
        out += struct.pack(">I", item.expiry_utc & 0xFFFFFFFF)
    expected = 13 + len(schedules) * 10 + len(foods) * 6
    if len(out) != expected:
        raise AssertionError(f"BEGIN 帧长度 {len(out)} != 预期 {expected}")
    return bytes(out)


def bitmap_packets(
    transaction: int,
    asset: int,
    width: int,
    height: int,
    data: bytes,
    max_write: int,
    rle: bool = False,
) -> list[bytes]:
    """切分一个位图资源为 BITMAP 包序列，末片自动附带 CRC。

    `max_write` 为特征单次写入上限（ATT MTU-3）；每片数据 ≤ max_write-12-2。
    `rle=True` 时用 RLE 压缩（需设备 CAPS 特征位 FEATURE_RLE），压缩后不更短
    就退回裸传。RLE 帧的 offset 指解压后位置，CRC 仍对原始位图算。
    """
    total = len(data)
    if total == 0:
        raise ValueError("位图数据为空")
    if total > 1024:
        raise ValueError(f"位图超过固件上限 1024 字节: {total}")
    row_bytes = (width + 7) // 8
    if row_bytes * height != total:
        raise ValueError(f"位图尺寸不符: {width}x{height} 应为 {row_bytes * height} 字节, 实际 {total}")
    budget = max_write - BITMAP_HEADER_LEN - BITMAP_CRC_LEN
    if budget < 1:
        raise ValueError(f"MTU 过小，无法承载位图分片: max_write={max_write}")
    crc = crc16_ccitt(data)

    frames: list[tuple[int, bytes]] = []
    use_rle = False
    if rle:
        chunks = rle_chunks(data, budget)
        if sum(len(chunk) for chunk in chunks) < total:
            use_rle = True
            offset = 0
            for chunk in chunks:
                frames.append((offset, chunk))
                offset += rle_decoded_length(chunk)
            if offset != total:
                raise AssertionError(f"RLE 切片解压后总长 {offset} != {total}")
    if not use_rle:
        for offset in range(0, total, budget):
            frames.append((offset, data[offset : offset + budget]))

    packets: list[bytes] = []
    for index, (offset, chunk) in enumerate(frames):
        last = index == len(frames) - 1
        flags = (BITMAP_FLAG_BEGIN if index == 0 else 0) | (BITMAP_FLAG_END if last else 0)
        if use_rle:
            flags |= BITMAP_FLAG_RLE
        pkt = bytearray([CMD_BITMAP, PROTOCOL_VERSION, transaction, asset, flags])
        pkt += struct.pack(">H", width)
        pkt.append(height & 0xFF)
        pkt += struct.pack(">H", total)
        pkt += struct.pack(">H", offset)
        pkt += chunk
        if last:
            pkt += struct.pack(">H", crc)
        packets.append(bytes(pkt))
    return packets


def build_commit(transaction: int, flags: int = COMMIT_DEFAULT) -> bytes:
    return bytes([CMD_COMMIT, PROTOCOL_VERSION, transaction, flags])


def build_abort(transaction: int) -> bytes:
    return bytes([CMD_ABORT, PROTOCOL_VERSION, transaction])


def build_sync_time(transaction: int, now_utc: int, timezone_minutes: int) -> bytes:
    out = bytearray([CMD_SYNC_TIME, PROTOCOL_VERSION, transaction])
    out += struct.pack(">I", now_utc & 0xFFFFFFFF)
    out += struct.pack(">H", timezone_minutes & 0xFFFF)
    return bytes(out)


def parse_mtu_text(data: bytes) -> int | None:
    """INIT 后固件以文本通知 `mtu=<N>`（v0x2C 起附带 ` rle=1`），解析失败返回 None。"""
    try:
        text = data.decode("utf-8", errors="ignore").strip()
    except Exception:
        return None
    if not text.startswith("mtu="):
        return None
    parts = text[4:].split()
    if not parts:
        return None
    return int(parts[0]) if parts[0].isdigit() else None
