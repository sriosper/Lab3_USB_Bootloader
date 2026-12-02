
#ifndef BL_JUMP_H
#define BL_JUMP_H

#include <stdint.h>

typedef enum
{
    BL_LED_WAITING,
    BL_LED_BUSY,
    BL_LED_DONE,
    BL_LED_ERROR
} BL_LedState;

void bl_button_poll(void);
void bl_led_show(BL_LedState state);
void bl_set_update_active(uint8_t active);
uint8_t bl_app_is_valid(void);
void bl_jump_to_app(void);

#endif
