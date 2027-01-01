![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# PEM: a reprogrammable protocol emulator ASIC

Entry for the [Jane Street x Tiny Tapeout Protocol Emulator competition](https://tinytapeout.com/competitions/jane-street-tt-protocol-emulator/),
built on IHP 130nm (CMOS5L) in 8x4 Tiny Tapeout tiles.

PEM is a set of small pin engines with their own 16-bit instruction set. Each
engine runs a short program with cycle-exact timing, so the same chip can speak
UART, SPI, I2C, and protocols it was never designed for. A host loads programs
over SPI.

> Status: early. 2 engines, core ISA, SPI host port, assembler, a golden
> model, UART TX and SPI controller examples, and a random differential test
> against the model (it has found 3 bugs so far, see `docs/verification.md`).

## Quick start

```
pip install -r test/requirements.txt pytest   # cocotb; also needs Icarus Verilog
(cd tools && python3 -m pytest)                # model + assembler tests
cd test && make                                # RTL tests, incl. random vs model
python3 tools/pemasm.py examples/uart_tx.pem
```

## Write-up outline (to fill in before submission)

1. **Overview**: what PEM is, a block diagram, one example program.
2. **Why this architecture**: CPU vs pin engines vs eFPGA, and the choice
   (`docs/architecture.md`).
3. **Instruction set**: summary with a link to `docs/isa.md`.
4. **What makes PEM different**: timed waits and pulse capture, CRC / LFSR
   unit, engine chaining; each with a protocol it unlocks.
5. **Protocols demonstrated**: UART, SPI, I2C, plus the "unplanned" ones,
   each with program, configuration and a waveform.
6. **Toolchain**: assembler, register helpers, host driver, RP2350 script.
7. **Verification** (weighted heavily):
   - golden-model ISS and random-program differential testing
   - protocol-level tests with independent reference models
   - formal checks on FIFOs and the host port
   - gate-level simulation of the hardened netlist
   - coverage, and the bugs each method found
8. **Physical design**: utilisation, timing at 50 MHz, precheck.
9. **Using the chip on the demo board**: pin map, host protocol, bring-up steps.
10. **Limitations and future work**.
11. **Use of AI tools**: what was AI-assisted and how it was checked.

## Repository layout

| path | contents |
|---|---|
| `src/` | RTL: `project.v` (top), `pem_sm.v` (engine), `pem_host_spi.v`, `pem_fifo.v` |
| `test/` | cocotb tests and the SPI host driver |
| `tools/` | `pemasm.py` assembler, `pemsim.py` golden model, `pemregs.py` register map |
| `examples/` | protocol programs (`.pem`) |
| `docs/` | architecture, ISA, plan, datasheet page |
