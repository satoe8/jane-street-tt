# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""Random differential test: RTL vs the golden model (tools/pemsim.py).

Each trial loads a random program and random configuration into engine 0 over
the SPI host port, preloads its TX FIFO, then runs the chip with random input
pins and compares every architectural register, FIFO, IRQ flag and pad of the
RTL against the model on every clock.

    make TESTCASE=test_random_programs RANDOM_TRIALS=200 RANDOM_CYCLES=3000
    RANDOM_SEED=1234 make ...     # reproduce a failing run
"""
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, ReadOnly, RisingEdge

from pem_host import PemHost, R
from pemsim import PemChip

TRIALS = int(os.environ.get("RANDOM_TRIALS", "40"))
CYCLES = int(os.environ.get("RANDOM_CYCLES", "1500"))


def random_instr(rng, n_words):
    """Mostly well-formed instructions with small delays, some raw noise."""
    if rng.random() < 0.15:
        return rng.getrandbits(16)
    op = rng.choice([0, 0, 1, 2, 2, 3, 3, 4, 4, 5, 6, 7, 7])
    field = rng.choice([0, 0, 0, rng.getrandbits(5)])
    if op == 0:
        arg = (rng.randrange(8) << 5) | rng.randrange(n_words)
    elif op == 1:
        src = rng.choice([0, 1, 1, 2, 3, 3])
        arg = (rng.getrandbits(1) << 7) | (src << 5) | rng.randrange({0: 16, 1: 16, 2: 8, 3: 32}[src])
    elif op in (2, 3):
        arg = (rng.randrange(8) << 5) | rng.choice([1, 1, 2, 4, 8, 0, rng.randrange(32)])
    elif op == 4:
        arg = rng.getrandbits(3) << 5
    elif op == 7 and rng.random() < 0.4:
        arg = (2 << 5) | rng.randrange(1, 32)          # set y, n: feeds loops and timed waits
    elif op == 6:
        arg = rng.choice([0x00, 0x00, 0x40, 0x40, 0x20]) | rng.randrange(8)
    else:
        arg = rng.getrandbits(8)
    return (op << 13) | (field << 8) | arg


def random_config(rng, n_words):
    wb = rng.randrange(n_words)
    wt = rng.randrange(wb, n_words)
    return dict(
        clkdiv=rng.choice([0, 1, 1, 1, 2, 3, rng.randrange(1, 9)]),
        execctrl=R.execctrl(wt, wb, entry=rng.randrange(n_words)),
        shiftctrl=rng.getrandbits(12),
        pinctrl0=rng.getrandbits(16),
        pinctrl1=rng.getrandbits(16),
        crcpoly=rng.getrandbits(16),
        crcctrl=rng.getrandbits(7),
    )


async def reset(dut):
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())
    dut.ena.value = 1
    dut.ui_in.value = 0b010
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    return PemHost(dut, half_period=4)


def rtl_state(top):
    sm = top.g_sm[0].sm
    return dict(
        pc=int(sm.pc.value), x=int(sm.x.value), y=int(sm.y.value),
        osr=int(sm.osr.value), isr=int(sm.isr.value),
        osr_cnt=int(sm.osr_cnt.value), isr_cnt=int(sm.isr_cnt.value),
        delay=int(sm.delay_cnt.value), div_cnt=int(sm.div_cnt.value),
        irq_armed=int(sm.irq_armed.value), crc=int(sm.crc.value),
    )


@cocotb.test()
async def test_random_programs(dut):
    seed = int(os.environ.get("RANDOM_SEED", random.randrange(1 << 30)))
    dut._log.info(f"RANDOM_SEED={seed} trials={TRIALS} cycles={CYCLES}")
    rng = random.Random(seed)
    host = await reset(dut)
    top = dut.user_project
    coverage = __import__('collections').Counter()

    for trial in range(TRIALS):
        n_words = rng.randrange(2, 33)
        words = [random_instr(rng, n_words) for _ in range(32)]   # fill all of imem
        for i in range(1, 32):     # give half the timed waits a fresh Y budget
            if words[i] >> 13 == 1 and (words[i] >> 5) & 3 == 3 and rng.random() < 0.5:
                words[i - 1] = (7 << 13) | (2 << 5) | rng.randrange(1, 32)
        cfg = random_config(rng, n_words)
        od = rng.choice([0, 0, rng.getrandbits(16)])
        tx_words = [rng.getrandbits(16) for _ in range(rng.randrange(5))]

        # program the chip: stop + restart engine 0 first (flushes its FIFOs)
        await host.write_reg(R.REG_CTRL, 0x0100)
        await host.write_imem(0, words)
        for name, off in (("clkdiv", R.SM_CLKDIV), ("execctrl", R.SM_EXECCTRL),
                          ("shiftctrl", R.SM_SHIFTCTRL), ("pinctrl0", R.SM_PINCTRL0),
                          ("pinctrl1", R.SM_PINCTRL1), ("crcpoly", R.SM_CRCPOLY),
                          ("crcctrl", R.SM_CRCCTRL)):
            await host.write_reg(R.sm_reg(0, off), cfg[name])
        await host.write_reg(R.REG_OPENDRAIN, od)
        await host.write_reg(R.REG_CTRL, 0x0100)     # restart again with the new entry PC
        await host.write_reg(R.REG_IRQ, 0xFF)        # clear IRQ flags
        if tx_words:
            await host.write_reg(R.sm_reg(0, R.SM_TXFIFO), *tx_words)

        # build the model in the same state
        chip = PemChip(num_sm=2)
        chip.imem[:] = words
        c = chip.sm[0].cfg
        c.clkdiv, c.execctrl, c.shiftctrl = cfg["clkdiv"], cfg["execctrl"], cfg["shiftctrl"]
        c.pinctrl0, c.pinctrl1 = cfg["pinctrl0"], cfg["pinctrl1"]
        c.crcpoly, c.crcctrl = cfg["crcpoly"], cfg["crcctrl"]
        chip.restart(0)
        chip.od_mask = od
        for w in tx_words:
            chip.tx[0].push(w)
        await FallingEdge(dut.clk)
        chip.pin_out = int(top.pin_out.value)
        chip.pin_oe = int(top.pin_oe.value)
        assert rtl_state(top) == chip.sm[0].state(), f"trial {trial}: start state differs"
        host.set_input_pins(rng.getrandbits(5))
        dut.uio_in.value = rng.getrandbits(8)
        # enable engine 0 over SPI in the background; the model follows the
        # RTL's enable bit, so the comparison runs through the host write too
        chip.sm[0].enabled = False
        stop = {"flag": False}

        async def host_traffic():
            # enable the engine, then push / pop FIFO words at random times
            await host.write_reg(R.REG_CTRL, 0x0001)
            while not stop["flag"]:
                await ClockCycles(dut.clk, rng.randrange(1, 200))
                if stop["flag"]:
                    break
                if rng.random() < 0.5:
                    await host.write_reg(R.sm_reg(0, R.SM_TXFIFO),
                                         *[rng.getrandbits(16) for _ in range(rng.randrange(1, 4))])
                else:
                    await host.read_reg(R.sm_reg(0, R.SM_RXFIFO), n=rng.randrange(1, 3))

        writer = cocotb.start_soon(host_traffic())

        async def drive_pins():
            while True:
                await FallingEdge(dut.clk)
                if rng.random() < 0.3:
                    dut.uio_in.value = rng.getrandbits(8)
                if rng.random() < 0.1:
                    host.set_input_pins(rng.getrandbits(5))

        driver = cocotb.start_soon(drive_pins())
        mismatches = []
        for cyc in range(CYCLES):
            await RisingEdge(dut.clk)
            await ReadOnly()
            got = rtl_state(top)
            exp = chip.sm[0].state()
            # the one-hot fetch select must always match the program counter,
            # and the fetched word must be the one at pc
            sm = top.g_sm[0].sm
            assert int(sm.pc_oh.value) == 1 << got["pc"], f"trial {trial} cycle {cyc}: pc_oh out of step"
            assert int(sm.instr.value) == chip.imem[got["pc"]], f"trial {trial} cycle {cyc}: wrong word fetched"
            got.update(irq=int(top.irq_flags.value), pin_out=int(top.pin_out.value),
                       pin_oe=int(top.pin_oe.value),
                       uio_out=int(dut.uio_out.value), uio_oe=int(dut.uio_oe.value),
                       uo_hi=int(dut.uo_out.value) >> 1,
                       tx_n=int(top.g_sm[0].txf.count.value),
                       rx_n=int(top.g_sm[0].rxf.count.value))
            uio_out, uio_oe, uo_hi = chip.pads()
            exp.update(irq=chip.irq, pin_out=chip.pin_out, pin_oe=chip.pin_oe,
                       uio_out=uio_out, uio_oe=uio_oe, uo_hi=uo_hi,
                       tx_n=len(chip.tx[0].items), rx_n=len(chip.rx[0].items))
            if got["rx_n"]:
                got["rx_head"] = int(top.g_sm[0].rxf.dout.value)
            if exp["rx_n"]:
                exp["rx_head"] = chip.rx[0].head
            if got != exp:
                diff = {k: (got.get(k), exp.get(k)) for k in set(got) | set(exp) if got.get(k) != exp.get(k)}
                mismatches.append((cyc, diff))
                break
            # model step with this cycle's inputs
            chip.sm[0].enabled = bool(int(top.sm_enable.value) & 1)
            host_push = int(top.g_sm[0].txf.push.value) == 1
            host_din = int(top.g_sm[0].txf.din.value) if host_push else 0
            host_pop = int(top.g_sm[0].rxf.pop.value) == 1
            chip.step(int(top.pins_in.value))
            # host FIFO traffic lands on the same clock edge as the engine's
            if host_push:
                chip.tx[0].push(host_din)
            if host_pop:
                chip.rx[0].pop()
        driver.cancel()
        stop["flag"] = True
        await FallingEdge(dut.clk)
        await writer
        if mismatches:
            cyc, diff = mismatches[0]
            prog = " ".join(f"{w:04x}" for w in words)
            raise AssertionError(
                f"seed {seed} trial {trial} cycle {cyc}: RTL != model {diff}\n"
                f"  program: {prog}\n  config: {cfg} od={od:04x} tx={tx_words}")
        coverage.update(chip.sm[0].cov)
        await host.write_reg(R.REG_CTRL, 0x0000)
    for k in sorted(coverage):
        dut._log.info(f"  coverage {k:34s} {coverage[k]}")
    dut._log.info(f"{TRIALS} random programs x {CYCLES} cycles matched the model")
