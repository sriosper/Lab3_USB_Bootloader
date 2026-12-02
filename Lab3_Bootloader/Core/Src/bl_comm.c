/*
Team Member 2
USB communication with the laptop
"Make the bootloader receive a new firmware image over USB
reliably, and never hang"

note:
will use functions from bl_flash.h
*/
#include "bl_comm.h"
#include "bl_flash.h"
#include "stm32l4xx_hal.h"
#include "usb_device.h"
#include "usbd_cdc_if.h"
#include "usbd_cdc.h"
#include <string.h>


/* A single USB OUT packet is held in RAM. Do not re-arm the endpoint until
 * main() has consumed it. FS CDC normally delivers at most 64 bytes per OUT.
 * Extra capacity accommodates a larger generated receive buffer. */
#define RX_CAPACITY 2048U
#define TX_TIMEOUT_MS 3000U

extern USBD_HandleTypeDef hUsbDeviceFS;
static uint8_t rx[RX_CAPACITY];
static volatile uint32_t rx_len;
static volatile uint8_t rx_pending, rx_fault, link_reset;
static uint8_t need_rearm;
static uint8_t header[BL_COMM_HEADER_SIZE];
static uint32_t header_used, expected, last_activity;
static uint8_t flash_active;
static bl_comm_state_t state = BL_COMM_WAITING;

/* Static storage: USB CDC transmits asynchronously. Never change these bytes. */
static uint8_t ready_msg[] = "READY\n";
static uint8_t done_msg[]  = "DONE\n";
static uint8_t error_msg[] = "ERR\n";
static uint8_t *reply;
static uint16_t reply_len;
static uint32_t reply_since;

static uint32_t read_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void queue_reply(uint8_t *msg, uint16_t len)
{
    reply = msg;
    reply_len = len;
    reply_since = HAL_GetTick();
}

static void fail_transfer(void)
{
    if (flash_active) bl_flash_abort();
    flash_active = 0;
    header_used = 0;
    expected = 0;
    state = BL_COMM_ERROR;
    queue_reply(error_msg, sizeof(error_msg) - 1U);
}

/* Called from the USB interrupt. The endpoint is NOT re-armed here. */
void bl_comm_usb_rx(const uint8_t *data, uint32_t len)
{
    if (rx_pending || len > sizeof(rx)) {
        rx_fault = 1;
    } else {
        if (len) memcpy(rx, data, len);
        rx_len = len;
    }
    __DMB();
    rx_pending = 1;
}

void bl_comm_usb_reset(void)
{
    /* The USB stack owns initial endpoint arming after CDC_Init_FS. */
    rx_pending = 0;
    rx_fault = 0;
    rx_len = 0;
    link_reset = 1;
}

bl_comm_state_t bl_comm_state(void)
{
    return state;
}

uint8_t bl_comm_busy(void)
{
    return (uint8_t)(state == BL_COMM_ERASING || state == BL_COMM_RECEIVING ||
                     header_used != 0U || rx_pending || reply != NULL);
}


/* Runs exclusively in main context. Header is magic + length + CRC + flags,
 * all numeric fields little-endian. CRC is reserved for optional bonus;
 * flags must be zero (unencrypted raw binary). */
static void consume(const uint8_t *data, uint32_t len)
{
    if (len == 0U) return;
    last_activity = HAL_GetTick();

    if (state != BL_COMM_RECEIVING) {
        if (header_used == 0U) state = BL_COMM_WAITING;
        uint32_t take = BL_COMM_HEADER_SIZE - header_used;
        if (take > len) take = len;
        memcpy(header + header_used, data, take);
        header_used += take;
        if (header_used != BL_COMM_HEADER_SIZE) return;

        expected = read_le32(header + 4);
        /* Sender must wait for READY; extra bytes in header packet are invalid. */
        if (memcmp(header, "L3BL", 4) != 0 || expected < 8U ||
            expected > BL_APP_MAX_SIZE || read_le32(header + 12) != 0U ||
            len != take) {
            fail_transfer();
            return;
        }
        header_used = 0;
        state = BL_COMM_ERASING;
        flash_active = 1;
        if (bl_flash_erase_app() != BL_FLASH_OK) {
            fail_transfer();
            return;
        }
        if (link_reset) { /* Cable/reset during erase: do not announce READY. */
            bl_flash_abort();
            flash_active = 0;
            return;
        }
        state = BL_COMM_RECEIVING;
        queue_reply(ready_msg, sizeof(ready_msg) - 1U);
        return;
    }

    uint32_t written = bl_flash_bytes_written();
    if (written > expected || len > expected - written ||
        bl_flash_write(data, len) != BL_FLASH_OK) {
        fail_transfer();
        return;
    }
    if (link_reset) return;
    if (bl_flash_bytes_written() == expected) {
        if (bl_flash_finish() != BL_FLASH_OK) {
            fail_transfer();
            return;
        }
        flash_active = 0;
        state = BL_COMM_DONE;
        queue_reply(done_msg, sizeof(done_msg) - 1U);
    }
    last_activity = HAL_GetTick();
}

void bl_comm_poll(void)
{
    /* Snapshot interrupt-owned mailbox into main-owned storage. The short
     * critical section also handles USB reconnect while main is programming. */
    static uint8_t packet[RX_CAPACITY];
    uint32_t n = 0;
    uint8_t got = 0, fault = 0, reset;
    uint32_t irq = __get_PRIMASK();
    __disable_irq();
    reset = link_reset;
    link_reset = 0;
    if (rx_pending && (reply == NULL || reset)) {
        n = rx_len;
        fault = rx_fault;
        if (!fault && n) memcpy(packet, rx, n);
        rx_pending = 0;
        rx_fault = 0;
        got = 1;
    }
    __set_PRIMASK(irq);

    if (reset) {
        if (flash_active) bl_flash_abort();
        flash_active = 0;
        header_used = expected = 0;
        reply = NULL;
        need_rearm = 0;
        state = BL_COMM_WAITING;
    }

    if (got) {
        need_rearm = 1;
        if (fault) fail_transfer();
        else consume(packet, n);
    }

    /* No receive timeout while erasing or while READY is awaiting submission. */
    if (!reply && (state == BL_COMM_RECEIVING || header_used != 0U) &&
        (uint32_t)(HAL_GetTick() - last_activity) >= BL_COMM_TIMEOUT_MS) {
        fail_transfer();
    }

    /* CDC_Transmit_FS can return USBD_BUSY. Retry without blocking main(). */
    if (reply && !link_reset) {
        uint8_t result = USBD_FAIL;
        irq = __get_PRIMASK();
        __disable_irq();
        if (!link_reset && hUsbDeviceFS.dev_state == USBD_STATE_CONFIGURED)
            result = CDC_Transmit_FS(reply, reply_len);
        __set_PRIMASK(irq);
        if (result == USBD_OK) {
            reply = NULL;
            last_activity = HAL_GetTick();
        } else if ((uint32_t)(HAL_GetTick() - reply_since) >= TX_TIMEOUT_MS) {
            /* An unavailable USB link cannot carry ERR. Leave the board idle. */
            if (flash_active) bl_flash_abort();
            flash_active = 0;
            header_used = expected = 0;
            reply = NULL;
            state = BL_COMM_ERROR;
        }
    }

    /* NAK/backpressure until flash processing and reply submission finish.
     * Protect against CDC deinitialization racing the USB library call. */
    if (need_rearm && !reply) {
        irq = __get_PRIMASK();
        __disable_irq();
        if (!link_reset && hUsbDeviceFS.dev_state == USBD_STATE_CONFIGURED &&
            USBD_CDC_ReceivePacket(&hUsbDeviceFS) == USBD_OK) {
            need_rearm = 0;
        }
        __set_PRIMASK(irq);
    }
}