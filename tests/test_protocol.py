"""看板协议 v1 帧构造测试：黄金值与结构断言。"""

import struct

import pytest

from epd_food_server import protocol
from epd_food_server.protocol import (
    FoodRecord,
    ProtocolError,
    Response,
    ScheduleRecord,
    build_abort,
    build_begin,
    build_caps_request,
    build_commit,
    build_sync_time,
    crc16_ccitt,
    bitmap_packets,
    parse_caps_response,
    parse_mtu_text,
    parse_response,
    status_name,
)


def test_crc16_ccitt_false_known_vectors():
    assert crc16_ccitt(b"123456789") == 0x29B1
    assert crc16_ccitt(b"") == 0xFFFF
    assert crc16_ccitt(bytes([0xAA, 0x55])) == 0xE5EA
    assert crc16_ccitt(bytes([0x01, 0x02])) == 0x0E7C


def test_build_caps_request_exact_bytes():
    assert build_caps_request() == bytes([0x40, 0x01])


def test_build_begin_hand_computed_golden():
    """手工推导黄金帧：tx=1, now=0, tz=+480, 周一起始, 1 条饮品食品。"""
    frame = build_begin(
        transaction=1,
        now_utc=0,
        timezone_minutes=480,
        week_start=1,
        foods=[FoodRecord(slot=0, type=1, expiry_utc=1)],
    )
    assert frame == bytes(
        [
            0x41, 0x01, 0x01, 0x00,  # cmd, ver, tx, flags
            0x00, 0x00, 0x00, 0x00,  # now_utc BE32
            0x01, 0xE0,  # tz +480 BE16
            0x01,  # week_start
            0x00,  # sched_cnt
            0x01,  # food_cnt
            0x00, 0x01,  # food: slot=0, type=1
            0x00, 0x00, 0x00, 0x01,  # expiry BE32
        ]
    )
    assert len(frame) == 13 + 6


def test_build_begin_with_schedule_length():
    frame = build_begin(
        transaction=7,
        now_utc=1_700_000_000,
        timezone_minutes=480,
        schedules=[ScheduleRecord(slot=0, start_utc=1_700_000_100)],
        foods=[FoodRecord(slot=0, type=0, expiry_utc=1_700_000_200)],
    )
    assert len(frame) == 13 + 10 + 6
    assert frame[0:4] == bytes([0x41, 0x01, 0x07, 0x00])
    assert struct.unpack_from(">I", frame, 4)[0] == 1_700_000_000
    assert frame[11] == 1 and frame[12] == 1
    # 日程记录：slot, flags, start, end=start+3600
    assert frame[13] == 0 and frame[14] == 0
    assert struct.unpack_from(">I", frame, 15)[0] == 1_700_000_100
    assert struct.unpack_from(">I", frame, 19)[0] == 1_700_000_100 + 3600


def test_build_begin_rejects_out_of_range():
    with pytest.raises(ValueError):
        build_begin(transaction=0, now_utc=0, timezone_minutes=480)
    with pytest.raises(ValueError):
        build_begin(1, 0, 480, foods=[FoodRecord(i, 0, 0) for i in range(5)])


def test_bitmap_packets_single_chunk_with_crc():
    data = bytes([0b10101010, 0b01010101])  # 8x2 → 每行 1 字节
    packets = bitmap_packets(
        transaction=9, asset=0x10, width=8, height=2, data=data, max_write=20
    )
    assert len(packets) == 1
    pkt = packets[0]
    assert pkt[0:5] == bytes([0x42, 0x01, 0x09, 0x10, 0x03])  # 首片+末片
    assert struct.unpack_from(">H", pkt, 5)[0] == 8  # width
    assert pkt[7] == 2  # height
    assert struct.unpack_from(">H", pkt, 8)[0] == 2  # total
    assert struct.unpack_from(">H", pkt, 10)[0] == 0  # offset
    assert pkt[12:14] == data
    assert struct.unpack_from(">H", pkt, 14)[0] == 0xE5EA  # CRC(AA55)
    assert len(pkt) == 12 + 2 + 2


def test_bitmap_packets_multi_chunk_flags_and_single_crc():
    data = bytes(range(8))
    budget_max_write = 3 + 12 + 2  # 每片 3 字节数据
    packets = bitmap_packets(5, 0x11, 8, 8, data, budget_max_write)
    assert len(packets) == 3
    assert packets[0][4] == 0x01  # first
    assert packets[1][4] == 0x00
    assert packets[2][4] == 0x02  # last
    assert struct.unpack_from(">H", packets[1], 10)[0] == 3  # offset
    assert struct.unpack_from(">H", packets[2], 10)[0] == 6
    # 只有末片带 CRC
    assert len(packets[0]) == 12 + 3  # 非末片无 CRC
    assert len(packets[2]) == 12 + 2 + 2  # 末片带 CRC
    assert packets[2][12:14] == data[6:8]
    assert struct.unpack_from(">H", packets[2], 14)[0] == crc16_ccitt(data)


def test_bitmap_packets_rejects_bad_size():
    with pytest.raises(ValueError):
        bitmap_packets(1, 0x10, 152, 20, b"\x00" * 100, 200)
    with pytest.raises(ValueError):
        bitmap_packets(1, 0x10, 8, 1, b"", 200)
    with pytest.raises(ValueError):
        bitmap_packets(1, 0x10, 8, 1, b"\x00" * 2048, 200)


def test_commit_abort_sync_time_frames():
    assert build_commit(2) == bytes([0x43, 0x01, 0x02, 0x03])
    assert build_commit(2, flags=0x01) == bytes([0x43, 0x01, 0x02, 0x01])
    assert build_abort(3) == bytes([0x44, 0x01, 0x03])
    assert build_sync_time(4, 1000, 480) == bytes(
        [0x45, 0x01, 0x04, 0x00, 0x00, 0x03, 0xE8, 0x01, 0xE0]
    )


def test_parse_response_roundtrip():
    raw = bytes([0xC0, 0x01, 0x09, 0x42, 0x00]) + b"payload"
    resp = parse_response(raw)
    assert resp.ok
    assert resp.command == 0x42
    assert resp.transaction == 9
    assert resp.payload == b"payload"

    bad = parse_response(bytes([0xC0, 0x01, 0x01, 0x43, 0x07]))
    assert not bad.ok
    assert status_name(bad.status) == "BAD_CRC"
    with pytest.raises(ProtocolError):
        bad.raise_if_error()


def test_parse_response_garbage():
    with pytest.raises(ProtocolError):
        parse_response(bytes([0x01, 0x02]))


def test_parse_caps_response():
    payload = bytes(
        [
            0x1F,  # 固件 v1F
            0x01,  # 协议
            0x02,  # 日程上限
            0x04,  # 食品上限
        ]
    ) + struct.pack(">HHHHH", 1024, 0x003F, 244, 800, 480)
    resp = Response(protocol=1, transaction=0, command=0x40, status=0, payload=payload)
    caps = parse_caps_response(resp)
    assert caps.firmware == 0x1F
    assert caps.max_foods == 4
    assert caps.max_bitmap_bytes == 1024
    assert caps.max_data_len == 244
    assert caps.width == 800 and caps.height == 480


def test_parse_mtu_text():
    assert parse_mtu_text(b"mtu=247") == 247
    assert parse_mtu_text(b"mtu=247\n") == 247
    assert parse_mtu_text(b"hello") is None
    assert parse_mtu_text(b"mtu=") is None


def test_parse_status_response_tolerates_truncated_tail():
    """固件 v28 的 19B 应答缓冲会把 STATUS 截到 14B：尾部字段置 None 而不是抛异常。"""
    frame = bytes.fromhex("280100010000111a00000002000a")
    resp = protocol.Response(protocol=1, transaction=0, command=protocol.CMD_STATUS, status=0, payload=frame)
    parsed = protocol.parse_status_response(resp)
    assert parsed["boot_count"] == 1
    assert parsed["connect_count"] == 10
    assert parsed["last_disconnect_reason"] is None
    assert parsed["model_id"] is None


# ---------- RLE 位图压缩（固件 v0x2C+） ----------


def _text_bitmap_380() -> bytes:
    """食品名位图尺寸（152x20=380B）：白底 + 12 组 5 字节点阵图形。"""
    data = bytearray([0xFF] * 380)
    glyph = bytes([0x18, 0x24, 0x42, 0x81, 0x42])
    for i in range(12):
        data[20 + i * 30 : 20 + i * 30 + len(glyph)] = glyph
    return bytes(data)


def test_rle_compress_reference_vectors():
    """码型黄金值，与 html/js/rle.js 编码结果一致。"""
    assert protocol.rle_compress(bytes([0xFF] * 5)) == bytes.fromhex("82ff")
    assert protocol.rle_compress(bytes([0x00, 0x11, 0x22])) == bytes.fromhex("02001122")
    assert protocol.rle_compress(bytes([0xAA, 0xAA])) == bytes.fromhex("01aaaa")
    assert protocol.rle_compress(bytes([0x55] * 130)) == bytes.fromhex("ff55")
    assert protocol.rle_compress(bytes([0xFF] * 3) + b"\x00" + bytes([0xFF] * 3)) == bytes.fromhex("80ff000080ff")
    assert protocol.rle_compress(bytes([0xFF] * 131)) == bytes.fromhex("ffff00ff")


def test_rle_text_bitmap_golden_matches_web_reference():
    """380B 文字位图压缩后黄金字节（node 跑 rle.js 得到，固件测试同源）。"""
    golden = "91ff" + "041824428142" + "96ff" + "04182442814296ff" * 11
    bitmap = _text_bitmap_380()
    assert protocol.rle_compress(bitmap).hex() == golden
    assert protocol.rle_decompress(bytes.fromhex(golden)) == bitmap


def test_rle_chunks_stay_on_code_boundaries():
    bitmap = _text_bitmap_380()
    for max_chunk in (6, 17, 244):
        chunks = protocol.rle_chunks(bitmap, max_chunk)
        assert all(len(chunk) <= max_chunk for chunk in chunks)
        out = bytearray()
        for chunk in chunks:
            out += protocol.rle_decompress(chunk)
        assert bytes(out) == bitmap
    # 6B 帧下 98B 压缩流切成 25 帧（裸传需要 64 帧）
    assert len(protocol.rle_chunks(bitmap, 6)) == 25


def _decode_packets(packets: list[bytes]) -> bytes:
    out = bytearray()
    for pkt in packets:
        assert pkt[0] == protocol.CMD_BITMAP and pkt[1] == protocol.PROTOCOL_VERSION
        flags = pkt[4]
        payload = pkt[12:-2] if flags & protocol.BITMAP_FLAG_END else pkt[12:]
        out += protocol.rle_decompress(payload) if flags & protocol.BITMAP_FLAG_RLE else payload
    return bytes(out)


def test_bitmap_packets_rle_flags_offsets_and_crc():
    bitmap = _text_bitmap_380()
    raw_packets = bitmap_packets(7, 0x10, 152, 20, bitmap, max_write=40)
    packets = bitmap_packets(7, 0x10, 152, 20, bitmap, max_write=40, rle=True)
    assert len(packets) < len(raw_packets)  # 380B -> 98B，帧数明显更少
    assert packets[0][4] == protocol.BITMAP_FLAG_BEGIN | protocol.BITMAP_FLAG_RLE
    assert packets[-1][4] == protocol.BITMAP_FLAG_END | protocol.BITMAP_FLAG_RLE
    assert all(pkt[4] & protocol.BITMAP_FLAG_RLE for pkt in packets)
    # offset 按解压后位置累加
    offset = 0
    for pkt in packets:
        assert struct.unpack_from(">H", pkt, 10)[0] == offset
        payload = pkt[12:-2] if pkt[4] & protocol.BITMAP_FLAG_END else pkt[12:]
        offset += protocol.rle_decoded_length(payload)
    assert offset == len(bitmap)
    assert struct.unpack_from(">H", packets[-1], len(packets[-1]) - 2)[0] == crc16_ccitt(bitmap)
    assert _decode_packets(packets) == bitmap


def test_bitmap_packets_rle_falls_back_when_not_smaller():
    """压缩不划算（短且不可压）时退回裸传，不把 RLE 标志发出去。"""
    data = bytes([0xAA, 0x55])
    packets = bitmap_packets(3, 0x10, 8, 2, data, max_write=40, rle=True)
    assert len(packets) == 1
    assert not packets[0][4] & protocol.BITMAP_FLAG_RLE
    assert packets[0][12:14] == data
    assert _decode_packets(packets) == data


def test_rle_decompress_rejects_truncated_codes():
    with pytest.raises(ValueError):
        protocol.rle_decompress(bytes.fromhex("82"))
    with pytest.raises(ValueError):
        protocol.rle_decompress(bytes.fromhex("020011"))


def test_parse_mtu_text_with_rle_flag():
    """固件 v0x2C 起 MTU 文本带 ` rle=1`：不能被当成解析失败回退默认 MTU。"""
    assert parse_mtu_text(b"mtu=247 rle=1") == 247
    assert parse_mtu_text(b"mtu=247") == 247
    assert parse_mtu_text(b"mtu= rle=1") is None
