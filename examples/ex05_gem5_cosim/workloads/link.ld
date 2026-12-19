ENTRY(_start)

SECTIONS {
    . = 0x1000;
    .text : {
        *(.text.start)
        *(.text*)
    }
    .rodata : ALIGN(64) {
        *(.rodata*)
    }
    .data : ALIGN(64) {
        *(.data*)
    }
    .bss : ALIGN(64) {
        *(.bss*)
        *(COMMON)
    }
}
