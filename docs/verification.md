# Verification (living document)

This becomes the verification section of the write-up.

## Layers

| layer | what it checks | where |
|---|---|---|
| Golden model | a cycle-accurate Python model of the engines, FIFOs, IRQ flags, pin merge and open-drain pads, written from `docs/isa.md`, not from the RTL | `tools/pemsim.py` |
| Model unit tests | the model and assembler run every example program (UART TX / RX, SPI loopback, I2C against the target model) | `tools/test_pemsim.py` (pytest) |
| Bus reference models | an I2C register target (ACK / NACK, repeated START, clock stretching) and UART frame helpers, sampled once per clock so the same code drives model tests and RTL tests | `tools/busmodels.py` |
| Directed RTL tests | host port (ID, registers, imem bursts) and end-to-end protocol examples over the real SPI host port: UART TX and RX (with a framing error), SPI loopback, I2C write / read-back, clock stretching and NACK | `test/test.py` (cocotb) |
| Random differential test | random programs + random configuration + random input pins + random host FIFO traffic; RTL and model compared on every clock: PC, X, Y, OSR, ISR, both counters, delay, divider, IRQ state, FIFO levels and heads, pin registers and pads | `test/test_random.py` (cocotb) |
| Gate-level simulation | the pin-level cocotb tests on the hardened netlist (the random test needs internal register names, so it runs on RTL only) | GitHub `gl_test` job |
| Planned | formal checks (SymbiYosys) on the FIFO and host port; two-engine random runs; protocol tests against independent reference models | |

Reproduce a random run: `cd test && make TESTCASE=test_random_programs RANDOM_SEED=12 RANDOM_TRIALS=100 RANDOM_CYCLES=4000`.

## Bugs found

| # | found by | bug | fix |
|---|---|---|---|
| 1 | random differential test (seed 1, trial 2) | with 3 side-set pins, the RTL dropped the third side-set bit (`side_raw[1:0]` instead of `[2:0]`) | widen to 3 bits |
| 2 | random differential test (seed 1, trial 4) | OUT from an empty OSR with 16 bits: the 5-bit counter sum 16 + 16 wrapped to 0, so the OSR looked full again | 6-bit sum, saturate at 16 |
| 3 | random differential test (seed 12) | reading an empty RX FIFO returned uninitialised memory (X in simulation, garbage in silicon) instead of 0 as documented | read mux returns 0 when empty |
| 4 | gate-level test on GitHub (first builds with the timed wait and CRC) | the instruction memory and FIFO storage had no reset. In the hardened netlist, unknown instruction bits leaked through restructured logic into the pin register of a disabled engine, so `uo_out[2]` went unknown two cycles after reset. RTL simulation can't show this, because an `if (issue)` in RTL blocks the unknowns. Traced by walking the unknown back through the netlist, cell by cell, to `imem[0][6]` | reset every storage flop (instruction memory, FIFO storage, pin synchronisers), so no flop is unknown after reset, whatever the synthesis tool does with the logic. The gate-level suite passes on a Yosys netlist mapped to the IHP cells |

## Design decisions the tools drove

- **CRC takes one bit per instruction.** The first version fed every bit of a
  multi-bit OUT / IN through the LFSR in one clock. Yosys showed it grew the
  2-engine design from about 12.9K to 18.9K generic cells and the longest logic
  path from roughly 80 to 204 levels, too deep for 60 MHz. Feeding one bit per
  instruction (what a serial line needs) brought it back to 14.2K cells and 81
  levels. The model and docs changed with it, and the random test re-checked it.

## Coverage

The model counts functional events during random runs (opcodes executed and
stalled, autopull / autopush, FIFO traffic, jumps taken, wraps, side-set, PC
written by OUT/MOV) and the test prints them. A 100 x 4000-cycle run (seed 11)
saw every opcode execute and stall, and about 230 FIFO pops and 220 pushes.

The random generator pairs half of the timed waits with a fresh Y budget, so
both outcomes (matched and timed out) show up hundreds of times per run.

Known gaps to close: IRQ handshakes between two engines (only engine 0 runs in
random tests), pin conflicts between engines, restart while running, and
CLKDIV changes while running.
