/*
Team Member 2
USB communication with the laptop
"Make the bootloader receive a new firmware image over USB
reliably, and never hang"
*/
#ifndef BL_COMM_H
#define BL_COMM_H

#include <stdint.h>

#define BL_COMM_HEADER_SIZE 16U
#define BL_COMM_TIMEOUT_MS  3000U

/* WAITING, DONE and ERROR permit a new header. ERROR is idle with a red LED. */
typedef enum {
    BL_COMM_WAITING = 0,
    BL_COMM_ERASING,
    BL_COMM_RECEIVING,
    BL_COMM_DONE,
    BL_COMM_ERROR
} bl_comm_state_t;

void bl_comm_poll(void);                 /* Call repeatedly from main(). */
bl_comm_state_t bl_comm_state(void);
uint8_t bl_comm_busy(void);              /* Member 4: do not jump when true. */

/* Call only from the generated CDC callbacks; never erase/program here. */
void bl_comm_usb_rx(const uint8_t *data, uint32_t len);
void bl_comm_usb_reset(void);             /* CDC_Init_FS and CDC_DeInit_FS. */

#endif