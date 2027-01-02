# PEM architecture (draft)

## Why this architecture

Three ways to build a reprogrammable protocol emulator in about 1 mm^2:

| | Small CPU (e.g. RV32E) + GPIO | **Pin engines with a tiny ISA (chosen)** | eFPGA / LUT fabric |
|---|---|---|---|
| Timing | software loops, jitter, tens of cycles per bit | cycle-exact, one instruction per tick, delays and side-set for free | cycle-exact |
| New protocols | anything, but slow | anything expressible as a short pin program; PIO-style machines are known to do WS2812, DVI, USB, CAN | anything that fits, but only ~100 LUTs here |
| Area | register file and ALU dominate | small; 2 engines synthesise to ~13K generic gates, so 4 fit | routing dominates |
| Toolchain | GCC exists | small assembler (done, `tools/pemasm.py`) | bitstream flow is a project in itself |
| Risk for 2.5 weeks | medium | low | high |

PEM takes the pin-engine route because cycle-exact timing and small area win
for protocols, and then adds its own features (timed waits, CRC unit, engine
chaining; see `docs/isa.md`) where PIO-style machines need help.

## Block diagram

```
 host (RP2350)                           +-------------------------+
  SCK  ui[0] --+                         |  32 x 16 instruction mem|
  CS_n ui[1] --+--> SPI target --------> +-------------------------+
  MOSI ui[2] --+    (imem + regs)          | fetch   | fetch
  MISO uo[0] <-+                      +----+----+ +-+--------+
                      TX FIFO ------->| engine 0| | engine 1 | ... (NUM_SM)
                      RX FIFO <-------|  X Y OSR| |          |
                                      +----+----+ +----+-----+
                                           | pin writes (masks)
                                      +----v------------v-----+
                                      | pin merge, open-drain  |---> uio[7:0], uo[7:1]
                                      +------------------------+<--- uio_in, ui[7:3] (2-flop sync)
```

## Pins

Engines see a 16-pin space:

| engine pin | input from | output to |
|---|---|---|
| 0..7 | `uio_in[0..7]` | `uio_out[0..7]` with `uio_oe` |
| 8..12 | `ui_in[3..7]` | `uo_out[1..5]` |
| 13..14 | (reads 0) | `uo_out[6..7]` |
| 15 | (reads 0) | (none) |

Inputs pass through a 2-flop synchroniser (2 clocks of latency). Pins set in
`OPENDRAIN` drive low when the engine writes 0 and float when it writes 1
(pindir must be 1), which is what I2C and 1-Wire need. When two engines write
the same pin in one cycle, the higher-numbered engine wins.

## Host port

SPI mode 0, MSB first, SCK up to clk/8. Each transaction is
`[cmd] [addr] [hi lo]*`:

| cmd | meaning |
|---|---|
| 0x01 | write imem from addr (auto-increment) |
| 0x02 | read imem from addr (auto-increment) |
| 0x03 | write register addr (no increment: bursts stream into a TX FIFO) |
| 0x04 | read register addr (no increment: bursts pop an RX FIFO) |

## Registers

Global (0x00..0x0F):

| addr | name | access | meaning |
|---|---|---|---|
| 0x00 | ID | R | 0xE301 |
| 0x01 | CTRL | RW | `[n]` enable engine n; write 1 to `[8+n]` to restart it (clears its state and FIFOs, PC = entry) |
| 0x02 | STATUS | R | 4 bits per engine: `{rx_empty, rx_full, tx_empty, tx_full}` |
| 0x03 | IRQ | R / W1C | shared flags 0..7 |
| 0x04 | OPENDRAIN | RW | open-drain pin mask |
| 0x05 | PINS_IN | R | synchronised input pins |
| 0x06 | PIN_OUT | R | output values |
| 0x07 | PIN_OE | R | output enables |

Per engine n at base `0x10 * (n + 1)`:

| off | name | meaning |
|---|---|---|
| +0 | TXFIFO | W: push a word (4 deep) |
| +1 | RXFIFO | R: pop a word (4 deep) |
| +2 | CLKDIV | integer tick divider (0 and 1 = every clock) |
| +3 | EXECCTRL | `[4:0]` wrap_top, `[9:5]` wrap_bottom, `[14:10]` entry PC |
| +4 | SHIFTCTRL | `[0]` OUT shifts right, `[1]` IN shifts right, `[2]` autopull, `[3]` autopush, `[7:4]` pull threshold, `[11:8]` push threshold (0 = 16) |
| +5 | PINCTRL0 | `[3:0]` out_base, `[8:4]` out_count, `[12:9]` set_base, `[15:13]` set_count |
| +6 | PINCTRL1 | `[3:0]` in_base, `[7:4]` side_base, `[9:8]` side_count, `[10]` side_pindir, `[14:11]` jmp_pin, `[15]` side_opt |
| +7 | PC | R: current PC |
| +8 | CRCPOLY | CRC polynomial (leading term dropped) |
| +9 | CRCCTRL | `[4:0]` width (0 = 16), `[5]` CRC sees OUT PINS, `[6]` CRC sees IN PINS |
| +A | CRC | R: current CRC value |
| +B | CHAINCTRL | `[0]` CHAIN_DATA (this engine's pushes go to engine n+1's TX FIFO), `[1]` a timed WAIT that gives up triggers engine n+1, `[3:2]` when IRQ NEXT fires (0 always, 1 CRC != 0, 2 CRC == 0, 3 always); R `[8]`: trigger from engine n-1 pending |

Engines form a ring for chaining: engine n feeds engine (n + 1) mod N. With
CHAIN_DATA set, engine n's PUSH / autopush goes through a one-clock link
register into the next engine's TX FIFO and stalls while that FIFO (counting a
word in flight) is full, exactly as it would on a full RX FIFO; host writes to
that TX FIFO are ignored while it is fed. Every signal between engines (link
data, link valid, trigger) starts at a flop, so no combinational path crosses
from one engine into another. A chain trigger is registered in the sender,
reaches the next engine the clock after it is sent and stays latched there
(one bit, so two triggers before it is taken count as one) until a
`WAIT 1 TRIG` takes it. The latch runs whether or not that engine is enabled,
and is cleared by reset and by restarting that engine (which also drops a word
in flight on the link into it).

## Open questions / to decide

- 2 vs 4 engines, and whether the instruction memory moves to an IHP SRAM
  macro (64+ words) once area numbers from the real flow are in.
- Fractional clock divider for exact baud rates.
- Host "exec" register to inject one instruction (handy for debug and for
  setting pins before a program starts).
