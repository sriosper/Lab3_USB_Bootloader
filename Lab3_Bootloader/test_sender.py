"""Member 2 USB smoke test. A valid transfer ERASES the old application."""
import argparse
import struct
import time
from pathlib import Path
import zlib
import serial

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('port', help='USB OTG CDC port, e.g. COM8')
p.add_argument('image', nargs='?', type=Path, help='Application .bin linked at 0x08010000')
p.add_argument('--mode', choices=['valid', 'bad-header', 'partial-header', 'timeout'], default='valid')
a = p.parse_args()
if a.mode in ('valid', 'timeout'):
    if a.image is None:
        p.error('image required for this mode')
    data = a.image.read_bytes()
    if not 8 <= len(data) <= 983040:
        p.error('image must be 8..983040 bytes')
    if a.mode == 'timeout' and len(data) <= 8:
        p.error('timeout test needs more than 8 bytes')
else:
    data = b'12345678'
header = struct.pack('<4sIII', b'L3BL', len(data), zlib.crc32(data), 0)
with serial.Serial(a.port, 115200, timeout=30, write_timeout=30) as s:
    time.sleep(0.2)
    s.reset_input_buffer()
    def expect(wanted):
        response = s.readline().strip()
        print('Board:', response)
        if response != wanted:
            raise SystemExit(f'Expected {wanted!r}, received {response!r}')
    if a.mode == 'bad-header':
        s.write(b'BAD!' + header[4:]); expect(b'ERR')
    elif a.mode == 'partial-header':
        s.write(header[:5]); expect(b'ERR')
    else:
        s.write(header); expect(b'READY')
        if a.mode == 'timeout':
            s.write(data[:8]); expect(b'ERR')
        else:
            for i in range(0, len(data), 256):
                s.write(data[i:i+256])
            expect(b'DONE')
    print('PASS')
