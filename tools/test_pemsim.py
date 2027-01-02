# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the golden model and assembler (run: python3 -m pytest tools)."""
import os

import pemregs as R
from pemasm import assemble
from pemsim import PemChip, bitrev16, rotl16, rotr16

EX = os.path.join(os.path.dirname(__file__), "..", "examples")


def load(chip, sm, name, origin=0, **cfg):
    with open(os.path.join(EX, name)) as f:
        prog = assemble(f.read())
    words, wb, wt = prog.relocated(origin)
    chip.imem[origin:origin + len(words)] = words
    c = chip.sm[sm].cfg
    c.clkdiv = cfg.get("clkdiv", 1)
    c.execctrl = R.execctrl(wt, wb, entry=origin)
    c.shiftctrl = cfg.get("shift", 0)
    c.pinctrl0 = cfg.get("pin0", 0)
    c.pinctrl1 = cfg.get("pin1", 0) | (prog.side_count << 8) | (int(prog.side_opt) << 15) \
        | (int(prog.side_pindirs) << 10)
    chip.restart(sm)
    chip.sm[sm].enabled = True
    return prog


def test_helpers():
    assert rotl16(0x8001, 1) == 0x0003
    assert rotr16(0x0003, 1) == 0x8001
    assert bitrev16(0x0001) == 0x8000


def test_uart_tx_model():
    chip = PemChip()
    load(chip, 0, "uart_tx.pem", clkdiv=2, shift=R.shiftctrl(out_shr=True),
         pin0=R.pinctrl0(out_base=0, out_count=1, set_base=0, set_count=1))
    for b in b"OK":
        chip.tx[0].push(b)
    wave = []
    for _ in range(2 * 16 * 11 + 200):
        chip.step(0)
        wave.append(chip.pin_out & 1 if chip.pin_oe & 1 else 1)
    # decode 8N1 at 16 clocks per bit
    out, i = [], 0
    while i < len(wave) and len(out) < 2:
        if wave[i] == 0:
            byte = sum(wave[i + 8 + 16 * (k + 1)] << k for k in range(8))
            assert wave[i + 8 + 16 * 9] == 1
            out.append(byte)
            i += 16 * 10
        else:
            i += 1
    assert bytes(out) == b"OK"


def test_spi_loopback_model():
    chip = PemChip()
    load(chip, 0, "spi_ctrl.pem", clkdiv=1,
         shift=R.shiftctrl(autopull=True, autopush=True, pull_thresh=8, push_thresh=8),
         pin0=R.pinctrl0(out_base=1, out_count=1, set_base=0, set_count=2),
         pin1=R.pinctrl1(in_base=2, side_base=0))
    data = [0xA5, 0x3C, 0xFF]
    for d in data:
        chip.tx[0].push(d << 8)
    for _ in range(400):
        mosi = (chip.pin_out >> 1) & 1
        chip.step(mosi << 2)
    assert [v & 0xFF for v in chip.rx[0].items] == data


def test_assembler_rejects_bad_input():
    import pytest
    from pemasm import AsmError
    with pytest.raises(AsmError):
        assemble("set x, 40")
    with pytest.raises(AsmError):
        assemble(".side_set 1\n nop")         # side value required
    with pytest.raises(AsmError):
        assemble("jmp nowhere")


# ---------------- UART RX and I2C on the model ----------------
from busmodels import I2cTarget, uart_frame_bits  # noqa: E402

SDA, SCL = 2, 3


def test_uart_rx_model():
    chip = PemChip()
    load(chip, 0, "uart_rx.pem", clkdiv=1, shift=R.shiftctrl(in_shr=True),
         pin1=R.pinctrl1(in_base=0, jmp_pin=0))
    bits_per = 8
    line = [1] * 20
    for b, stop in ((0x55, 1), (0xA3, 0), (0x0F, 1)):     # middle frame has a bad stop bit
        line += uart_frame_bits(b, stop) + [1] * 3
    line += [1] * 40
    wave = [lvl for lvl in line for _ in range(bits_per)]
    for lvl in wave:
        chip.step(lvl)
    assert [w >> 8 for w in chip.rx[0].items] == [0x55, 0x0F]
    assert chip.irq & (1 << 4)


def run_i2c(chip, target, cycles):
    for _ in range(cycles):
        out, oe, _ = chip.pads()
        t_sda, t_scl = target.cur
        sda = int(not ((oe >> SDA & 1 and not out >> SDA & 1) or t_sda))
        scl = int(not ((oe >> SCL & 1 and not out >> SCL & 1) or t_scl))
        target.cur = target.step(scl, sda)
        chip.step((sda << SDA) | (scl << SCL))


def i2c_chip():
    chip = PemChip()
    load(chip, 0, "i2c_ctrl.pem", clkdiv=2,
         pin0=R.pinctrl0(out_base=SDA, out_count=1, set_base=SDA, set_count=2),
         pin1=R.pinctrl1(in_base=SDA, side_base=SCL))
    chip.od_mask = (1 << SDA) | (1 << SCL)
    return chip


def i2c_transfer(chip, target, words):
    """Push command words (draining results as we go), return results."""
    results = []
    for w in words:
        chip.tx[0].push(w)
        run_i2c(chip, target, 600)
        while chip.rx[0].items:
            results.append(R.i2c_result(chip.rx[0].pop()))
    return results


def test_i2c_write_then_read_model():
    for stretch in (0, 25):
        chip, tgt = i2c_chip(), I2cTarget(0x50, stretch=stretch)
        tgt.cur = (False, False)
        run_i2c(chip, tgt, 50)
        res = i2c_transfer(chip, tgt, [
            R.i2c_cmd(0x50 << 1, start=True), R.i2c_cmd(0x10),
            R.i2c_cmd(0xDE), R.i2c_cmd(0xAD, stop=True)])
        assert all(ack for _, ack in res), res
        assert tgt.mem[0x10:0x12] == [0xDE, 0xAD]
        res = i2c_transfer(chip, tgt, [
            R.i2c_cmd(0x50 << 1, start=True), R.i2c_cmd(0x10),
            R.i2c_cmd((0x50 << 1) | 1, start=True),
            R.i2c_cmd(0xFF, ack_out=0), R.i2c_cmd(0xFF, ack_out=1, stop=True)])
        assert [b for b, _ in res[3:]] == [0xDE, 0xAD], (res, tgt.log)
        assert tgt.log[-1] == "STOP"


def test_i2c_nack_model():
    chip, tgt = i2c_chip(), I2cTarget(0x50)
    tgt.cur = (False, False)
    res = i2c_transfer(chip, tgt, [R.i2c_cmd(0x23 << 1, start=True, stop=True)])
    assert res == [((0x23 << 1) , False)]


# ---------------- timed WAIT ----------------
def test_timed_wait_semantics():
    from pemasm import assemble as asm
    chip = PemChip()
    prog = asm("""
        set y, 10
        wait 1 pin 0 timeout     ; pin stays low: gives up with Y = 0
        mov isr, y
        push
        set y, 20
        wait 1 pin 0 timeout     ; pin goes high after a few ticks: Y > 0
        mov isr, y
        push
    end:
        jmp end
    """)
    chip.imem[:len(prog.words)] = prog.words
    chip.sm[0].cfg.execctrl = R.execctrl(31, 0, 0)
    chip.restart(0)
    chip.sm[0].enabled = True
    for cyc in range(60):
        chip.step(1 if cyc >= 20 else 0)
    first, second = chip.rx[0].items
    assert first == 0
    assert 0 < second < 20


def test_timed_wait_irq():
    from pemasm import assemble as asm
    prog = asm("""
        set y, 31
        wait 1 irq 2 timeout
        mov isr, y
        push
    end:
        jmp end
    """)
    chip = PemChip()
    chip.imem[:len(prog.words)] = prog.words
    chip.sm[0].cfg.execctrl = R.execctrl(31, 0, 0)
    chip.restart(0)
    chip.sm[0].enabled = True
    for cyc in range(40):
        if cyc == 10:
            chip.irq |= 1 << 2          # another engine raises flag 2
        chip.step(0)
    assert 0 < chip.rx[0].items[0] < 31
    assert not chip.irq & (1 << 2)      # a matched wait-for-1 clears the flag


def test_pulse_measure_model():
    chip = PemChip()
    load(chip, 0, "pulse_measure.pem", clkdiv=1, pin1=R.pinctrl1(in_base=0))
    widths = [5, 37, 200]
    wave = [0] * 10
    for w in widths:
        wave += [1] * w + [0] * 15
    for lvl in wave:
        chip.step(lvl)
    got = chip.rx[0].items
    assert len(got) == 3
    for g, w in zip(got, widths):
        assert abs(g - w) <= 2, (got, widths)


# ---------------- CRC unit ----------------
def crc_ref(data_bits, poly, width, init=0):
    from pemsim import crc_update
    return crc_update(init, data_bits, poly, width)


def test_crc16_check_value_model():
    """CRC-16/XMODEM of '123456789' is 0x31C3; the engine computes it while shifting out."""
    from pemasm import assemble as asm
    prog = asm("""
    loop:
        out pins, 1
        jmp loop
    """)
    chip = PemChip()
    chip.imem[:2] = prog.words
    c = chip.sm[0].cfg
    c.execctrl = R.execctrl(31, 0, 0)
    c.shiftctrl = R.shiftctrl(autopull=True, pull_thresh=8)
    c.pinctrl0 = R.pinctrl0(out_base=0, out_count=1)
    c.crcpoly, c.crcctrl = 0x1021, R.crcctrl(16, feed_out=True)
    chip.restart(0)
    chip.sm[0].enabled = True
    for ch in b"123456789":
        chip.tx[0].push(ch << 8)
        for _ in range(20):
            chip.step(0)
    assert chip.sm[0].crc == 0x31C3


def sd_cmd_run(chip, cmd_bytes, step_fn):
    queue = list(cmd_bytes)
    bits, prev_sck = [], 0
    for _ in range(6 * 8 * 4 + 100):
        if queue and not chip.tx[0].full:      # the FIFO is 4 deep: feed as it drains
            chip.tx[0].push(queue.pop(0) << 8)
        step_fn()
        sck, mosi = chip.pin_out & 1, (chip.pin_out >> 1) & 1
        if sck and not prev_sck:
            bits.append(mosi)
        prev_sck = sck
    return [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits) // 8 * 8, 8)]


def test_sd_cmd_crc7_model():
    chip = PemChip()
    load(chip, 0, "sd_cmd.pem", clkdiv=1,
         pin0=R.pinctrl0(out_base=1, out_count=1, set_base=0, set_count=2),
         pin1=R.pinctrl1(side_base=0))
    chip.sm[0].cfg.crcpoly, chip.sm[0].cfg.crcctrl = 0x09, R.crcctrl(7, feed_out=True)
    out = sd_cmd_run(chip, [0x40, 0, 0, 0, 0], lambda: chip.step(0))
    assert out[:6] == [0x40, 0, 0, 0, 0, 0x95], [hex(b) for b in out]
    out = sd_cmd_run(chip, [0x48, 0, 0, 0x01, 0xAA], lambda: chip.step(0))
    assert out[:6] == [0x48, 0, 0, 0x01, 0xAA, 0x87], [hex(b) for b in out]


# ---------------- engine chaining ----------------

def crc8(byte, poly=0x07):
    from pemsim import crc_update
    return crc_update(0, [(byte >> (7 - k)) & 1 for k in range(8)], poly, 8)


def test_chain_crc_demo_model():
    """Engine 0 checks CRC-8 frames on a wire and triggers engine 1 only for
    good ones; engine 1 shows good bytes and flags bad frames."""
    chip = PemChip()
    load(chip, 0, "crc_sniff.pem", origin=0, shift=0, pin1=R.pinctrl1(in_base=8))
    chip.sm[0].cfg.crcpoly, chip.sm[0].cfg.crcctrl = 0x07, R.crcctrl(8, feed_in=True)
    chip.sm[0].cfg.chainctrl = R.chainctrl(data=True, trig_cond=R.TRIG_IF_CRC_OK)
    load(chip, 1, "crc_ack.pem", origin=8, shift=0,
         pin0=R.pinctrl0(out_base=0, out_count=8, set_base=8, set_count=1))

    def send(word):
        for k in range(16):
            d = (word >> (15 - k)) & 1
            for c in (0, 0, 0, 1, 1, 1):
                chip.step((d << 8) | (c << 9))
        for _ in range(40):
            chip.step(0)

    send((0xA5 << 8) | crc8(0xA5))
    assert (chip.pin_out & 0xFF, chip.pin_oe & 0xFF, (chip.pin_out >> 8) & 1) == (0xA5, 0xFF, 0)
    send((0x3C << 8) | (crc8(0x3C) ^ 0x10))           # corrupted CRC
    assert (chip.pin_out & 0xFF, (chip.pin_out >> 8) & 1) == (0xA5, 1)
    send((0x3C << 8) | crc8(0x3C))
    assert (chip.pin_out & 0xFF, (chip.pin_out >> 8) & 1) == (0x3C, 0)


def test_chain_backpressure_and_host_writes():
    """A chained PUSH stalls while the next TX FIFO is full; host writes to a
    fed TX FIFO are ignored."""
    chip = PemChip()
    prog = assemble("set x, 7\nloop:\nmov isr, x\npush\njmp x-- loop\nspin:\njmp spin")
    chip.imem[:len(prog.words)] = prog.words
    chip.sm[0].cfg.execctrl = R.execctrl(31, 0)
    chip.sm[0].cfg.chainctrl = R.chainctrl(data=True)
    chip.restart(0)
    chip.sm[0].enabled = True
    for _ in range(60):
        chip.step(0)
    assert [w for w in chip.tx[1].items] == [7, 6, 5, 4]     # depth 4, rest waiting
    assert chip.sm[0].pc == 2 and chip.rx[0].empty            # stalled on the PUSH
    chip.host_tx_push(1, 0x1234)
    assert len(chip.tx[1].items) == 4 and 0x1234 not in chip.tx[1].items
    chip.tx[1].pop()
    for _ in range(3):
        chip.step(0)
    assert chip.tx[1].items == [6, 5, 4, 3]


def test_chain_trigger_latch_and_timeout():
    """IRQ NEXT reaches the next engine one clock later and waits there until a
    WAIT 1 TRIG takes it; a timed WAIT that gives up can trigger too."""
    chip = PemChip()
    a = assemble("set y, 3\nwait 1 pin 0 timeout\nirq next\nspin:\njmp spin")
    b = assemble("wait 1 trig\nset x, 1\nwait 1 trig\nset x, 2\nspin:\njmp spin")
    chip.imem[0:len(a.words)] = a.words
    chip.imem[8:8 + len(b.words)] = b.relocated(8)[0]
    chip.sm[0].cfg.execctrl = R.execctrl(31, 0, entry=0)
    chip.sm[0].cfg.chainctrl = R.chainctrl(trig_on_timeout=True)
    chip.sm[1].cfg.execctrl = R.execctrl(31, 0, entry=8)
    for i in (0, 1):
        chip.restart(i)
    chip.sm[0].enabled = True               # engine 1 stays off: triggers must wait
    sent = []
    for cyc in range(20):
        e = chip.step(0)
        if e[0].trig_out:
            sent.append(cyc)
    assert len(sent) == 2                   # timeout, then IRQ NEXT, one clock apart
    assert chip.sm[1].trig_pend             # latched although engine 1 is off
    chip.sm[1].enabled = True
    for _ in range(10):
        chip.step(0)
    assert chip.sm[1].x == 1                # two triggers collapse into one pending event
    assert chip.sm[1].pc == 10 and not chip.sm[1].trig_pend
