# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""Random differential test: RTL vs the golden model (tools/pemsim.py).

Each trial loads a random program and a random configuration for both engines
over the SPI host port (including chaining: data handoff into the next
engine's TX FIFO and chain triggers), preloads the TX FIFOs, then runs the
chip with random input pins and host FIFO traffic and compares every
architectural register, FIFO, IRQ flag, trigger latch and pad of the RTL
against the model on every clock.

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
        src = rng.choice([0, 1, 1, 2, 2, 3, 3, 3])
        idx = rng.randrange({0: 16, 1: 16, 2: 16, 3: 32}[src])   # src 2 idx 8..15 = chain trigger
        if src == 3 and rng.random() < 0.3:
            idx = 16 | 8                                        # timed wait on the chain trigger
        trig = (src == 2 and idx & 8) or (src == 3 and idx & 24 == 24)
        pol = 1 if (trig and rng.random() < 0.8) else rng.getrandbits(1)   # mostly take triggers
        arg = (pol << 7) | (src << 5) | idx
    elif op in (2, 3):
        arg = (rng.randrange(8) << 5) | rng.choice([1, 1, 2, 4, 8, 0, rng.randrange(32)])
    elif op == 4:
        arg = rng.getrandbits(3) << 5
    elif op == 7 and rng.random() < 0.4:
        arg = (2 << 5) | rng.randrange(1, 32)          # set y, n: feeds loops and timed waits
    elif op == 6:
        arg = rng.choice([0x00, 0x00, 0x40, 0x40, 0x20, 0x10, 0x10]) | rng.randrange(8)   # 0x10: IRQ NEXT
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
        chainctrl=rng.choice([0, rng.getrandbits(4), rng.getrandbits(4)]),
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


NUM_SM = 2
CFG_REGS = (("clkdiv", R.SM_CLKDIV), ("execctrl", R.SM_EXECCTRL),
            ("shiftctrl", R.SM_SHIFTCTRL), ("pinctrl0", R.SM_PINCTRL0),
            ("pinctrl1", R.SM_PINCTRL1), ("crcpoly", R.SM_CRCPOLY),
            ("crcctrl", R.SM_CRCCTRL), ("chainctrl", R.SM_CHAINCTRL))


def rtl_state(top, i):
    sm = top.g_sm[i].sm
    return dict(
        pc=int(sm.pc.value), x=int(sm.x.value), y=int(sm.y.value),
        osr=int(sm.osr.value), isr=int(sm.isr.value),
        osr_cnt=int(sm.osr_cnt.value), isr_cnt=int(sm.isr_cnt.value),
        delay=int(sm.delay_cnt.value), div_cnt=int(sm.div_cnt.value),
        irq_armed=int(sm.irq_armed.value), crc=int(sm.crc.value),
        trig_pend=int(sm.trig_pend.value), trig_q=int(sm.trig_q.value),
    )


def rtl_all(top, dut):
    got = {}
    for i in range(NUM_SM):
        g = top.g_sm[i]
        for k, v in rtl_state(top, i).items():
            got[f"{k}{i}"] = v
        got[f"link{i}"] = int(g.lnk_d.value) if int(g.lnk_v.value) else None
        got[f"tx_n{i}"] = int(g.txf.count.value)
        got[f"rx_n{i}"] = int(g.rxf.count.value)
        if got[f"tx_n{i}"]:
            got[f"tx_head{i}"] = int(g.txf.dout.value)
        if got[f"rx_n{i}"]:
            got[f"rx_head{i}"] = int(g.rxf.dout.value)
    got.update(irq=int(top.irq_flags.value), pin_out=int(top.pin_out.value),
               pin_oe=int(top.pin_oe.value),
               uio_out=int(dut.uio_out.value), uio_oe=int(dut.uio_oe.value),
               uo_hi=int(dut.uo_out.value) >> 1)
    return got


def model_all(chip):
    exp = {}
    for i in range(NUM_SM):
        for k, v in chip.sm[i].state().items():
            exp[f"{k}{i}"] = v
        exp[f"link{i}"] = chip.link[i]
        exp[f"tx_n{i}"] = len(chip.tx[i].items)
        exp[f"rx_n{i}"] = len(chip.rx[i].items)
        if chip.tx[i].items:
            exp[f"tx_head{i}"] = chip.tx[i].head
        if chip.rx[i].items:
            exp[f"rx_head{i}"] = chip.rx[i].head
    uio_out, uio_oe, uo_hi = chip.pads()
    exp.update(irq=chip.irq, pin_out=chip.pin_out, pin_oe=chip.pin_oe,
               uio_out=uio_out, uio_oe=uio_oe, uo_hi=uo_hi)
    return exp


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
        cfgs = [random_config(rng, n_words) for _ in range(NUM_SM)]
        od = rng.choice([0, 0, rng.getrandbits(16)])
        tx_words = [[rng.getrandbits(16) for _ in range(rng.randrange(5))] for _ in range(NUM_SM)]
        en_mask = rng.choice([3, 3, 3, 1, 2])

        # program the chip: stop + restart both engines first (flushes FIFOs)
        await host.write_reg(R.REG_CTRL, 0x0300)
        await host.write_imem(0, words)
        for i in range(NUM_SM):
            for name, off in CFG_REGS:
                await host.write_reg(R.sm_reg(i, off), cfgs[i][name])
        await host.write_reg(R.REG_OPENDRAIN, od)
        await host.write_reg(R.REG_CTRL, 0x0300)     # restart again with the new entry PCs
        await host.write_reg(R.REG_IRQ, 0xFF)        # clear IRQ flags
        for i in range(NUM_SM):
            if tx_words[i]:
                await host.write_reg(R.sm_reg(i, R.SM_TXFIFO), *tx_words[i])

        # build the model in the same state
        chip = PemChip(num_sm=NUM_SM)
        chip.imem[:] = words
        for i in range(NUM_SM):
            c = chip.sm[i].cfg
            for name, _ in CFG_REGS:
                setattr(c, name, cfgs[i][name])
            chip.restart(i)
        chip.od_mask = od
        for i in range(NUM_SM):
            for w in tx_words[i]:
                chip.host_tx_push(i, w)
        await FallingEdge(dut.clk)
        chip.pin_out = int(top.pin_out.value)
        chip.pin_oe = int(top.pin_oe.value)
        start_got, start_exp = rtl_all(top, dut), model_all(chip)
        assert start_got == start_exp, f"trial {trial}: start state differs " + str(
            {k: (start_got.get(k), start_exp.get(k)) for k in set(start_got) | set(start_exp)
             if start_got.get(k) != start_exp.get(k)})
        host.set_input_pins(rng.getrandbits(5))
        dut.uio_in.value = rng.getrandbits(8)
        # enable the engines over SPI in the background; the model follows the
        # RTL's enable bits, so the comparison runs through the host write too
        for i in range(NUM_SM):
            chip.sm[i].enabled = False
        stop = {"flag": False}

        async def host_traffic():
            # enable the engines, then push / pop FIFO words at random times
            await host.write_reg(R.REG_CTRL, en_mask)
            while not stop["flag"]:
                await ClockCycles(dut.clk, rng.randrange(1, 200))
                if stop["flag"]:
                    break
                i = rng.randrange(NUM_SM)
                if rng.random() < 0.5:
                    await host.write_reg(R.sm_reg(i, R.SM_TXFIFO),
                                         *[rng.getrandbits(16) for _ in range(rng.randrange(1, 4))])
                else:
                    await host.read_reg(R.sm_reg(i, R.SM_RXFIFO), n=rng.randrange(1, 3))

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
            got, exp = rtl_all(top, dut), model_all(chip)
            # the one-hot fetch select must always match the program counter,
            # and the fetched word must be the one at pc
            for i in range(NUM_SM):
                g = top.g_sm[i]
                pc = got[f"pc{i}"]
                assert int(g.sm.pc_oh.value) == 1 << pc, f"trial {trial} cycle {cyc}: pc_oh{i} out of step"
                assert int(g.instr.value) == chip.imem[pc], f"trial {trial} cycle {cyc}: engine {i} fetched the wrong word"
            if got != exp:
                diff = {k: (got.get(k), exp.get(k)) for k in set(got) | set(exp) if got.get(k) != exp.get(k)}
                mismatches.append((cyc, diff))
                break
            # model step with this cycle's inputs
            en = int(top.sm_enable.value)
            host_push = []
            for i in range(NUM_SM):
                chip.sm[i].enabled = bool((en >> i) & 1)
                g = top.g_sm[i]
                if int(g.host_tx_wr.value):
                    host_push.append((i, int(top.h_wr_data.value)))
            host_pop = [i for i in range(NUM_SM) if int(top.g_sm[i].rxf.pop.value)]
            chip.step(int(top.pins_in.value))
            # host FIFO traffic lands on the same clock edge as the engines'
            for i, v in host_push:
                chip.host_tx_push(i, v)
            for i in host_pop:
                chip.rx[i].pop()
        driver.cancel()
        stop["flag"] = True
        await FallingEdge(dut.clk)
        await writer
        if mismatches:
            cyc, diff = mismatches[0]
            prog = " ".join(f"{w:04x}" for w in words)
            raise AssertionError(
                f"seed {seed} trial {trial} cycle {cyc}: RTL != model {diff}\n"
                f"  program: {prog}\n  configs: {cfgs} od={od:04x} tx={tx_words} en={en_mask}")
        for i in range(NUM_SM):
            coverage.update(chip.sm[i].cov)
        await host.write_reg(R.REG_CTRL, 0x0000)
    for k in sorted(coverage):
        dut._log.info(f"  coverage {k:34s} {coverage[k]}")
    dut._log.info(f"{TRIALS} random programs x {CYCLES} cycles matched the model")
