#!/usr/bin/env python3
"""
Self-test for firmware_sender.py. No board and no pyserial needed.

A FakeBootloader object plays the board's side of the protocol (header -> READY -> data -> DONE),
so the whole update can be checked on a laptop.

Run from the repository root:
    python host/test_firmware_sender.py
"""
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import firmware_sender as fs  # noqa: E402


def make_image(size=1001, reset=0x080101C5, sp=0x20050000):
    """A fake application image with a valid vector table. 1001 is deliberately not a multiple of 8."""
    head = struct.pack("<II", sp, reset)
    body = bytes((i * 7 + 3) & 0xFF for i in range(max(0, size - 8)))
    return (head + body)[:size]


class FakeBootloader:
    """Behaves like the board's USB CDC port as seen from pyserial.

    Mirrors bl_comm.c on the usb-comm branch: plain "ERR" replies, and the header must arrive in its
    own write (any extra bytes in the header packet are rejected)."""

    def __init__(self, mode="ok", trickle=False):
        self.mode = mode            # ok | silent | err_mid | bad_reply | chatty
        self.trickle = trickle      # hand replies out 2 bytes at a time
        self.rx = b""               # everything the laptop wrote
        self.out = b""              # bytes waiting for the laptop to read
        self.state = "WAIT_HEADER"
        self.length = 0
        self.image = b""
        self.header_crc = None
        self.closed = False
        self.writes = []            # size of every write, to check the header is sent alone

    # --- the part of the pyserial API that firmware_sender uses ---
    @property
    def in_waiting(self):
        return min(len(self.out), 2) if self.trickle else len(self.out)

    def read(self, n):
        n = min(n, self.in_waiting)
        data, self.out = self.out[:n], self.out[n:]
        return data

    def reset_input_buffer(self):
        self.out = b""

    def flush(self):
        pass

    def close(self):
        self.closed = True

    def write(self, data):
        self.rx += data
        self.writes.append(len(data))
        if self.state == "WAIT_HEADER":
            if len(self.rx) >= fs.HEADER_SIZE:
                magic, length, crc, flags = struct.unpack(fs.HEADER_FMT, self.rx[:fs.HEADER_SIZE])
                extra = self.rx[fs.HEADER_SIZE:]
                if (magic != fs.MAGIC or not 8 <= length <= fs.APP_MAX_SIZE or flags != 0
                        or extra):
                    self._reply("ERR")
                    self.state = "ERROR"
                elif self.mode != "silent":
                    if self.mode == "chatty":
                        self._reply("bootloader v1: erasing 480 pages")
                    self.length, self.header_crc = length, crc
                    self.state = "RECEIVING"
                    self._reply("READY")
        elif self.state == "RECEIVING":
            self._take(data)
        return len(data)

    def _take(self, data):
        if not data:
            return
        self.image += data
        if self.mode == "err_mid" and len(self.image) >= self.length // 2:
            self._reply("ERR")
            self.state = "ERROR"
            return
        if len(self.image) > self.length:
            self._reply("ERR")
            self.state = "ERROR"
        elif len(self.image) == self.length:
            if self.header_crc and zlib.crc32(self.image) & 0xFFFFFFFF != self.header_crc:
                self._reply("ERR")
            else:
                self._reply("DONE")
            self.state = "FINISHED"

    def _reply(self, text):
        self.out += text.encode() + b"\r\n"


def quiet(*_args, **_kw):
    pass


class SenderTests(unittest.TestCase):
    def run_update(self, board, data, use_crc=False, ready_timeout=2.0, done_timeout=2.0, chunk=256):
        header = fs.build_header(data, use_crc)
        return fs.send_firmware(board, data, header, chunk=chunk, ready_timeout=ready_timeout,
                                done_timeout=done_timeout, log=quiet, show_progress=False)

    # ---- successful transfers ----
    def test_full_update_odd_size_is_byte_exact(self):
        data = make_image(1001)
        board = FakeBootloader()
        self.run_update(board, data)
        self.assertEqual(board.state, "FINISHED")
        self.assertEqual(board.image, data)
        self.assertEqual(board.writes[0], 16)            # header sent alone, before READY

    def test_header_with_extra_bytes_is_rejected_by_board(self):
        board = FakeBootloader()
        board.write(fs.build_header(make_image(100)) + b"xx")
        self.assertEqual(board.state, "ERROR")

    def test_various_sizes_and_chunks(self):
        for size in (8, 9, 255, 256, 257, 4096, 9000):
            for chunk in (1, 64, 256, 1024):
                with self.subTest(size=size, chunk=chunk):
                    data = make_image(size)
                    board = FakeBootloader()
                    self.run_update(board, data, chunk=chunk)
                    self.assertEqual(board.image, data)

    def test_replies_split_into_pieces(self):
        data = make_image(3000)
        board = FakeBootloader(trickle=True)
        self.run_update(board, data)
        self.assertEqual(board.image, data)

    def test_extra_board_text_is_ignored(self):
        data = make_image(500)
        board = FakeBootloader(mode="chatty")
        self.run_update(board, data)
        self.assertEqual(board.image, data)

    def test_crc_is_sent_when_requested(self):
        data = make_image(2048)
        board = FakeBootloader()
        self.run_update(board, data, use_crc=True)
        self.assertEqual(board.header_crc, zlib.crc32(data) & 0xFFFFFFFF)
        self.assertEqual(board.state, "FINISHED")

    # ---- the header ----
    def test_header_layout(self):
        data = make_image(1234)
        header = fs.build_header(data)
        self.assertEqual(len(header), 16)
        self.assertEqual(header[:4], b"L3BL")
        self.assertEqual(struct.unpack("<I", header[4:8])[0], 1234)   # little-endian length
        self.assertEqual(header[8:16], bytes(8))                       # crc 0 and flags 0

    # ---- failures ----
    def test_board_error_mid_transfer_stops_the_sender(self):
        board = FakeBootloader(mode="err_mid")
        with self.assertRaises(fs.SenderError) as ctx:
            self.run_update(board, make_image(8000))
        self.assertEqual(ctx.exception.code, fs.EXIT_BOARD)
        self.assertIn("'ERR'", str(ctx.exception))

    def test_no_ready_gives_timeout(self):
        board = FakeBootloader(mode="silent")
        with self.assertRaises(fs.SenderError) as ctx:
            self.run_update(board, make_image(100), ready_timeout=0.3)
        self.assertEqual(ctx.exception.code, fs.EXIT_TIMEOUT)

    def test_crc_mismatch_reported(self):
        data = make_image(600)
        board = FakeBootloader()
        header = struct.pack(fs.HEADER_FMT, fs.MAGIC, len(data), 0x12345678, 0)  # wrong CRC
        with self.assertRaises(fs.SenderError) as ctx:
            fs.send_firmware(board, data, header, log=quiet, show_progress=False,
                             ready_timeout=1, done_timeout=1)
        self.assertEqual(ctx.exception.code, fs.EXIT_BOARD)

    # ---- file checks ----
    def test_rejects_bootloader_linked_binary(self):
        with self.assertRaises(fs.SenderError) as ctx:
            fs.check_image(make_image(500, reset=0x080001C5))
        self.assertIn("0x08000000", str(ctx.exception))

    def test_rejects_elf_or_random_file(self):
        elf_like = b"\x7fELF" + bytes(200)
        with self.assertRaises(fs.SenderError):
            fs.check_image(elf_like)

    def test_rejects_empty_and_too_large(self):
        with self.assertRaises(fs.SenderError):
            fs.check_image(b"")
        with self.assertRaises(fs.SenderError):
            fs.check_image(make_image(fs.APP_MAX_SIZE + 1))

    def test_accepts_largest_possible_image(self):
        fs.check_image(make_image(fs.APP_MAX_SIZE))

    def test_rejects_missing_thumb_bit_and_bad_stack(self):
        with self.assertRaises(fs.SenderError):
            fs.check_image(make_image(100, reset=0x080101C4))
        with self.assertRaises(fs.SenderError):
            fs.check_image(make_image(100, sp=0x30000000))

    # ---- command line ----
    def test_dry_run_from_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Lab3_Application.bin"
            path.write_bytes(make_image(1500))
            self.assertEqual(fs.main([str(path), "--dry-run"]), fs.EXIT_OK)
            bad = Path(tmp) / "bootloader.bin"
            bad.write_bytes(make_image(1500, reset=0x080001C5))
            self.assertEqual(fs.main([str(bad), "--dry-run"]), fs.EXIT_FILE)
            self.assertEqual(fs.main([str(Path(tmp) / "missing.bin"), "--dry-run"]), fs.EXIT_FILE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
