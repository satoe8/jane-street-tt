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
