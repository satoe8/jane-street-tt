# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

from pem_host import PemHost, R

HERE = os.path.dirname(__file__)
EXAMPLES = os.path.join(HERE, "..", "examples")


def read_example(name):
    with open(os.path.join(EXAMPLES, name)) as f:
        return f.read()


async def reset(dut):
    clock = Clock(dut.clk, 20, unit="ns")   # 50 MHz
    cocotb.start_soon(clock.start())
    dut.ena.value = 1
    dut.ui_in.value = 0b010
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    return PemHost(dut)


@cocotb.test()
async def test_id_and_registers(dut):
    """Host port: read the chip ID, write and read back engine registers."""
    host = await reset(dut)
    assert await host.read_reg(R.REG_ID) == R.PEM_ID
    for sm in range(2):
        for off in (R.SM_CLKDIV, R.SM_EXECCTRL, R.SM_SHIFTCTRL, R.SM_PINCTRL0, R.SM_PINCTRL1):
            v = random.getrandbits(16)
            await host.write_reg(R.sm_reg(sm, off), v)
            got = await host.read_reg(R.sm_reg(sm, off))
            assert got == v, f"sm{sm} reg {off}: wrote {v:04x} read {got:04x}"
    # both engines start with empty FIFOs: rx_empty=1, tx_empty=1
    assert await host.read_reg(R.REG_STATUS) == 0xAA


@cocotb.test()
async def test_imem_burst(dut):
    """Host port: burst-write all 32 instruction words, burst-read them back."""
    host = await reset(dut)
    words = [random.getrandbits(16) for _ in range(32)]
    await host.write_imem(0, words)
    assert await host.read_imem(0, 32) == words
    assert await host.read_imem(10, 3) == words[10:13]


async def uart_receive(dut, pin, bit_clocks, nbytes, timeout_clocks=200000):
    """Decode 8N1 frames on uio_out[pin] (only while the pin is enabled as output)."""
    out = []
    waited = 0
    for _ in range(nbytes):
        # wait for the start bit's falling edge
        while True:
            await RisingEdge(dut.clk)
            waited += 1
            assert waited < timeout_clocks, "UART timeout"
            oe = (int(dut.uio_oe.value) >> pin) & 1
            if oe and not ((int(dut.uio_out.value) >> pin) & 1):
                break
        await ClockCycles(dut.clk, bit_clocks // 2)
        assert not ((int(dut.uio_out.value) >> pin) & 1), "start bit glitch"
        byte = 0
        for i in range(8):
            await ClockCycles(dut.clk, bit_clocks)
            byte |= ((int(dut.uio_out.value) >> pin) & 1) << i
        await ClockCycles(dut.clk, bit_clocks)
        assert (int(dut.uio_out.value) >> pin) & 1, "missing stop bit"
        out.append(byte)
    return out


@cocotb.test()
async def test_uart_tx_example(dut):
    """End to end: assemble examples/uart_tx.pem, load it over SPI, send bytes."""
    host = await reset(dut)
    src = read_example("uart_tx.pem")
    clkdiv = 4                       # 8 ticks per bit -> 32 clocks per bit
    await host.load_program(
        0, src, origin=0, clkdiv=clkdiv,
        shift=R.shiftctrl(out_shr=True),
        pin0=R.pinctrl0(out_base=0, out_count=1, set_base=0, set_count=1),
        pin1=R.pinctrl1(side_base=0),
    )
    await host.start(0b01)
    msg = b"Hi!"
    rx_task = cocotb.start_soon(uart_receive(dut, 0, 8 * clkdiv, len(msg)))
    await host.write_reg(R.sm_reg(0, R.SM_TXFIFO), *msg)
    got = bytes(await rx_task)
    assert got == msg, f"UART sent {got!r}, expected {msg!r}"


@cocotb.test()
async def test_spi_ctrl_loopback(dut):
    """End to end: SPI controller example with MOSI looped back to MISO."""
    host = await reset(dut)
    SCK, MOSI, MISO = 0, 1, 2

    async def loopback():
        while True:
            await RisingEdge(dut.clk)
            mosi = (int(dut.uio_out.value) >> MOSI) & 1
            dut.uio_in.value = mosi << MISO

    cocotb.start_soon(loopback())
    await host.load_program(
        0, read_example("spi_ctrl.pem"), origin=0, clkdiv=2,
        shift=R.shiftctrl(autopull=True, autopush=True, pull_thresh=8, push_thresh=8),
        pin0=R.pinctrl0(out_base=MOSI, out_count=1, set_base=SCK, set_count=2),
        pin1=R.pinctrl1(in_base=MISO, side_base=SCK),
    )
    await host.start(0b01)
    data = [random.getrandbits(8) for _ in range(4)]
    await host.write_reg(R.sm_reg(0, R.SM_TXFIFO), *[d << 8 for d in data])
    await ClockCycles(dut.clk, 4 * 8 * 2 * 4 + 200)
    status = await host.read_reg(R.REG_STATUS)
    assert status & 0x8 == 0, "RX FIFO is empty"
    got = await host.read_reg(R.sm_reg(0, R.SM_RXFIFO), n=len(data))
    assert [g & 0xFF for g in got] == data, f"SPI loopback got {got}, sent {data}"
    assert await host.read_reg(R.REG_STATUS) & 0x8, "RX FIFO should be empty after reading"
