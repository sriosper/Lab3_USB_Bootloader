#!/usr/bin/env python3
"""
firmware_sender.py
Send a new application image to the Project 3 USB bootloader (NUCLEO-L496ZG-P).

Usage (Windows PowerShell, from the repository root):
    python host/firmware_sender.py Lab3_Application/build/Debug/Lab3_Application.bin
    python host/firmware_sender.py app.bin --port COM7      # choose the port yourself
    python host/firmware_sender.py app.bin --dry-run        # check the file, no board needed
    python host/firmware_sender.py --list                   # show all serial ports

Protocol (from the team plan; must match bl_protocol.h on the board):
    1. Laptop -> board : 16-byte header, little-endian:
                         magic "L3BL" | length (uint32) | crc32 (uint32) | flags (uint32)
                         crc32 is 0 unless --crc is given (Bonus B); flags is always 0.
       The header must arrive on its own: data is sent only after READY.
    2. Board  -> laptop: "READY" after it has erased the 480 application pages (about 5 to 11 s).
    3. Laptop -> board : the image bytes, in chunks (256 bytes by default).
    4. Board  -> laptop: "DONE" after the last byte is written and flash is locked.
                         On any failure the board replies "ERR" instead.
    5. The user presses the blue USER button (B1); the bootloader jumps to the new application.

Exit codes: 0 success, 1 bad file, 2 serial port problem, 3 board did not answer in time,
            4 board reported an error.
"""
import argparse
import struct
import sys
import time
import zlib
from pathlib import Path

try:
    import serial                      # pyserial
    from serial.tools import list_ports
    SERIAL_TIMEOUT_ERRORS = (serial.SerialTimeoutException,)
    SERIAL_ERRORS = (serial.SerialException,)
except ImportError:                    # --dry-run and the self-test work without pyserial
    serial = None
    list_ports = None
    SERIAL_TIMEOUT_ERRORS = ()
    SERIAL_ERRORS = ()

# ---------------------------------------------------------------------------------------
# Protocol constants: keep these in sync with bl_protocol.h in Lab3_Bootloader
# ---------------------------------------------------------------------------------------
MAGIC = b"L3BL"
HEADER_FMT = "<4sIII"                  # magic, length, crc32, flags (little-endian)
HEADER_SIZE = struct.calcsize(HEADER_FMT)
APP_BASE = 0x08010000                  # application start (bootloader owns the first 64 KB)
APP_END = 0x08100000                   # end of the 1 MB flash
APP_MAX_SIZE = APP_END - APP_BASE      # 983,040 bytes = 960 KB
SRAM_START = 0x20000000
SRAM_END = 0x20050000                  # 320 KB SRAM; the initial stack pointer is usually exactly this
USB_VID = 0x0483                       # STMicroelectronics
USB_PID = 0x5740                       # CubeMX default for the CDC virtual COM port (see usbd_desc.c)
BAUD = 115200                          # ignored by USB CDC, but pyserial needs a number
DEFAULT_CHUNK = 256
READY_TIMEOUT = 30.0                   # seconds; the erase alone can take about 11 s
DONE_TIMEOUT = 10.0
WRITE_TIMEOUT = 15.0                   # per chunk; the board may pause us on purpose (flow control)

EXIT_OK, EXIT_FILE, EXIT_PORT, EXIT_TIMEOUT, EXIT_BOARD = 0, 1, 2, 3, 4


class SenderError(Exception):
    """An error with a clear message for the user and an exit code."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------------------
# Checking the image
# ---------------------------------------------------------------------------------------
def check_image(data):
    """Refuse files that cannot be a valid application linked for 0x08010000.

    Returns (initial_sp, reset_handler) read from the image's vector table.
    """
    size = len(data)
    if size == 0:
        raise SenderError("The file is empty.", EXIT_FILE)
    if size > APP_MAX_SIZE:
        raise SenderError(f"The file is {size:,} bytes, but the application area holds at most "
                          f"{APP_MAX_SIZE:,} bytes (960 KB).", EXIT_FILE)
    if size < 8:
        raise SenderError("The file is too small to contain a vector table.", EXIT_FILE)

    initial_sp, reset_handler = struct.unpack_from("<II", data, 0)

    if 0x08000000 <= reset_handler < APP_BASE:
        raise SenderError(
            f"This .bin was linked for 0x08000000 (reset handler at 0x{reset_handler:08X}). "
            "It is either the bootloader itself or an application whose linker script was not "
            "changed to ORIGIN = 0x8010000. Use the Lab3_Application build.", EXIT_FILE)
    if not APP_BASE <= reset_handler < APP_END:
        raise SenderError(
            f"Reset handler address 0x{reset_handler:08X} is outside the application area "
            f"(0x{APP_BASE:08X} to 0x{APP_END - 1:08X}). This is not a raw application image. "
            "Did you pick the .elf or .hex file instead of the .bin?", EXIT_FILE)
    if reset_handler & 1 == 0:
        raise SenderError(f"Reset handler address 0x{reset_handler:08X} has no Thumb bit; "
                          "this is not a valid Cortex-M image.", EXIT_FILE)
    if not SRAM_START < initial_sp <= SRAM_END:
        raise SenderError(f"Initial stack pointer 0x{initial_sp:08X} is not inside SRAM "
                          f"(0x{SRAM_START:08X} to 0x{SRAM_END:08X}); not a valid image.", EXIT_FILE)
    return initial_sp, reset_handler


def build_header(data, use_crc=False):
    crc = zlib.crc32(data) & 0xFFFFFFFF if use_crc else 0
    return struct.pack(HEADER_FMT, MAGIC, len(data), crc, 0)


# ---------------------------------------------------------------------------------------
# Serial port
# ---------------------------------------------------------------------------------------
def require_pyserial():
    if serial is None:
        raise SenderError("pyserial is not installed. Run:  python -m pip install pyserial", EXIT_PORT)


def list_all_ports():
    require_pyserial()
    ports = list(list_ports.comports())
    if not ports:
        print("No serial ports found.")
    for p in ports:
        ids = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "----:----"
        mark = "   <-- bootloader" if (p.vid, p.pid) == (USB_VID, USB_PID) else ""
        print(f"  {p.device:<10} {ids}  {p.description}{mark}")


def find_bootloader_port(wait_s, log):
    """Find the bootloader's COM port by its USB IDs, waiting up to wait_s seconds for it."""
    require_pyserial()
    deadline = time.monotonic() + wait_s
    announced = False
    while True:
        matches = [p for p in list_ports.comports() if (p.vid, p.pid) == (USB_VID, USB_PID)]
        if matches:
            if len(matches) > 1:
                names = ", ".join(p.device for p in matches)
                log(f"Several bootloader ports found ({names}); using {matches[0].device}. "
                    "Use --port to choose another one.")
            return matches[0].device
        if time.monotonic() >= deadline:
            raise SenderError(
                "No bootloader COM port found (USB VID 0483, PID 5740).\n"
                "  Check that the second USB cable is in the board's USB OTG port (not only the "
                "ST-LINK port),\n  press the black RESET button, and run the script again. "
                "Use --list to see all ports.", EXIT_PORT)
        if not announced:
            log("Waiting for the bootloader COM port... press the black RESET button on the board.")
            announced = True
        time.sleep(0.5)


def open_port(name):
    require_pyserial()
    try:
        return serial.Serial(name, BAUD, timeout=0.1, write_timeout=WRITE_TIMEOUT)
    except SERIAL_ERRORS as exc:
        raise SenderError(f"Could not open {name}: {exc}\n  Is another program (a serial terminal, "
                          "another copy of this script) using the port?", EXIT_PORT)


# ---------------------------------------------------------------------------------------
# Reading the board's text replies
# ---------------------------------------------------------------------------------------
class LineReader:
    """Collects bytes from the board and splits them into text lines (handles \\n and \\r\\n)."""

    def __init__(self, ser):
        self.ser = ser
        self.buf = b""
        self.lines = []

    def _fill(self):
        waiting = self.ser.in_waiting
        if waiting:
            self.buf += self.ser.read(waiting)
            while b"\n" in self.buf:
                raw, self.buf = self.buf.split(b"\n", 1)
                text = raw.decode("ascii", "replace").strip()
                if text:
                    self.lines.append(text)

    def raise_if_error(self):
        """Called during the transfer: stop at once if the board already reported an error."""
        self._fill()
        for line in self.lines:
            if line.upper().startswith("ERR"):
                raise SenderError(f"The board replied '{line}' during the transfer (a flash write "
                                  "failed or the data stopped for 3 s). Press RESET and try again.",
                                  EXIT_BOARD)

    def wait_for(self, word, timeout, log, reason, err_hint=""):
        deadline = time.monotonic() + timeout
        while True:
            self._fill()
            while self.lines:
                line = self.lines.pop(0)
                upper = line.upper()
                if upper.startswith(word):
                    return line
                if upper.startswith("ERR"):
                    raise SenderError(f"The board replied '{line}' while we waited for {word}. "
                                      f"{err_hint}".strip(), EXIT_BOARD)
                log(f"  [board] {line}")          # any other text (debug prints) is shown, not fatal
            if time.monotonic() >= deadline:
                raise SenderError(f"No {word} from the board within {timeout:.0f} s ({reason}).",
                                  EXIT_TIMEOUT)
            time.sleep(0.01)


# ---------------------------------------------------------------------------------------
# The transfer
# ---------------------------------------------------------------------------------------
def progress_bar(done, total, width=30):
    filled = int(width * done / total)
    pct = 100 * done / total
    return f"\r  [{'#' * filled}{'.' * (width - filled)}] {pct:5.1f}%  {done:,}/{total:,} bytes"


def send_firmware(ser, data, header, chunk=DEFAULT_CHUNK, ready_timeout=READY_TIMEOUT,
                  done_timeout=DONE_TIMEOUT, log=print, show_progress=True):
    """Run the whole update on an open port.

    Returns the seconds from READY to DONE (sending plus the board's flash writes)."""
    reader = LineReader(ser)
    try:
        ser.reset_input_buffer()                   # drop anything left over from earlier
        log(f"Sending header ({len(header)} bytes): {header.hex(' ')}")
        ser.write(header)
        ser.flush()

        log("Waiting for READY (the board is erasing the application area, about 5 to 11 s)...")
        t0 = time.monotonic()
        reader.wait_for("READY", ready_timeout, log, "the erase did not finish or the header was "
                        "not recognized", "The header was rejected or the erase failed. Press RESET "
                        "and try again.")
        log(f"READY after {time.monotonic() - t0:.1f} s. Sending {len(data):,} bytes...")

        t1 = time.monotonic()
        sent = 0
        last_pct = -1
        for offset in range(0, len(data), chunk):
            piece = data[offset:offset + chunk]
            ser.write(piece)
            sent += len(piece)
            reader.raise_if_error()
            pct = 100 * sent // len(data)
            if show_progress and (pct != last_pct or sent == len(data)):
                sys.stdout.write(progress_bar(sent, len(data)))
                sys.stdout.flush()
                last_pct = pct
        ser.flush()
        if show_progress:
            sys.stdout.write("\n")

        reader.wait_for("DONE", done_timeout, log, "the board did not confirm the last bytes",
                        "Writing the last bytes to flash failed. Press RESET and try again.")
        return time.monotonic() - t1          # includes the board's flash writing time
    except SERIAL_TIMEOUT_ERRORS:
        raise SenderError("The board stopped accepting data (write timed out). Press RESET and "
                          "try again.", EXIT_TIMEOUT)
    except SERIAL_ERRORS as exc:
        raise SenderError(f"Lost the connection to the board ({exc}). Was the USB cable unplugged "
                          "or the board reset?", EXIT_PORT)


# ---------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------
def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Send a Lab3_Application .bin to the USB bootloader over the virtual COM port.")
    p.add_argument("bin", nargs="?", help="path to the application .bin (linked for 0x08010000)")
    p.add_argument("--port", help="serial port, e.g. COM7 (default: find the bootloader by USB ID)")
    p.add_argument("--chunk", type=int, default=DEFAULT_CHUNK,
                   help=f"bytes per write (default {DEFAULT_CHUNK})")
    p.add_argument("--crc", action="store_true",
                   help="put the CRC-32 of the image in the header (only if Bonus B is implemented)")
    p.add_argument("--dry-run", action="store_true",
                   help="check the file and show what would be sent, without a board")
    p.add_argument("--list", action="store_true", help="list all serial ports and exit")
    p.add_argument("--wait", type=float, default=15.0,
                   help="seconds to wait for the bootloader port to appear (default 15)")
    p.add_argument("--ready-timeout", type=float, default=READY_TIMEOUT,
                   help=f"seconds to wait for READY (default {READY_TIMEOUT:.0f})")
    p.add_argument("--done-timeout", type=float, default=DONE_TIMEOUT,
                   help=f"seconds to wait for DONE (default {DONE_TIMEOUT:.0f})")
    args = p.parse_args(argv)
    if not args.list and not args.bin:
        p.error("give the path to the .bin file (or use --list)")
    if not 1 <= args.chunk <= 4096:
        p.error("--chunk must be between 1 and 4096")
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.list:
            list_all_ports()
            return EXIT_OK

        path = Path(args.bin)
        if not path.is_file():
            raise SenderError(f"File not found: {path}", EXIT_FILE)
        if path.suffix.lower() != ".bin":
            print(f"Note: '{path.name}' does not end in .bin. The bootloader needs the raw binary "
                  "image, not the .elf or .hex file.")
        data = path.read_bytes()
        initial_sp, reset_handler = check_image(data)
        header = build_header(data, args.crc)
        n_chunks = (len(data) + args.chunk - 1) // args.chunk

        print(f"File        : {path.name}  ({len(data):,} bytes)")
        print(f"Vector table: stack pointer 0x{initial_sp:08X}, reset handler 0x{reset_handler:08X}")
        print(f"CRC-32      : 0x{zlib.crc32(data) & 0xFFFFFFFF:08X}"
              f"{'  (sent in the header)' if args.crc else '  (not sent; header field is 0)'}")

        if args.dry_run:
            print(f"Header      : {header.hex(' ')}")
            print(f"Plan        : {n_chunks} chunk(s) of up to {args.chunk} bytes")
            print("Dry run: the file looks good. Nothing was sent.")
            return EXIT_OK

        port = args.port or find_bootloader_port(args.wait, print)
        print(f"Port        : {port}")
        ser = open_port(port)
        time.sleep(0.2)                    # let the USB CDC link settle after opening the port
        try:
            elapsed = send_firmware(ser, data, header, args.chunk, args.ready_timeout,
                                    args.done_timeout)
        finally:
            ser.close()

        rate = len(data) / 1024 / elapsed if elapsed > 0 else 0.0
        print(f"DONE: {len(data):,} bytes written in {elapsed:.2f} s ({rate:.1f} KB/s).")
        print("Now press the blue USER button (B1) on the board to start the new application.")
        return EXIT_OK

    except SenderError as err:
        print(f"\nERROR: {err}", file=sys.stderr)
        return err.code
    except KeyboardInterrupt:
        print("\nStopped by the user. Press RESET on the board before trying again.", file=sys.stderr)
        return EXIT_PORT


if __name__ == "__main__":
    sys.exit(main())
