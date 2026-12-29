"""Short audio samples built in code with the standard library (design gate #927 v3 §7).

Each builder writes the container structure a length reader looks at; payloads are
silence or filler, so the files are structurally valid but not meant to sound like
anything. Not a test module: the name does not start with ``test_``.
"""

from __future__ import annotations

import io
import struct
import wave

# --- WAV -------------------------------------------------------------------------------

WAV_RATE = 8000


def wav(seconds: float, rate: int = WAV_RATE) -> bytes:
    """RIFF/WAVE, `fmt ` chunk (PCM, mono, 16 bit), `data` chunk of silence."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(bytes(2 * round(seconds * rate)))
    return buffer.getvalue()


def _wav_fmt(rate: int) -> bytes:
    # format 1 (PCM), 1 channel, sample rate, byte rate, block align 2, 16 bits per sample.
    return b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)


def wav_claiming(data_size: int, actual: bytes = b"", rate: int = WAV_RATE) -> bytes:
    """WAV whose `data` chunk header declares `data_size` bytes but carries only `actual`.

    The length a reader derives is data_size / (rate * 2) seconds, whatever follows.
    """
    chunks = _wav_fmt(rate) + b"data" + struct.pack("<I", data_size) + actual
    return b"RIFF" + struct.pack("<I", 4 + 24 + 8 + data_size) + b"WAVE" + chunks


def wav_header_only(rate: int = WAV_RATE) -> bytes:
    """RIFF/WAVE and the `fmt ` chunk, no `data` chunk: nothing to measure."""
    return b"RIFF" + struct.pack("<I", 4 + 24) + b"WAVE" + _wav_fmt(rate)


# --- FLAC ------------------------------------------------------------------------------

FLAC_RATE = 8000
FLAC_BLOCK = 4000


def _crc8(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def _crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x8005) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _flac_frame(number: int, samples: int) -> bytes:
    # 0xFFF8: sync code, fixed block size. 0x74: block size in 16 bits at the end of the
    # header (0111), 8 kHz (0100). 0x08: mono (0000), 16 bits per sample (100).
    # Frame number, UTF-8 coded (one byte below 128), then block size - 1 and CRC-8.
    header = bytes([0xFF, 0xF8, 0x74, 0x08, number]) + struct.pack(">H", samples - 1)
    header += bytes([_crc8(header)])
    # One CONSTANT subframe (type byte 0x00) whose 16-bit value is 0: silence. CRC-16 last.
    frame = header + b"\x00" + b"\x00\x00"
    return frame + struct.pack(">H", _crc16(frame))


def flac(seconds: float) -> bytes:
    """`fLaC`, a last-block STREAMINFO with the total sample count, then CONSTANT frames."""
    total = round(seconds * FLAC_RATE)
    # min/max block size, min/max frame size (0: unknown), then 20 bits sample rate,
    # 3 bits channels - 1, 5 bits bits per sample - 1, 36 bits total samples; MD5 unknown.
    packed = FLAC_RATE << 44 | 0 << 41 | 15 << 36 | total
    streaminfo = (
        struct.pack(">HH", FLAC_BLOCK, FLAC_BLOCK)
        + bytes(6)
        + packed.to_bytes(8, "big")
        + bytes(16)
    )
    # Block header: last-block flag with type 0 (STREAMINFO), 24-bit length.
    metadata = b"\x80" + len(streaminfo).to_bytes(3, "big") + streaminfo
    sizes = [FLAC_BLOCK] * (total // FLAC_BLOCK) + (
        [total % FLAC_BLOCK] if total % FLAC_BLOCK else []
    )
    frames = b"".join(_flac_frame(number, size) for number, size in enumerate(sizes))
    return b"fLaC" + metadata + frames


# --- Ogg Opus --------------------------------------------------------------------------

OPUS_PRE_SKIP = 312
OPUS_PACKET_SAMPLES = 960  # 20 ms at 48 kHz
_OGG_BOS = 0x02
_OGG_EOS = 0x04


def _ogg_crc_table() -> list[int]:
    table = []
    for index in range(256):
        crc = index << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
        table.append(crc & 0xFFFFFFFF)
    return table


_OGG_CRC = _ogg_crc_table()


def _ogg_crc(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _OGG_CRC[(crc >> 24) ^ byte]
    return crc


def _ogg_page(packets: list[bytes], granule: int, sequence: int, flags: int) -> bytes:
    # Page header: "OggS", version 0, flags, granule position (samples decoded by the end of
    # this page), stream serial, page sequence, CRC (zero while computing), segment count,
    # then the lacing table: each packet as runs of 255 ending in a value below 255.
    lacing = bytearray()
    for packet in packets:
        lacing += b"\xff" * (len(packet) // 255) + bytes([len(packet) % 255])
    header = struct.pack("<4sBBqIIIB", b"OggS", 0, flags, granule, 0x0ACE, sequence, 0, len(lacing))
    page = header + bytes(lacing) + b"".join(packets)
    return page[:22] + struct.pack("<I", _ogg_crc(page)) + page[26:]


def ogg_opus_pages(packet_count: int, packets_per_page: int, packet_size: int = 1) -> list[bytes]:
    """Ogg Opus as a list of pages: OpusHead page, OpusTags page, then audio pages.

    Every audio packet is 20 ms: TOC byte 0xF8 (config 31, CELT full band 20 ms, mono, one
    frame) followed by filler. The last page carries the end-of-stream flag. Length is
    (last granule - pre-skip) / 48000 seconds.
    """
    # OpusHead: version 1, 1 channel, pre-skip, input rate 48 kHz, gain 0, mapping family 0.
    head = b"OpusHead" + struct.pack("<BBHIhB", 1, 1, OPUS_PRE_SKIP, 48000, 0, 0)
    vendor = b"acuven-tests"
    # OpusTags: vendor string and zero user comments.
    tags = b"OpusTags" + struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", 0)
    pages = [_ogg_page([head], 0, 0, _OGG_BOS), _ogg_page([tags], 0, 1, 0)]
    packet = b"\xf8" + bytes(packet_size - 1)
    written = 0
    while written < packet_count:
        count = min(packets_per_page, packet_count - written)
        written += count
        flags = _OGG_EOS if written == packet_count else 0
        granule = written * OPUS_PACKET_SAMPLES
        pages.append(_ogg_page([packet] * count, granule, len(pages), flags))
    return pages


def ogg_opus(seconds: float) -> bytes:
    """Short Ogg Opus: 50 packets (one second) per page."""
    return b"".join(ogg_opus_pages(round(seconds * 50), 50))


def whatsapp_like_opus_pages() -> list[bytes]:
    """Many small pages like a phone voice note: one 80-byte 20 ms packet per page.

    732 packets (14.64 s) make 734 pages and about 79 KB, more than one 64 KB Ogg page
    window, so a reader that looks for the last page from the end has to search.
    """
    return ogg_opus_pages(732, 1, packet_size=80)


WHATSAPP_LIKE_SECONDS = 14.64


# --- MP3 -------------------------------------------------------------------------------

# Frame header: sync 0xFFF, MPEG-1 (11), Layer III (01), no CRC -> 0xFF 0xFB; 128 kbit/s
# (1001), 48 kHz (01), no padding -> 0x94; mono, no emphasis -> 0xC0. Length is
# 144 * 128000 / 48000 = 384 bytes, holding 1152 samples (24 ms). Zero side information and
# main data decode to silence.
_MP3_FRAME = bytes([0xFF, 0xFB, 0x94, 0xC0]) + bytes(380)
MP3_FRAME_SECONDS = 1152 / 48000


def _syncsafe(value: int) -> bytes:
    return bytes([value >> 21 & 0x7F, value >> 14 & 0x7F, value >> 7 & 0x7F, value & 0x7F])


def id3_tag(title: bytes = b"voice") -> bytes:
    """ID3v2.4 tag with one TIT2 frame (text encoding 3, UTF-8); sizes are syncsafe."""
    text = b"\x03" + title
    frame = b"TIT2" + _syncsafe(len(text)) + b"\x00\x00" + text
    return b"ID3\x04\x00\x00" + _syncsafe(len(frame)) + frame


def mp3(frames: int, tag: bytes | None = None) -> bytes:
    """Constant-bitrate MP3 frames, optionally after an ID3v2 tag."""
    return (tag or b"") + _MP3_FRAME * frames


# --- MP4 / M4A -------------------------------------------------------------------------


def _box(kind: bytes, payload: bytes) -> bytes:
    # Box header: 32-bit size including the header, then the four-character type.
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def mp4_ftyp(brand: bytes = b"M4A ") -> bytes:
    """`ftyp`: major brand, minor version 0, compatible brands."""
    return _box(b"ftyp", brand + struct.pack(">I", 0) + brand + b"mp42isom")


def m4a(seconds: float, brand: bytes = b"M4A ") -> bytes:
    """`ftyp`, `moov` holding only `mvhd` (version 0) with the length, and a small `mdat`."""
    timescale = 1000
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    mvhd = _box(
        b"mvhd",
        # version 0, flags, creation and modification time, timescale, duration
        struct.pack(">B3xIIII", 0, 0, 0, timescale, round(seconds * timescale))
        # rate 1.0, volume 1.0, reserved
        + struct.pack(">IH10x", 0x00010000, 0x0100)
        + matrix
        + bytes(24)  # pre_defined
        + struct.pack(">I", 2),  # next track id
    )
    return mp4_ftyp(brand) + _box(b"moov", mvhd) + _box(b"mdat", bytes(64))


# --- Rejected formats ------------------------------------------------------------------


def adts_aac(frames: int) -> bytes:
    """Raw AAC: ADTS frames. Sync 0xFFF, MPEG-4, layer 00, no CRC -> 0xFF 0xF1; AAC LC,
    44.1 kHz, mono; frame length 16 including the 7-byte header; buffer fullness 0x7FF."""
    length = 16
    header = bytes(
        [
            0xFF,
            0xF1,
            0x50,
            0x40 | length >> 11,
            length >> 3 & 0xFF,
            (length & 0x07) << 5 | 0x1F,
            0xFC,
        ]
    )
    return (header + bytes(length - 7)) * frames


def webm() -> bytes:
    """EBML header (0x1A45DFA3) holding DocType "webm"."""
    doctype = b"\x42\x82\x84webm"
    return b"\x1a\x45\xdf\xa3" + bytes([0x80 | len(doctype)]) + doctype


def amr() -> bytes:
    """AMR-NB magic and one empty (NO_DATA) frame."""
    return b"#!AMR\n" + b"\x7c"
