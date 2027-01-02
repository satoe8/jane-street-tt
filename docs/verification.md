# Verification (living document)

This becomes the verification section of the write-up.

## Layers

| layer | what it checks | where |
|---|---|---|
| Golden model | a cycle-accurate Python model of the engines, FIFOs, IRQ flags, pin merge and open-drain pads, written from `docs/isa.md`, not from the RTL | `tools/pemsim.py` |
| Model unit tests | the model and assembler run every example program (UART TX / RX, SPI loopback, I2C against the target model) | `tools/test_pemsim.py` (pytest) |
| Bus reference models | an I2C register target (ACK / NACK, repeated START, clock stretching) and UART frame helpers, sampled once per clock so the same code drives model tests and RTL tests | `tools/busmodels.py` |
| Directed RTL tests | host port (ID, registers, imem bursts) and end-to-end protocol examples over the real SPI host port: UART TX and RX (with a framing error), SPI loopback, I2C write / read-back, clock stretching and NACK, SD-card CRC-7, pulse capture, and a two-engine chain (CRC-8 sniffer handing frames and verdicts to a responder) | `test/test.py` (cocotb) |
| Random differential test | random programs + random configuration of both engines (including chaining: data handoff, backpressure, IRQ NEXT, timeout triggers, trigger waits) + random enable masks + random input pins + random host FIFO traffic; RTL and model compared on every clock: for each engine PC, X, Y, OSR, ISR, both counters, delay, divider, IRQ state, CRC, trigger latch, FIFO levels and heads; plus IRQ flags, pin registers and pads; and that each engine fetched `imem[pc]` | `test/test_random.py` (cocotb) |
| Gate-level simulation | the pin-level cocotb tests on the hardened netlist (the random test needs internal register names, so it runs on RTL only) | GitHub `gl_test` job |
| Planned | formal checks (SymbiYosys) on the FIFO and host port; protocol tests against independent reference models | |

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
- **One-hot instruction fetch.** The worst post-route path at the slow corner
  started at the program counter: each PC bit steered 256 mux selects through
  chains of weak fanout buffers (about 1 ns slew per stage) before the
  instruction even reached decode. Each engine now keeps a one-hot copy of its
  PC, and the fetch is a single AND-OR level (`instr = OR(imem[k] & pc_oh[k])`).
  Behaviour is unchanged cycle for cycle; the random test checks every clock
  that `pc_oh == 1 << pc` and that the fetched word is the model's `imem[pc]`.
  Yosys mapping to IHP cells gave 6% fewer gates.
- **Clock target is 40 MHz for now.** The demo board divides 120 MHz by an
  integer, so 60 MHz or 40 MHz. Worst-case (slow corner) results after routing:
  53 MHz at a 20 ns target before the reset fix, 47 MHz at a 16.7 ns target,
  and 49.4 MHz with the one-hot fetch. LibreLane's post-CTS resizer reported no
  setup violations even with a 3 ns extra margin, because its placement-based
  wire estimates were far shorter than the routed wires; that margin also left
  hold violations at the fast corner. Listing all corners in `PNR_CORNERS`
  stops this LibreLane version with STA-0103. So the design targets 40 MHz
  (25 ns), which it meets with room to spare, and 60 MHz stays an open item.
- **Registered links between engines.** The first chaining builds dropped the
  slow-corner result at 40 MHz from 44.8 MHz to 33.4 and 31.8 MHz, and the
  pre-layout estimate from 136 to 117 MHz. Chaining had added paths that
  started in one engine's decode (its push, its trigger) and ended in flops
  next to another engine (the next TX FIFO, the trigger latch), combined there
  with that engine's own late signals. Now the push and the trigger are
  registered on the way out (a one-clock link for data, a trigger flop), so
  every signal between engines starts at a flop. Triggers keep their one-clock
  latency (the receiver reads its latch OR the sender's trigger flop); chained
  data lands one clock later, with the word in flight counted toward the FIFO's
  4 words. The model and the random test follow, and the random test also
  compares the link register and trigger flops every clock.
- **Hold margin 0.3 ns.** The build with the one-hot fetch met setup at 40 MHz
  (44.8 MHz worst case) but ended with 9 hold violations at the fast corner:
  hold buffers are placed before routing, from estimated wires. The hold slack
  margins in `src/config.json` went from 0.1 / 0.05 ns to 0.3 / 0.15 ns, as the
  Tiny Tapeout template suggests for hold violations.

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
