# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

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
    # CHAINCTRL keeps 4 bits; bit 8 (trigger pending) starts clear
    await host.write_reg(R.sm_reg(1, R.SM_CHAINCTRL), 0xFFFF)
    assert await host.read_reg(R.sm_reg(1, R.SM_CHAINCTRL)) == 0x000F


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


# ---------------- UART RX ----------------
from busmodels import I2cTarget, uart_frame_bits  # noqa: E402


@cocotb.test()
async def test_uart_rx_example(dut):
    """UART RX example: three frames in, the middle one with a bad stop bit."""
    host = await reset(dut)
    RX = 4
    clkdiv = 4
    bit_clocks = 8 * clkdiv
    dut.uio_in.value = 1 << RX
    await host.load_program(
        0, read_example("uart_rx.pem"), origin=0, clkdiv=clkdiv,
        shift=R.shiftctrl(in_shr=True),
        pin1=R.pinctrl1(in_base=RX, jmp_pin=RX),
    )
    await host.start(0b01)
    frames = [(0x55, 1), (0xA3, 0), (random.getrandbits(8), 1), (random.getrandbits(8), 1)]
    for byte, stop in frames:
        for lvl in uart_frame_bits(byte, stop) + [1, 1]:
            dut.uio_in.value = lvl << RX
            await ClockCycles(dut.clk, bit_clocks)
    await ClockCycles(dut.clk, 4 * bit_clocks)
    got = await host.read_reg(R.sm_reg(0, R.SM_RXFIFO), n=3)
    assert [g >> 8 for g in got] == [b for b, s in frames if s], f"got {[hex(g) for g in got]}"
    assert (await host.read_reg(R.REG_IRQ)) & (1 << 4), "framing error flag not raised"
    await host.write_reg(R.REG_IRQ, 1 << 4)
    assert not (await host.read_reg(R.REG_IRQ)) & (1 << 4), "IRQ flag did not clear"


# ---------------- I2C controller against a simulated target ----------------
SDA, SCL = 2, 3


async def i2c_bus(dut, target):
    """Wired-AND open-drain bus with pull-ups, joining the chip and target."""
    t_sda = t_scl = False
    while True:
        await FallingEdge(dut.clk)
        out, oe = int(dut.uio_out.value), int(dut.uio_oe.value)
        sda = int(not ((oe >> SDA & 1 and not out >> SDA & 1) or t_sda))
        scl = int(not ((oe >> SCL & 1 and not out >> SCL & 1) or t_scl))
        t_sda, t_scl = target.step(scl, sda)
        sda = int(sda and not t_sda)
        scl = int(scl and not t_scl)
        dut.uio_in.value = (sda << SDA) | (scl << SCL)


async def i2c_setup(dut, stretch=0):
    host = await reset(dut)
    target = I2cTarget(0x50, stretch=stretch)
    dut.uio_in.value = (1 << SDA) | (1 << SCL)
    cocotb.start_soon(i2c_bus(dut, target))
    await host.write_reg(R.REG_OPENDRAIN, (1 << SDA) | (1 << SCL))
    await host.load_program(
        0, read_example("i2c_ctrl.pem"), origin=0, clkdiv=3,
        pin0=R.pinctrl0(out_base=SDA, out_count=1, set_base=SDA, set_count=2),
        pin1=R.pinctrl1(in_base=SDA, side_base=SCL),
    )
    await host.start(0b01)
    return host, target


async def i2c_transfer(dut, host, words):
    results = []
    for w in words:                      # one word at a time keeps the 4-deep FIFOs simple
        await host.write_reg(R.sm_reg(0, R.SM_TXFIFO), w)
        for _ in range(100):
            await ClockCycles(dut.clk, 100)
            if not (await host.read_reg(R.REG_STATUS)) & 0x8:   # RX not empty
                break
        results.append(R.i2c_result(await host.read_reg(R.sm_reg(0, R.SM_RXFIFO))))
    return results


@cocotb.test()
async def test_i2c_write_read(dut):
    """I2C example: write two bytes to a register, read them back with a repeated START."""
    host, tgt = await i2c_setup(dut)
    data = [random.getrandbits(8) for _ in range(2)]
    res = await i2c_transfer(dut, host, [
        R.i2c_cmd(0x50 << 1, start=True), R.i2c_cmd(0x20),
        R.i2c_cmd(data[0]), R.i2c_cmd(data[1], stop=True)])
    assert all(ack for _, ack in res), f"missing ACK: {res} {tgt.log}"
    assert tgt.mem[0x20:0x22] == data
    res = await i2c_transfer(dut, host, [
        R.i2c_cmd(0x50 << 1, start=True), R.i2c_cmd(0x20),
        R.i2c_cmd((0x50 << 1) | 1, start=True),
        R.i2c_cmd(0xFF, ack_out=0), R.i2c_cmd(0xFF, ack_out=1, stop=True)])
    assert [b for b, _ in res[3:]] == data, f"read back {res} log {tgt.log}"
    assert tgt.log[-1] == "STOP"


@cocotb.test()
async def test_i2c_clock_stretch_and_nack(dut):
    """I2C example: target stretches SCL after every ACK; wrong address is NACKed."""
    host, tgt = await i2c_setup(dut, stretch=150)
    res = await i2c_transfer(dut, host, [
        R.i2c_cmd(0x50 << 1, start=True), R.i2c_cmd(0x05), R.i2c_cmd(0x5A, stop=True)])
    assert all(ack for _, ack in res) and tgt.mem[5] == 0x5A, f"{res} {tgt.log}"
    res = await i2c_transfer(dut, host, [R.i2c_cmd(0x23 << 1, start=True, stop=True)])
    assert res == [(0x23 << 1, False)], res


# ---------------- timed WAIT: pulse-width meter ----------------
@cocotb.test()
async def test_pulse_measure(dut):
    """Timed WAIT example: measure high pulses of random widths, in clock ticks."""
    host = await reset(dut)
    IN = 5
    await host.load_program(0, read_example("pulse_measure.pem"), origin=0, clkdiv=1,
                            pin1=R.pinctrl1(in_base=IN))
    await host.start(0b01)
    widths = [random.randrange(3, 400) for _ in range(4)]
    for w in widths:
        dut.uio_in.value = 1 << IN
        await ClockCycles(dut.clk, w)
        dut.uio_in.value = 0
        await ClockCycles(dut.clk, 20)
    got = await host.read_reg(R.sm_reg(0, R.SM_RXFIFO), n=4)
    for g, w in zip(got, widths):
        assert abs(g - w) <= 2, f"measured {got}, drove {widths}"
    # a pulse that never ends: the meter gives up at 65535 ticks
    dut.uio_in.value = 1 << IN
    await ClockCycles(dut.clk, 66000)
    dut.uio_in.value = 0
    await ClockCycles(dut.clk, 20)
    assert await host.read_reg(R.sm_reg(0, R.SM_RXFIFO)) == 0xFFFF


# ---------------- CRC unit: SD-card commands with CRC-7 ----------------
@cocotb.test()
async def test_sd_cmd_crc7(dut):
    """CRC example: SD commands CMD0 and CMD8 get their known CRC-7 bytes (0x95, 0x87)."""
    host = await reset(dut)
    SCK, MOSI = 0, 1
    await host.load_program(
        0, read_example("sd_cmd.pem"), origin=0, clkdiv=2,
        pin0=R.pinctrl0(out_base=MOSI, out_count=1, set_base=SCK, set_count=2),
        pin1=R.pinctrl1(side_base=SCK))
    await host.write_reg(R.sm_reg(0, R.SM_CRCPOLY), 0x09)
    await host.write_reg(R.sm_reg(0, R.SM_CRCCTRL), R.crcctrl(7, feed_out=True))
    assert await host.read_reg(R.sm_reg(0, R.SM_CRCCTRL)) == R.crcctrl(7, feed_out=True)
    await host.start(0b01)

    bits = []

    async def spi_sniffer():
        prev = 0
        while True:
            await RisingEdge(dut.clk)
            sck = int(dut.uio_out.value) >> SCK & 1
            if sck and not prev:
                bits.append(int(dut.uio_out.value) >> MOSI & 1)
            prev = sck

    cocotb.start_soon(spi_sniffer())
    for cmd, crc_byte in (([0x40, 0, 0, 0, 0], 0x95), ([0x48, 0, 0, 0x01, 0xAA], 0x87)):
        bits.clear()
        await host.write_reg(R.sm_reg(0, R.SM_TXFIFO), *[b << 8 for b in cmd[:4]])
        await host.write_reg(R.sm_reg(0, R.SM_TXFIFO), cmd[4] << 8)
        await ClockCycles(dut.clk, 6 * 8 * 4 * 2 + 200)
        got = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, 48, 8)]
        assert got == cmd + [crc_byte], f"sent {[hex(b) for b in got]}"


def crc8(byte, poly=0x07):
    crc = 0
    for k in range(8):
        fb = ((byte >> (7 - k)) & 1) ^ (crc >> 7)
        crc = ((crc << 1) & 0xFF) ^ (poly if fb else 0)
    return crc


@cocotb.test()
async def test_chain_crc_sniff_ack(dut):
    """Chaining demo: engine 0 sniffs CRC-8 frames on two input pins and hands
    each frame to engine 1 (data chain, no host); it triggers engine 1 only when
    the CRC checks out. Engine 1 shows good bytes on uio and raises an error pin
    (uo[1]) for a bad frame."""
    host = await reset(dut)
    await host.load_program(0, read_example("crc_sniff.pem"), origin=0,
                            pin1=R.pinctrl1(in_base=8))          # pin 8 = data (ui[3]), 9 = clock (ui[4])
    await host.write_reg(R.sm_reg(0, R.SM_CRCPOLY), 0x07)
    await host.write_reg(R.sm_reg(0, R.SM_CRCCTRL), R.crcctrl(8, feed_in=True))
    await host.write_reg(R.sm_reg(0, R.SM_CHAINCTRL), R.chainctrl(data=True, trig_cond=R.TRIG_IF_CRC_OK))
    await host.load_program(1, read_example("crc_ack.pem"), origin=8,
                            pin0=R.pinctrl0(out_base=0, out_count=8, set_base=8, set_count=1))
    await host.start(0b11)

    async def send(word):
        for k in range(16):
            d = (word >> (15 - k)) & 1
            host.set_input_pins(d)                # clock low, data set up
            await ClockCycles(dut.clk, 4)
            host.set_input_pins(d | 2)            # rising clock edge
            await ClockCycles(dut.clk, 4)
        host.set_input_pins(0)
        await ClockCycles(dut.clk, 60)

    def seen():
        return int(dut.uio_out.value), int(dut.uio_oe.value), (int(dut.uo_out.value) >> 1) & 1

    await send((0xA5 << 8) | crc8(0xA5))
    assert seen() == (0xA5, 0xFF, 0)
    await send((0x3C << 8) | (crc8(0x3C) ^ 0x10))    # one bit of the CRC flipped
    assert seen() == (0xA5, 0xFF, 1)
    await send((0x3C << 8) | crc8(0x3C))
    assert seen() == (0x3C, 0xFF, 0)
    # the frames went engine to engine: engine 0's RX FIFO never saw them, and
    # engine 1 took every trigger it was sent
    assert await host.read_reg(R.REG_STATUS) & 0x0F == 0x0A
    assert await host.read_reg(R.sm_reg(1, R.SM_CHAINCTRL)) & 0x100 == 0
