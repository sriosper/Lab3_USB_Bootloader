
#include "bl_jump.h"
#include "main.h"
#include "usb_device.h"
#include "usbd_core.h"

/* USB device instance defined in usb_device.c */
extern USBD_HandleTypeDef hUsbDeviceFS;

#define APP_START_ADDRESS  0x08010000UL
#define APP_END_ADDRESS    0x08100000UL

#define SRAM1_START        0x20000000UL
#define SRAM1_END          0x20040000UL

#define SRAM2_START        0x10000000UL
#define SRAM2_END          0x10010000UL

#define BUTTON_DEBOUNCE_MS 30U

static uint8_t updateActive = 0U;
static uint8_t lastButtonRaw = 0U;
static uint8_t stableButton = 0U;
static uint32_t lastButtonChange = 0U;

static BL_LedState currentLedState = BL_LED_WAITING;

static void bl_led_update(void);


/* Set the current bootloader LED status */
void bl_led_show(BL_LedState state)
{
    currentLedState = state;
    bl_led_update();
}


/* Update the blue and red LEDs */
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


/* Track whether a firmware update is active */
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


/* Poll and debounce the blue USER button */
void bl_button_poll(void)
{
    uint8_t buttonPressed;
    uint32_t currentTime = HAL_GetTick();

    bl_led_update();

    /* PC13 is HIGH when the USER button is pressed */
    buttonPressed =
        (HAL_GPIO_ReadPin(GPIOC, GPIO_PIN_13)
         == GPIO_PIN_SET) ? 1U : 0U;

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

            if (stableButton == 1U &&
                updateActive == 0U)
            {
                bl_jump_to_app();
            }
        }
    }
}


/* Check if a valid application is installed */
uint8_t bl_app_is_valid(void)
{
    uint32_t stackPointer;
    uint32_t resetHandler;
    uint8_t validStack = 0U;

    stackPointer =
        *(volatile uint32_t *)APP_START_ADDRESS;

    resetHandler =
        *(volatile uint32_t *)(APP_START_ADDRESS + 4U);

    /* Check if the stack pointer is inside SRAM */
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

    /* Reset Handler must use Thumb mode */
    if ((resetHandler & 1U) == 0U)
    {
        return 0U;
    }

    /* Reset Handler must point into application Flash */
    if ((resetHandler & ~1UL) < APP_START_ADDRESS ||
        (resetHandler & ~1UL) >= APP_END_ADDRESS)
    {
        return 0U;
    }

    return 1U;
}


/* Restore the application stack and branch */
/* No C instructions can run after MSP changes */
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


/* Leave the bootloader and start the application */
void bl_jump_to_app(void)
{
    uint32_t stackPointer;
    uint32_t resetHandler;

    /* Do not jump during a firmware update */
    if (updateActive != 0U)
    {
        return;
    }

    /* Check the application before starting */
    if (bl_app_is_valid() == 0U)
    {
        bl_led_show(BL_LED_ERROR);
        return;
    }

    stackPointer =
        *(volatile uint32_t *)APP_START_ADDRESS;

    resetHandler =
        *(volatile uint32_t *)(APP_START_ADDRESS + 4U);

    /* Stop USB communication */
    USBD_Stop(&hUsbDeviceFS);
    USBD_DeInit(&hUsbDeviceFS);

    /* Reset the clock configuration */
    HAL_RCC_DeInit();

    /* Disable interrupts during the handoff */
    __disable_irq();

    /* Stop SysTick */
    SysTick->CTRL = 0U;
    SysTick->LOAD = 0U;
    SysTick->VAL = 0U;

    /* Clear pending system interrupts */
    SCB->ICSR = SCB_ICSR_PENDSTCLR_Msk |
                SCB_ICSR_PENDSVCLR_Msk;

    /* Disable and clear external interrupts */
    for (uint32_t i = 0; i < 8U; i++)
    {
        NVIC->ICER[i] = 0xFFFFFFFFUL;
        NVIC->ICPR[i] = 0xFFFFFFFFUL;
    }

    /* Use the Main Stack Pointer */
    __set_CONTROL(0U);
    __ISB();

    /* Switch to the application's vector table */
    SCB->VTOR = APP_START_ADDRESS;

    __DSB();
    __ISB();

    /* Start executing the application's Reset Handler */
    bl_start_application(stackPointer, resetHandler);

    while (1)
    {
    }
}
