
#include "bl_jump.h"
#include "main.h"
#include "usb_device.h"
#include "usbd_core.h"

#define APP_START_ADDRESS  0x08010000UL
#define APP_END_ADDRESS    0x08100000UL

#define SRAM1_START        0x20000000UL
#define SRAM1_END          0x20040000UL

#define SRAM2_START        0x10000000UL
#define SRAM2_END          0x10010000UL

#define BUTTON_DEBOUNCE_MS 30U

static uint8_t updateActive = 0;
static uint8_t lastButtonRaw = 0;
static uint8_t stableButton = 0;
static uint32_t lastButtonChange = 0;

static BL_LedState currentLedState = BL_LED_WAITING;

static void bl_led_update(void);


/* Update the bootloader LED status */
void bl_led_show(BL_LedState state)
{
    currentLedState = state;
    bl_led_update();
}


/* Update LED outputs without blocking */
static void bl_led_update(void)
{
    uint32_t time = HAL_GetTick();
    GPIO_PinState blue = GPIO_PIN_RESET;
    GPIO_PinState red = GPIO_PIN_RESET;

    switch (currentLedState)
    {
        case BL_LED_WAITING:
            blue = GPIO_PIN_SET;
            break;

        case BL_LED_BUSY:
            if ((time / 150U) % 2U == 0U)
            {
                blue = GPIO_PIN_SET;
            }
            break;

        case BL_LED_DONE:
            if ((time / 500U) % 2U == 0U)
            {
                blue = GPIO_PIN_SET;
            }
            break;

        case BL_LED_ERROR:
            red = GPIO_PIN_SET;
            break;

        default:
            break;
    }

    HAL_GPIO_WritePin(LD2_GPIO_Port, LD2_Pin, blue);
    HAL_GPIO_WritePin(LD3_GPIO_Port, LD3_Pin, red);
}


/* Prevent jumping during a firmware update */
void bl_set_update_active(uint8_t active)
{
    if (active != 0U)
    {
        updateActive = 1U;
    }
    else
    {
        updateActive = 0U;
    }
}


/* Read the User button and debounce it */
void bl_button_poll(void)
{
    uint8_t buttonPressed;
    uint32_t currentTime = HAL_GetTick();

    bl_led_update();

    buttonPressed =
        (HAL_GPIO_ReadPin(GPIOC, GPIO_PIN_13)
         == GPIO_PIN_RESET) ? 1U : 0U;

    if (buttonPressed != lastButtonRaw)
    {
        lastButtonRaw = buttonPressed;
        lastButtonChange = currentTime;
    }

    if ((currentTime - lastButtonChange)
        >= BUTTON_DEBOUNCE_MS)
    {
        if (buttonPressed != stableButton)
        {
            stableButton = buttonPressed;

            if (stableButton == 1U && updateActive == 0U)
            {
                bl_jump_to_app();
            }
        }
    }
}


/* Check the application's vector table */
uint8_t bl_app_is_valid(void)
{
    uint32_t stackPointer;
    uint32_t resetHandler;
    uint8_t validStack = 0U;

    stackPointer =
        *(volatile uint32_t *)APP_START_ADDRESS;

    resetHandler =
        *(volatile uint32_t *)(APP_START_ADDRESS + 4U);

    if (stackPointer >= SRAM1_START &&
        stackPointer <= SRAM1_END &&
        (stackPointer & 7U) == 0U)
    {
        validStack = 1U;
    }

    if (stackPointer >= SRAM2_START &&
        stackPointer <= SRAM2_END &&
        (stackPointer & 7U) == 0U)
    {
        validStack = 1U;
    }

    if (validStack == 0U)
    {
        return 0U;
    }

    if ((resetHandler & 1U) == 0U)
    {
        return 0U;
    }

    if ((resetHandler & ~1UL) < APP_START_ADDRESS ||
        (resetHandler & ~1UL) >= APP_END_ADDRESS)
    {
        return 0U;
    }

    return 1U;
}


/* Switch stacks and branch to the Reset Handler */
/* Must not use the old C stack after changing MSP */
__attribute__((naked, noreturn))
static void bl_start_application(uint32_t stack,
                                 uint32_t entry)
{
    __asm volatile(
        "msr msp, r0 \n"
        "cpsie i     \n"
        "bx r1       \n"
    );
}


/* Leave the bootloader and run the application */
void bl_jump_to_app(void)
{
    uint32_t stackPointer;
    uint32_t resetHandler;

    if (updateActive != 0U)
    {
        return;
    }

    if (bl_app_is_valid() == 0U)
    {
        bl_led_show(BL_LED_ERROR);
        return;
    }

    stackPointer =
        *(volatile uint32_t *)APP_START_ADDRESS;

    resetHandler =
        *(volatile uint32_t *)(APP_START_ADDRESS + 4U);

    /* Stop the USB device */
    USBD_Stop(&hUsbDeviceFS);
    USBD_DeInit(&hUsbDeviceFS);

    /* Return the clock configuration to reset defaults */
    HAL_RCC_DeInit();

    /* Stop interrupts from the bootloader */
    __disable_irq();

    SysTick->CTRL = 0U;
    SysTick->LOAD = 0U;
    SysTick->VAL = 0U;

    SCB->ICSR = SCB_ICSR_PENDSTCLR_Msk |
                SCB_ICSR_PENDSVCLR_Msk;

    for (uint32_t i = 0; i < 8U; i++)
    {
        NVIC->ICER[i] = 0xFFFFFFFFUL;
        NVIC->ICPR[i] = 0xFFFFFFFFUL;
    }

    /* Use the Main Stack Pointer */
    __set_CONTROL(0U);
    __ISB();

    /* Move the vector table to the application */
    SCB->VTOR = APP_START_ADDRESS;

    __DSB();
    __ISB();

    /* Restore the application's stack and start it */
    bl_start_application(stackPointer, resetHandler);

    while (1)
    {
    }
}
