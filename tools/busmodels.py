# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""Independent reference models of the devices PEM talks to. They are sampled
once per system clock, so the same code drives both the Python golden model
tests (tools/test_pemsim.py) and the RTL cocotb tests (test/test.py)."""


class I2cTarget:
    """A 256-byte register-file I2C target (EEPROM-like).

    Write: START, addr+W, reg, data... STOP. Read: START, addr+W, reg,
    repeated START, addr+R, data... (controller NACKs the last byte), STOP.
    Optionally stretches SCL for `stretch` clocks after each ACK bit.
    """

    def __init__(self, address=0x50, stretch=0):
        self.address = address
        self.stretch = stretch
        self.mem = [0] * 256
        self.ptr = 0
        self.state = "idle"       # idle, addr, write, read
        self.reg_set = False
        self.bit = 0
        self.shift = 0
        self.sda_low = False      # what this target drives
        self.scl_low = False
        self.stretch_left = 0
        self.tx_byte = 0
        self.prev_scl = 1
        self.prev_sda = 1
        self.log = []             # events, for test assertions

    def step(self, scl, sda):
        """scl, sda: bus levels this clock (wired-AND, 1 = high).
        Returns (drive_sda_low, drive_scl_low) for this target."""
        if self.stretch_left:
            self.stretch_left -= 1
            self.scl_low = self.stretch_left > 0
        if scl and self.prev_scl:
            if self.prev_sda and not sda:
                self._start()
            elif not self.prev_sda and sda:
                self._stop()
        elif scl and not self.prev_scl:
            self._rise(sda)
        elif not scl and self.prev_scl:
            self._fall()
        self.prev_scl, self.prev_sda = scl, sda
        return self.sda_low, self.scl_low

    def _start(self):
        self.log.append("START")
        self.state, self.bit, self.shift = "addr", -1, 0   # first SCL fall after START is not a bit
        self.sda_low = False

    def _stop(self):
        self.log.append("STOP")
        self.state = "idle"
        self.sda_low = False

    def _rise(self, sda):
        if self.state == "idle":
            return
        if self.bit < 8:
            if self.state != "read":
                self.shift = ((self.shift << 1) | sda) & 0xFF
        elif self.state == "read":            # controller's ACK / NACK
            self.master_ack = not sda

    def _fall(self):
        if self.state == "idle":
            return
        self.bit += 1
        if self.bit == 8:
            if self.state == "addr":
                addr, rw = self.shift >> 1, self.shift & 1
                self.matched = addr == self.address
                self.log.append(f"ADDR {addr:#04x} {'R' if rw else 'W'} {'ACK' if self.matched else 'NACK'}")
                self.next_state = ("read" if rw else "write") if self.matched else "idle"
                if self.next_state == "write":
                    self.reg_set = False
                self.sda_low = self.matched
            elif self.state == "write":
                if not self.reg_set:
                    self.ptr, self.reg_set = self.shift, True
                else:
                    self.mem[self.ptr] = self.shift
                    self.log.append(f"W {self.ptr:#04x}={self.shift:#04x}")
                    self.ptr = (self.ptr + 1) & 0xFF
                self.next_state = "write"
                self.sda_low = True
            else:                              # read: release for the controller's ACK
                self.sda_low = False
                self.next_state = "read"
        elif self.bit == 9:
            self.bit, self.shift = 0, 0
            self.sda_low = False
            prev = self.state
            self.state = self.next_state
            if self.stretch:
                self.scl_low, self.stretch_left = True, self.stretch
            if self.state == "read" and (prev == "addr" or getattr(self, "master_ack", False)):
                self.tx_byte = self.mem[self.ptr]
                self.log.append(f"R {self.ptr:#04x}={self.tx_byte:#04x}")
                self.ptr = (self.ptr + 1) & 0xFF
                self.sda_low = not (self.tx_byte >> 7) & 1
            elif self.state == "read":
                self.state = "idle"            # NACKed: stop sending
        elif self.state == "read":
            self.sda_low = not (self.tx_byte >> (7 - self.bit)) & 1


def uart_frame_bits(byte, stop=1):
    """Line levels for one 8N1 frame, LSB first."""
    return [0] + [(byte >> i) & 1 for i in range(8)] + [stop]
