# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""cocotb driver for PEM's SPI host port (ui_in[0]=SCK, [1]=CS_n, [2]=MOSI,
uo_out[0]=MISO). Mirrors what the RP2350 firmware will do on the demo board."""
import os
import sys

from cocotb.triggers import ClockCycles

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import pemregs as R  # noqa: E402
from pemasm import assemble  # noqa: E402


class PemHost:
    def __init__(self, dut, half_period=6):
        self.dut = dut
        self.half = half_period          # SCK half period in system clocks
        self.ui = 0b010                  # CS_n high, SCK low
        self._drive()

    # -- pins --
    def _drive(self):
        self.dut.ui_in.value = self.ui

    def set_input_pins(self, value5):
        """Drive engine input pins 8..12 (ui_in[7:3])."""
        self.ui = (self.ui & 0x07) | ((value5 & 0x1F) << 3)
        self._drive()

    def _bit(self, n, v):
        self.ui = (self.ui | (1 << n)) if v else (self.ui & ~(1 << n))

    async def _xfer(self, tx_bytes):
        rx = []
        self._bit(1, 0)
        self._drive()
        await ClockCycles(self.dut.clk, self.half)
        for b in tx_bytes:
            r = 0
            for i in range(7, -1, -1):
                self._bit(2, (b >> i) & 1)
                self._drive()
                await ClockCycles(self.dut.clk, self.half)
                r = (r << 1) | (int(self.dut.uo_out.value) & 1)   # sample before rising edge
                self._bit(0, 1)
                self._drive()
                await ClockCycles(self.dut.clk, self.half)
                self._bit(0, 0)
                self._drive()
            rx.append(r)
        await ClockCycles(self.dut.clk, self.half)
        self._bit(1, 1)
        self._drive()
        await ClockCycles(self.dut.clk, self.half)
        return rx

    # -- transactions --
    async def write_imem(self, addr, words):
        data = [R.CMD_WR_IMEM, addr]
        for w in words:
            data += [(w >> 8) & 0xFF, w & 0xFF]
        await self._xfer(data)

    async def read_imem(self, addr, n):
        rx = await self._xfer([R.CMD_RD_IMEM, addr] + [0] * (2 * n))
        return [(rx[2 + 2 * i] << 8) | rx[3 + 2 * i] for i in range(n)]

    async def write_reg(self, addr, *values):
        data = [R.CMD_WR_REG, addr]
        for v in values:
            data += [(v >> 8) & 0xFF, v & 0xFF]
        await self._xfer(data)

    async def read_reg(self, addr, n=1):
        rx = await self._xfer([R.CMD_RD_REG, addr] + [0] * (2 * n))
        vals = [(rx[2 + 2 * i] << 8) | rx[3 + 2 * i] for i in range(n)]
        return vals[0] if n == 1 else vals

    # -- convenience --
    async def load_program(self, sm, source, origin=0, clkdiv=1, shift=0, pin0=0, pin1=0):
        """Assemble source, load it at imem[origin] and configure engine sm.
        side-set fields in pin1 are filled in from the program's .side_set."""
        prog = assemble(source)
        words, wb, wt = prog.relocated(origin)
        await self.write_imem(origin, words)
        pin1 |= ((prog.side_count & 3) << 8) | (int(prog.side_pindirs) << 10) | (int(prog.side_opt) << 15)
        await self.write_reg(R.sm_reg(sm, R.SM_CLKDIV), clkdiv)
        await self.write_reg(R.sm_reg(sm, R.SM_EXECCTRL), R.execctrl(wt, wb, entry=origin))
        await self.write_reg(R.sm_reg(sm, R.SM_SHIFTCTRL), shift)
        await self.write_reg(R.sm_reg(sm, R.SM_PINCTRL0), pin0)
        await self.write_reg(R.sm_reg(sm, R.SM_PINCTRL1), pin1)
        return prog

    async def start(self, sm_mask):
        """Restart and enable the engines in sm_mask."""
        await self.write_reg(R.REG_CTRL, (sm_mask << 8) | sm_mask)
