"""拼多多 WebSocket 二进制帧解码（最小实现）。

协议来自真实抓包（详见 scripts/decode_pdd_ws.py）：
  16 字节大端头（>HHIII）+ protobuf 体；
  下行方法 titan.notifyDataLite 的字段 10 是通知体（可能是 gzip），
  其中字段 6 是 UTF-8 JSON，push_data.data[].message 才是业务消息。

这里只保留浏览器桥所需的解码路径，不处理抓包文件与渲染。
"""
from __future__ import annotations

import json
import struct
import zlib
from typing import Any

MAX_FIELDS = 512
MAX_GZIP_OUTPUT = 2_000_000


class DecodeError(Exception):
    """帧格式不符合预期。"""


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    for _ in range(10):
        if pos >= len(buf):
            raise DecodeError("varint 截断")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, pos
        shift += 7
    raise DecodeError("varint 过长")


def _parse_message(buf: bytes) -> list[tuple[int, int, Any]]:
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    while pos < len(buf):
        if len(fields) >= MAX_FIELDS:
            raise DecodeError("字段数超过上限")
        key, pos = _read_varint(buf, pos)
        field_no, wire = key >> 3, key & 0x7
        if field_no == 0:
            raise DecodeError("字段号为 0")
        if wire == 0:
            value, pos = _read_varint(buf, pos)
        elif wire == 1:
            value = buf[pos:pos + 8]
            if len(value) < 8:
                raise DecodeError("fixed64 截断")
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(buf, pos)
            if length > len(buf) - pos:
                raise DecodeError("长度超出剩余字节")
            value = buf[pos:pos + length]
            pos += length
        elif wire == 5:
            value = buf[pos:pos + 4]
            if len(value) < 4:
                raise DecodeError("fixed32 截断")
            pos += 4
        else:
            raise DecodeError(f"不支持的 wire type {wire}")
        fields.append((field_no, wire, value))
    return fields


def decode_notification(raw: bytes) -> dict | None:
    """解出 titan.notifyDataLite 的业务 JSON；其他帧返回 None。"""
    if len(raw) < 16:
        raise DecodeError("帧头不足 16 字节")
    version, _channel, _corr, _flags, body_len = struct.unpack(">HHIII", raw[:16])
    body = raw[16:]
    if body_len != len(body):
        raise DecodeError("头部长度与实际不符")
    if version == 0:
        return None  # 心跳帧
    fields = _parse_message(body)
    method = next(
        (v.decode("utf-8", "replace") for f, w, v in fields if f == 1 and w == 2),
        None,
    )
    if method != "titan.notifyDataLite":
        return None
    blob = next((v for f, w, v in fields if f == 10 and w == 2), None)
    if blob is None:
        return None
    if blob.startswith(b"\x1f\x8b"):
        try:
            blob = zlib.decompress(blob, 16 + zlib.MAX_WBITS)
        except zlib.error as exc:
            raise DecodeError(f"gzip 解压失败: {type(exc).__name__}") from exc
        if len(blob) > MAX_GZIP_OUTPUT:
            raise DecodeError("解压后过大")
    inner = _parse_message(blob)
    payload = next((v for f, w, v in inner if f == 6 and w == 2), None)
    if payload is None:
        return None
    try:
        return json.loads(payload.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return None


def extract_messages(notification: dict) -> list[dict]:
    """从通知 JSON 中取出聊天消息（push_data.data[].message）。"""
    if not isinstance(notification, dict):
        return []
    push_data = notification.get("push_data")
    if isinstance(push_data, str):
        try:
            push_data = json.loads(push_data)
        except json.JSONDecodeError:
            return []
    if not isinstance(push_data, dict):
        return []
    found: list[dict] = []
    for item in push_data.get("data") or []:
        if not isinstance(item, dict):
            continue
        message = item.get("message")
        if isinstance(message, dict):
            found.append(message)
    return found
