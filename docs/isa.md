# PEM instruction set (v0.3, draft)

Each pin engine runs 16-bit instructions from a shared 32-word instruction
memory. One instruction issues per engine tick (the tick rate is set by
`CLKDIV`). Every instruction can carry a delay and, optionally, a side-set.

```
 15   13 12        8 7                 0
+-------+-----------+-------------------+
|  op   | side/delay|     arguments     |
+-------+-----------+-------------------+
```

## Side-set and delay field (bits 12:8)

The top bits of the field are side-set, the rest are delay. The split is set
per engine in `PINCTRL1`:

- `side_count` (0..3): number of side-set pins, starting at `side_base`.
- `side_opt`: when set, the field's top bit is a side-set enable, so side-set
  can be left out on an instruction.
- `side_pindir`: side-set drives pin directions instead of values.

Side-set is applied every time the instruction is attempted, including while it
stalls, and it wins over OUT / SET / MOV on shared pins. Delay cycles are added
after the instruction completes (not while it stalls).

## Opcodes

| op  | mnemonic | arguments (bits 7:0) |
|-----|----------|----------------------|
| 000 | `JMP cond, addr` | `[7:5]` cond, `[4:0]` address |
| 001 | `WAIT pol src idx` | `[7]` polarity, `[6:5]` source, `[4:0]` index |
| 010 | `IN src, n` | `[7:5]` source, `[4:0]` bit count (0 = 16) |
| 011 | `OUT dst, n` | `[7:5]` destination, `[4:0]` bit count (0 = 16) |
| 100 | `PUSH` / `PULL` | `[7]` 1 = PULL, `[6]` iffull / ifempty, `[5]` block |
| 101 | `MOV dst, op src` | `[7:5]` destination, `[4:3]` op, `[2:0]` source |
| 110 | `IRQ mode idx` | `[6]` clear, `[5]` wait, `[2:0]` flag |
| 111 | `SET dst, value` | `[7:5]` destination, `[4:0]` value |

**JMP conditions:** 0 always, 1 `!x`, 2 `x--` (jump if X != 0, then decrement),
3 `!y`, 4 `y--`, 5 `x!=y`, 6 `pin` (the `jmp_pin` input is high), 7 `!osre`
(OSR not yet empty).

**WAIT sources:** 0 `gpio` (absolute input pin 0..15), 1 `pin` (relative to
`in_base`), 2 `irq` (flag 0..7; waiting for 1 clears the flag), 3 timed wait.

**Timed WAIT** (source 3): `wait pol pin n timeout` or `wait pol irq n timeout`.
`arg[4]` selects the IRQ form, `arg[3:0]` the pin (relative to `in_base`) or
`arg[2:0]` the flag. Every tick the condition is false, Y counts down by one;
when Y reaches 0 the engine gives up and moves on. So afterwards `jmp !y`
tells a timeout from a match (preload Y with at least 1), and with Y preloaded
to 65535, `mov x, !y` is the number of ticks spent waiting. One instruction
covers bus timeouts and clock-stretch limits (I2C, SMBus), pulse-width
measurement (IR remotes, 1-Wire, DHT sensors, PWM capture) and auto-baud.
See `examples/pulse_measure.pem`.

**IN sources:** 0 pins (from `in_base`), 1 X, 2 Y, 3 null, 6 ISR, 7 OSR.
**OUT destinations:** 0 pins, 1 X, 2 Y, 3 null, 4 pindirs, 5 PC, 6 ISR.
**MOV destinations:** 0 pins, 1 X, 2 Y, 3 CRC, 5 PC, 6 ISR, 7 OSR.
**MOV sources:** 0 pins, 1 X, 2 Y, 3 null, 4 CRC, 5 status (all ones when the TX FIFO
is empty), 6 ISR, 7 OSR. **MOV ops:** 0 none, 1 invert (`!`), 2 bit-reverse (`::`).
**SET destinations:** 0 pins, 1 X, 2 Y, 4 pindirs.

`NOP` assembles to `MOV Y, Y`.

## CRC / LFSR unit

Each engine has a 16-bit CRC register that watches the wire. `CRCCTRL` sets
the width (1..16 bits) and which bits it sees: every `OUT PINS` (the first bit
to leave the OSR, i.e. the bit on `out_base`) and / or every `IN PINS` (the bit
read from `in_base`). Each such bit steps an MSB-first LFSR:
`fb = bit ^ crc[w-1]; crc = (crc << 1) ^ (fb ? poly : 0)` (masked to w bits),
with the polynomial in `CRCPOLY` (leading term dropped, e.g. 0x1021 for
CRC-16/CCITT, 0x09 for CRC-7, 0x8005 for CRC-16/USB, 0x4599 for CAN's CRC-15).

`MOV CRC, src` sets it (`mov crc, null` or `mov crc, !null` for the usual
starting values), and `MOV dst, CRC` reads it, so a program can append a CRC
to a frame or compare a received one. The host can also read it (register +A).

It takes one bit per instruction on purpose: that is what a serial line needs,
and a 16-step chain for multi-bit shifts would have cost more logic depth than
the rest of the engine. See `examples/sd_cmd.pem` (SD-card CRC-7).

## Shift registers and FIFOs

X and Y are 16-bit scratch registers. OSR (output) and ISR (input) are 16-bit
shift registers with a bit counter. `SHIFTCTRL` sets the shift direction of
each and optional autopull / autopush at a threshold (1..16 bits).

- `OUT` with autopull: if the OSR is empty (count >= threshold), the engine
  stalls until the TX FIFO has data, refills the OSR and shifts in the same
  tick.
- `IN` with autopush: if this IN reaches the threshold, the ISR is pushed to the
  RX FIFO in the same tick (the engine stalls first if the RX FIFO is full).
- `PULL` from an empty FIFO without blocking loads X. `PUSH` to a full FIFO
  without blocking drops the data and clears the ISR.

## Planned extensions (reserved encodings)

These are the features meant to make PEM stand out on protocols it wasn't
designed for. Encodings are reserved now so the assembler and ISS stay stable.

1. **Timed WAIT**: done (see above). IN source 4 stays reserved.
2. **CRC / LFSR unit**: done (see above). OUT destination 7 stays reserved.
3. **Engine chaining**: an engine's RX FIFO can feed the next engine's TX FIFO,
   so a protocol can be split into layers (framing engine -> bit engine with
   bit stuffing / NRZI), which is what USB low-speed and CAN need.
