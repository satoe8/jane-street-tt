<!---
This file generates the Tiny Tapeout datasheet page.
-->

## How it works

PEM is a reprogrammable protocol emulator. Small pin engines run 16-bit
instructions from a shared instruction memory with cycle-exact timing, so a
short program can speak UART, SPI, I2C or a protocol nobody planned for. A host
loads programs and moves data over an SPI port. See `docs/architecture.md` and
`docs/isa.md` in the repository.

## How to test

From the demo board's RP2350: hold CS_n (ui[1]) low and send SPI mode 0 bytes
on SCK (ui[0]) / MOSI (ui[2]), reading MISO on uo[0]. Read register 0x00; it
returns 0xE301. Then assemble `examples/uart_tx.pem` with `tools/pemasm.py`,
load it, configure engine 0 and push bytes to its TX FIFO; they come out as
UART on uio[0].

## External hardware

None required. I2C needs pull-up resistors on the bus pins (on a Pmod).
