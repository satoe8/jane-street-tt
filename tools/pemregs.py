# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""Register map and field packers for PEM (see docs/architecture.md).
Shared by the host driver, the cocotb tests and (later) the RP2350 firmware."""

CMD_WR_IMEM, CMD_RD_IMEM, CMD_WR_REG, CMD_RD_REG = 0x01, 0x02, 0x03, 0x04

REG_ID, REG_CTRL, REG_STATUS, REG_IRQ = 0x00, 0x01, 0x02, 0x03
REG_OPENDRAIN, REG_PINS_IN, REG_PIN_OUT, REG_PIN_OE = 0x04, 0x05, 0x06, 0x07

SM_TXFIFO, SM_RXFIFO, SM_CLKDIV, SM_EXECCTRL = 0x0, 0x1, 0x2, 0x3
SM_SHIFTCTRL, SM_PINCTRL0, SM_PINCTRL1, SM_PC = 0x4, 0x5, 0x6, 0x7
SM_CRCPOLY, SM_CRCCTRL, SM_CRC, SM_CHAINCTRL = 0x8, 0x9, 0xA, 0xB

# CHAINCTRL trigger conditions for IRQ NEXT
TRIG_ALWAYS, TRIG_IF_CRC_BAD, TRIG_IF_CRC_OK = 0, 1, 2

PEM_ID = 0xE301


def sm_reg(sm, offset):
    return 0x10 * (sm + 1) + offset


def execctrl(wrap_top, wrap_bottom, entry=None):
    entry = wrap_bottom if entry is None else entry
    return (wrap_top & 31) | ((wrap_bottom & 31) << 5) | ((entry & 31) << 10)


def shiftctrl(out_shr=False, in_shr=False, autopull=False, autopush=False,
              pull_thresh=16, push_thresh=16):
    return (int(out_shr) | (int(in_shr) << 1) | (int(autopull) << 2) | (int(autopush) << 3)
            | ((pull_thresh & 15) << 4) | ((push_thresh & 15) << 8))


def pinctrl0(out_base=0, out_count=0, set_base=0, set_count=0):
    return (out_base & 15) | ((out_count & 31) << 4) | ((set_base & 15) << 9) | ((set_count & 7) << 13)


def pinctrl1(in_base=0, side_base=0, side_count=0, side_pindirs=False, jmp_pin=0, side_opt=False):
    return ((in_base & 15) | ((side_base & 15) << 4) | ((side_count & 3) << 8)
            | (int(side_pindirs) << 10) | ((jmp_pin & 15) << 11) | (int(side_opt) << 15))


def crcctrl(width=16, feed_out=False, feed_in=False):
    return (width & 31) | (int(feed_out) << 5) | (int(feed_in) << 6)


def chainctrl(data=False, trig_on_timeout=False, trig_cond=TRIG_ALWAYS):
    """CHAINCTRL: data = this engine's pushes go to the next engine's TX FIFO;
    trig_on_timeout = a timed WAIT that gives up triggers the next engine;
    trig_cond = when IRQ NEXT fires (always, only if CRC != 0, only if CRC == 0)."""
    return int(data) | (int(trig_on_timeout) << 1) | ((trig_cond & 3) << 2)


def i2c_cmd(byte, start=False, stop=False, ack_out=1):
    """Command word for examples/i2c_ctrl.pem."""
    return (int(start) << 15) | ((byte & 0xFF) << 7) | ((ack_out & 1) << 6) | (int(stop) << 5)


def i2c_result(word):
    """(byte, acked) from an i2c_ctrl.pem result word."""
    return (word >> 1) & 0xFF, (word & 1) == 0
