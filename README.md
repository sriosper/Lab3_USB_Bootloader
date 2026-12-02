# Project 3: USB Bootloader 

ECGR 4101/5101 Advanced Embedded Systems, Dr. Shu · NUCLEO-L496ZG-P

A custom bootloader that lives in the first 64 KB of flash and updates the application over USB.
After the bootloader is flashed once with the ST-LINK, every new application is sent from a laptop
with a Python script over the board's USB virtual COM port, written into flash at `0x08010000`, and
started by pressing the blue USER button.

**Demo video:** TODO: YouTube link (***Unlisted*** - Anatoly list here!!!)

## Team 11

| Member | Name | Student ID | Part |
|---|---|---|---|
| 1 | Sorayda Rios Perez | 801500626 | Project setup, memory layout, flash scripts, integration |
| 2 | David Ojo | 801126859 | USB communication and update protocol (Requirement 1) |
| 3 | Adam Funak | 801345600 | Flash erase and programming driver (Requirement 2) |
| 4 | Anatoly Zelepouga | 801236217 | USER button, status LEDs, jump to the application (Requirement 4) |
| 5 | Mohammadmilad Sayyad | 801419978 | Python sender, README, video (Requirement 3) |

## Repository layout

```
Lab3_Bootloader/            Bootloader (linked at 0x08000000, 64 KB)
  Core/Src/bl_comm.c          USB update protocol (Member 2)
  Core/Src/bl_flash.c         Flash erase and programming (Member 3)
  Core/Src/bl_jump.c          USER button, LEDs, jump to the application (Member 4)
  USB_DEVICE/App/usbd_cdc_if.c  USB CDC callbacks (USER CODE blocks call bl_comm)
  test_sender.py              Member 2's USB smoke test (valid, bad header, timeout cases)
Lab3_Application/           Blink application (linked at 0x08010000, 960 KB)
  Core/Src/main.c             FAST_BLINK 0 = slow blink, 1 = fast blink
host/
  firmware_sender.py          Sends a new application to the bootloader (Member 5)
  test_firmware_sender.py     Self-test of the sender against a simulated bootloader
scripts/
  flash_bootloader.ps1        ST-LINK: writes a bootloader image at 0x08000000
  flash_application.ps1       ST-LINK: writes an application image at 0x08010000
```

## Memory map

| Region | Address range | Size | Flash pages |
|---|---|---|---|
| Bootloader | `0x08000000` to `0x0800FFFF` | 64 KB | Bank 1, pages 0 to 31 |
| Application, part 1 | `0x08010000` to `0x0807FFFF` | 448 KB | Bank 1, pages 32 to 255 |
| Application, part 2 | `0x08080000` to `0x080FFFFF` | 512 KB | Bank 2, pages 0 to 255 |

Flash pages are 2 KB, so the application area is exactly 480 pages (960 KB). The bootloader's
linker script uses `FLASH ORIGIN = 0x8000000, LENGTH = 64K`; the application's uses
`FLASH ORIGIN = 0x8010000, LENGTH = 960K`.

## How to build, flash and update

<!-- TODO(Member 1): confirm the build output paths -->
1. **Build both projects** in VS Code (STM32Cube extension, CMake). The application's CMake post-build
   step also writes `Lab3_Application/build/Debug/Lab3_Application.bin`. Build the application twice:
   with `#define FAST_BLINK 0` (slow) and with `FAST_BLINK 1` (fast), and keep both `.bin` files.
2. **Flash the bootloader once with the ST-LINK** (first USB cable, ST-LINK port):
   `.\scripts\flash_bootloader.ps1 <bootloader image>`
3. **Flash the slow application once with the ST-LINK** at `0x08010000`:
   `.\scripts\flash_application.ps1 <slow Lab3_Application.bin>`
4. Connect the **second USB cable to the board's USB OTG port** and press the black RESET button. The
   bootloader starts and the laptop shows a new COM port.
5. Press the blue USER button: the bootloader starts the application (LD1 blinks slowly).
6. **Update over USB:** press RESET, then run

   ```powershell
   python -m pip install pyserial          # once
   python host\firmware_sender.py <fast Lab3_Application.bin>
   ```

   Wait for `DONE`, then press the blue USER button. LD1 now blinks fast. Repeat with another build
   to update again; the ST-LINK is no longer needed.

## Design

### 1. How the bootloader enters update mode (Member 2)

After every reset the bootloader starts its USB CDC device, appears on the laptop as a virtual COM
port, and waits in the `WAITING` state. It never waits for USB data with no way out: the blue USER
button always launches the installed application instead.

An update starts only when a valid 16-byte header arrives on its own: the magic value `"L3BL"`, the
image length (8 to 983,040 bytes), a CRC field and a flags field that must be 0, all little-endian.
Anything else (a wrong magic, a bad length, or data bytes sent in the same packet as the header) is
answered with `ERR`, so stray bytes or a wrong tool can never start an erase. Because the header
carries the exact length, the bootloader knows where the image ends without assuming a fixed size:
it compares the number of bytes accepted by the flash driver with the length and replies `DONE` when
they match. If no data arrives for 3 seconds during a transfer, or the USB link is reset, the
transfer is aborted. The `WAITING`, `DONE` and `ERROR` states all accept a new header, so a second
update works without pressing RESET.

### 2. How the firmware is received and written to flash (Members 2 and 3)

**Receiving (Member 2).** USB packets of up to 64 bytes arrive in `CDC_Receive_FS()`, which runs in
interrupt context. It only copies the packet into a one-packet mailbox (`bl_comm_usb_rx`) and does not
re-arm the USB endpoint. `bl_comm_poll()`, called from the main loop, takes the packet, hands it to
the flash driver, and only then re-arms the endpoint with `USBD_CDC_ReceivePacket()`. Until then the
USB hardware answers the laptop with NAK, so the laptop is paused automatically and data can never
arrive faster than flash can store it. No flash work ever runs inside the interrupt. Replies
(`READY`, `DONE`, `ERR`) are sent with `CDC_Transmit_FS()`, retried without blocking while the USB
stack is busy.

**Writing (Member 3).** When a valid header arrives, `bl_flash_erase_app()` unlocks the flash, clears
stale error flags, and erases exactly the 480 application pages. The flash has two banks of 256 pages
and the HAL numbers pages per bank, so the erase is two calls: Bank 1 pages 32 to 255 and Bank 2
pages 0 to 255. (A single call starting at page 32 would wrap around and erase the bootloader itself.)
It refuses to erase if the banks are swapped, and afterwards checks that every word of the
application area reads `0xFFFFFFFF`. Only then does the bootloader reply `READY`.

`bl_flash_write()` collects the incoming bytes into an 8-byte buffer and programs each full double
word with `HAL_FLASH_Program(FLASH_TYPEPROGRAM_DOUBLEWORD, ...)` from `0x08010000` upward, reading
both words back to verify them. A hard guard refuses any address below `0x08010000` or past the end
of flash. The first double word (the application's initial stack pointer and reset handler address)
is held back in RAM. `bl_flash_finish()` pads any last 1 to 7 bytes with `0xFF` (the erased value),
writes them, writes the held-back first double word last, and locks the flash. If a transfer is
interrupted, the vector table is never written, so the half-written image can never be launched.

### 3. How the button-triggered jump works (Member 4)

<!-- TODO(Member 4): check against bl_jump.c and edit freely -->
The USER button (B1, PC13) is debounced and ignored while an erase or transfer is running
(`bl_comm_busy()`). Before jumping, the bootloader checks the application's vector table: the word at
`0x08010000` (initial stack pointer) must point into SRAM and the word at `0x08010004` (reset handler)
must point into the application area with the Thumb bit set. Erased flash fails this check, so the
bootloader never jumps into an empty or unfinished image.

The jump then puts back everything the application expects to find in its reset state: USB is
stopped (`USBD_DeInit`) so no USB interrupt fires inside the application; the clock returns to the
4 MHz reset clock (`HAL_RCC_DeInit`), because the application's `SystemClock_Config()` is empty and
its 1 ms tick assumes the reset clock; SysTick is stopped and all NVIC enable and pending bits are
cleared. Finally `SCB->VTOR` is set to `0x08010000` so interrupts use the application's vector table,
the main stack pointer is loaded from `0x08010000`, interrupts are re-enabled, and the bootloader
calls the reset handler from `0x08010004`. The correct blink rate in the video shows that this works:
`HAL_Delay()` in the application depends on its own SysTick handler, the moved vector table, and the
reset clock.

### 4. How the Python script communicates with the bootloader (Member 5)

`host/firmware_sender.py` uses pyserial.

1. **Find the port.** Without `--port`, the script looks for the USB IDs of the bootloader's virtual
   COM port (VID `0x0483`, PID `0x5740`, the values in `usbd_desc.c`). This avoids picking the
   ST-LINK's own COM port by mistake. If the port is not there yet (the board was just reset), it
   waits up to 15 seconds.
2. **Check the file.** The `.bin` is read in binary mode and checked before anything is sent: the size
   must be between 8 bytes and 960 KB, the first word (initial stack pointer) must be inside SRAM, and
   the second word (reset handler) must point inside `0x08010000` to `0x080FFFFF` with the Thumb bit
   set. This refuses the bootloader's own `.bin`, an application whose linker script was not changed,
   and `.elf` or `.hex` files given by mistake.
3. **Signal the start and the size.** The script sends the 16-byte header on its own, little-endian:

   | Offset | Size | Field | Value |
   |---|---|---|---|
   | 0 | 4 | magic | ASCII `L3BL` |
   | 4 | 4 | length | image size in bytes |
   | 8 | 4 | crc32 | CRC-32 of the image with `--crc`, otherwise 0 |
   | 12 | 4 | flags | 0 |

4. **Wait for the erase.** The board replies `READY` only after erasing and blank-checking the 480
   application pages, which takes several seconds, so the script waits up to 30 seconds. No image
   byte is sent before `READY`.
5. **Send the image with pacing.** The image is written in 256-byte chunks with a progress bar. The
   pacing comes from USB flow control: the bootloader re-arms its USB endpoint only after each packet
   is written to flash, so the next write simply waits. No sleeps are needed. If the board replies
   `ERR` during the transfer, the script stops at once.
6. **Signal the end.** The board knows the end from the length in the header. After the last byte it
   replies `DONE`; the script waits up to 10 seconds for it, prints the size and the time, and asks the
   user to press the USER button.

Every failure prints a clear message and returns a non-zero exit code: 1 bad file, 2 serial port
problem, 3 board did not answer in time, 4 board replied `ERR`.

```powershell
python host\firmware_sender.py app.bin --dry-run     # check the file and show the header, no board
python host\firmware_sender.py --list                # list all serial ports with their USB IDs
python host\firmware_sender.py app.bin --port COM7   # choose the port manually
python host\test_firmware_sender.py                  # self-test against a simulated bootloader
```

## Update protocol summary

| Step | Direction | Message |
|---|---|---|
| 1 | laptop → board | 16-byte header on its own (`L3BL`, length, crc32, flags) |
| 2 | board → laptop | `READY` after the erase, or `ERR` |
| 3 | laptop → board | the image bytes |
| 4 | board → laptop | `DONE`, or `ERR` |
| 5 | user | press the USER button: jump to `0x08010000` |

<!-- TODO(Member 4): describe the bootloader LED patterns here -->

## Testing

<!-- TODO(Member 1): tick these on the final version of main -->
- [ ] Bootloader only (application area erased): the USER button does not jump.
- [ ] Slow application flashed with ST-LINK: the USER button starts it, LD1 toggles every 500 ms.
- [ ] Update over USB to the fast build: `DONE`, USER button, LD1 toggles every 100 ms.
- [ ] Second update over USB back to the slow build, without the ST-LINK.
- [ ] Member 2's `test_sender.py`: bad header, partial header and timeout cases all answer `ERR`.
- [ ] USB cable pulled during a transfer: no jump into a half-written image; the retry works.
- [ ] Wrong file (bootloader `.bin`, `.elf`): refused by `firmware_sender.py` before sending.
- [x] `host/test_firmware_sender.py`: 16 tests pass against a simulated bootloader that behaves like
      `bl_comm.c` (plain `ERR` replies, header must arrive on its own).
