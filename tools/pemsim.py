# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""pemsim: cycle-accurate golden model of PEM (docs/isa.md, docs/architecture.md).

It is written from the spec, independently of the RTL, so the random
differential test (test/test_random.py) can compare the two clock by clock.

    from pemsim import PemChip
    chip = PemChip(num_sm=2)
    chip.imem[0:len(words)] = words
    chip.sm[0].cfg.clkdiv = 4 ...
    chip.step(pins_in=0x0000)        # one system clock

The model covers the engines, their FIFOs, the shared IRQ flags, the pin
registers and open-drain logic. The SPI host port is not modelled; tests use
the FIFO and register methods directly.
"""
from collections import Counter
from dataclasses import dataclass, field

M16 = 0xFFFF


def lowmask(n):
    return M16 if n >= 16 else (1 << n) - 1


def rotl16(v, s):
    s &= 15
    return ((v << s) | (v >> (16 - s))) & M16


def rotr16(v, s):
    s &= 15
    return ((v >> s) | (v << (16 - s))) & M16


def bitrev16(v):
    return int(f"{v & M16:016b}"[::-1], 2)


class Fifo:
    def __init__(self, depth=4):
        self.depth = depth
        self.items = []

    @property
    def empty(self):
        return not self.items

    @property
    def full(self):
        return len(self.items) >= self.depth

    @property
    def head(self):
        return self.items[0] if self.items else None

    def push(self, v):
        if not self.full:
            self.items.append(v & M16)

    def pop(self):
        return self.items.pop(0) if self.items else None


@dataclass
class SmConfig:
    clkdiv: int = 1
    execctrl: int = 0x001F
    shiftctrl: int = 0
    pinctrl0: int = 0
    pinctrl1: int = 0
    crcpoly: int = 0
    crcctrl: int = 0
    chainctrl: int = 0

    # decoded fields
    @property
    def wrap_top(self): return self.execctrl & 31
    @property
    def wrap_bottom(self): return (self.execctrl >> 5) & 31
    @property
    def entry_pc(self): return (self.execctrl >> 10) & 31
    @property
    def out_shr(self): return bool(self.shiftctrl & 1)
    @property
    def in_shr(self): return bool(self.shiftctrl & 2)
    @property
    def autopull(self): return bool(self.shiftctrl & 4)
    @property
    def autopush(self): return bool(self.shiftctrl & 8)
    @property
    def pull_thresh(self): return ((self.shiftctrl >> 4) & 15) or 16
    @property
    def push_thresh(self): return ((self.shiftctrl >> 8) & 15) or 16
    @property
    def out_base(self): return self.pinctrl0 & 15
    @property
    def out_count(self): return (self.pinctrl0 >> 4) & 31
    @property
    def set_base(self): return (self.pinctrl0 >> 9) & 15
    @property
    def set_count(self): return (self.pinctrl0 >> 13) & 7
    @property
    def in_base(self): return self.pinctrl1 & 15
    @property
    def side_base(self): return (self.pinctrl1 >> 4) & 15
    @property
    def side_count(self): return (self.pinctrl1 >> 8) & 3
    @property
    def side_pindir(self): return bool(self.pinctrl1 & (1 << 10))
    @property
    def jmp_pin(self): return (self.pinctrl1 >> 11) & 15
    @property
    def side_opt(self): return bool(self.pinctrl1 & (1 << 15))
    @property
    def crc_w(self):
        w = self.crcctrl & 31
        return 16 if (w == 0 or w > 16) else w
    @property
    def crc_feed_out(self): return bool(self.crcctrl & (1 << 5))
    @property
    def crc_feed_in(self): return bool(self.crcctrl & (1 << 6))
    @property
    def chain_data(self): return bool(self.chainctrl & 1)
    @property
    def trig_on_timeout(self): return bool(self.chainctrl & 2)
    @property
    def trig_cond(self): return (self.chainctrl >> 2) & 3


def crc_update(crc, bits, poly, width):
    """Feed bits (first bit first) into a width-bit MSB-first LFSR."""
    m = lowmask(width)
    for b in bits:
        fb = b ^ ((crc >> (width - 1)) & 1)
        crc = ((crc << 1) & m) ^ ((poly & m) if fb else 0)
    return crc


@dataclass
class SmEffects:
    """What one engine asks the rest of the chip to do this clock."""
    out_mask: int = 0
    out_val: int = 0
    oe_mask: int = 0
    oe_val: int = 0
    tx_pop: bool = False
    rx_push: bool = False
    rx_data: int = 0
    irq_set: int = 0
    irq_clr: int = 0
    trig_out: bool = False      # trigger to the next engine (this clock)
    trig_consume: bool = False  # a WAIT ... trig matched and took the pending trigger


@dataclass
class PemEngine:
    cfg: SmConfig = field(default_factory=SmConfig)
    enabled: bool = False
    pc: int = 0
    x: int = 0
    y: int = 0
    osr: int = 0
    isr: int = 0
    osr_cnt: int = 16     # OSR starts empty
    isr_cnt: int = 0
    delay: int = 0
    div_cnt: int = 0
    irq_armed: bool = False
    crc: int = 0
    trig_pend: bool = False   # a trigger from the previous engine is waiting
    trig_q: bool = False      # this engine's trigger, registered (seen by the next engine)
    trig_in: bool = False     # the previous engine's trig_q this clock (set by the chip)
    cov: Counter = field(default_factory=Counter)   # functional coverage

    def restart(self):
        self.pc = self.cfg.entry_pc
        self.x = self.y = self.osr = self.isr = 0
        self.osr_cnt, self.isr_cnt = 16, 0
        self.delay = self.div_cnt = 0
        self.irq_armed = False
        self.crc = 0
        self.trig_pend = False
        self.trig_q = False

    def state(self):
        return dict(pc=self.pc, x=self.x, y=self.y, osr=self.osr, isr=self.isr,
                    osr_cnt=self.osr_cnt, isr_cnt=self.isr_cnt, delay=self.delay,
                    div_cnt=self.div_cnt, irq_armed=int(self.irq_armed), crc=self.crc,
                    trig_pend=int(self.trig_pend), trig_q=int(self.trig_q))

    def step(self, instr, pins_in, irq_flags, tx, rx):
        """Advance one system clock. tx / rx are Fifo objects (read only here:
        the chip applies pops and pushes from the returned SmEffects). rx is
        where this engine's pushes go: its own RX FIFO, or the next engine's TX
        FIFO (through the link) when CHAIN_DATA is set. trig_pend and trig_q are
        updated by the chip."""
        c = self.cfg
        e = SmEffects()
        if not self.enabled:
            return e
        div = c.clkdiv or 1
        tick = self.div_cnt >= div - 1
        self.div_cnt = 0 if tick else (self.div_cnt + 1) & M16
        if not tick:
            return e
        if self.delay:
            self.delay -= 1
            return e

        op = (instr >> 13) & 7
        dsfld = (instr >> 8) & 31
        arg = instr & 0xFF
        fa, fb = (arg >> 5) & 7, arg & 31

        side_bits = c.side_count + int(c.side_opt)
        delay = dsfld & (31 >> side_bits)
        side_raw = dsfld >> (5 - side_bits)
        side_en = c.side_count != 0 and (not c.side_opt or bool((side_raw >> c.side_count) & 1))
        side_val = side_raw & lowmask(c.side_count)

        n = 16 if (fb == 0 or fb > 16) else fb
        pins_rel = rotr16(pins_in, c.in_base)
        osre = self.osr_cnt >= c.pull_thresh
        tx_empty, rx_full = tx.empty, rx.full

        nxt = dict(pc=self.wrap_next(), delay=delay)
        stall = False

        def src_val(sel, table):
            return table.get(sel, 0)

        regs = {0: pins_rel, 1: self.x, 2: self.y, 6: self.isr, 7: self.osr}
        out_mask_pins = rotl16(lowmask(c.out_count), c.out_base)
        set_mask_pins = rotl16(lowmask(c.set_count), c.set_base)

        if op == 0:                                    # JMP
            cond = [True, self.x == 0, self.x != 0, self.y == 0, self.y != 0,
                    self.x != self.y, bool((pins_in >> c.jmp_pin) & 1), not osre][fa]
            if fa == 2:
                nxt["x"] = (self.x - 1) & M16
            if fa == 4:
                nxt["y"] = (self.y - 1) & M16
            if cond:
                nxt["pc"] = fb
        elif op == 1:                                  # WAIT
            pol, src, idx = arg >> 7, (arg >> 5) & 3, arg & 31
            if src == 0:
                ok = ((pins_in >> (idx & 15)) & 1) == pol
            elif src == 1:
                ok = ((pins_rel >> (idx & 15)) & 1) == pol
            elif src == 2 or idx & 16:                 # IRQ flag or chain trigger (timed or not)
                flag = int(self.trig_pend or self.trig_in) if idx & 8 else (irq_flags >> (idx & 7)) & 1
                ok = flag == pol
            else:                                      # timed wait on a pin
                ok = ((pins_rel >> (idx & 15)) & 1) == pol
            timed = src == 3
            stall = not ok and not (timed and self.y == 0)
            if stall and timed:
                self.y = (self.y - 1) & M16            # one tick less left
            if ok and pol and (src == 2 or (timed and idx & 16)):
                if idx & 8:
                    e.trig_consume = True
                else:
                    e.irq_clr |= 1 << (idx & 7)
            if timed and not ok and not stall and c.trig_on_timeout:
                e.trig_out = True                      # gave up: tell the next engine
        elif op == 2:                                  # IN
            bits = src_val(fa, regs) & lowmask(n)
            if c.in_shr:
                new_isr = bits if n == 16 else ((self.isr >> n) | (bits << (16 - n))) & M16
            else:
                new_isr = bits if n == 16 else ((self.isr << n) | bits) & M16
            total = self.isr_cnt + n
            if fa == 0 and c.crc_feed_in:
                nxt["crc"] = crc_update(self.crc, [bits & 1], c.crcpoly, c.crc_w)   # pin in_base
            if c.autopush and total >= c.push_thresh:
                if rx_full:
                    stall = True
                else:
                    e.rx_push, e.rx_data = True, new_isr
                    nxt["isr"], nxt["isr_cnt"] = 0, 0
            else:
                nxt["isr"], nxt["isr_cnt"] = new_isr, min(total, 16)
        elif op == 3:                                  # OUT
            src, cnt = self.osr, self.osr_cnt
            if c.autopull and osre:
                if tx_empty:
                    stall = True
                else:
                    e.tx_pop = True
                    src, cnt = tx.head, 0
            if not stall:
                if c.out_shr:
                    data = src & lowmask(n)
                    rest = 0 if n == 16 else src >> n
                else:
                    data = (src >> (16 - n)) & lowmask(n)
                    rest = 0 if n == 16 else (src << n) & M16
                nxt["osr"], nxt["osr_cnt"] = rest, min(cnt + n, 16)
                if fa == 0 and c.crc_feed_out:
                    first = data & 1 if c.out_shr else (data >> (n - 1)) & 1   # first bit out
                    nxt["crc"] = crc_update(self.crc, [first], c.crcpoly, c.crc_w)
                if fa == 0:
                    e.out_mask, e.out_val = out_mask_pins, rotl16(data, c.out_base)
                elif fa == 1:
                    nxt["x"] = data
                elif fa == 2:
                    nxt["y"] = data
                elif fa == 4:
                    e.oe_mask, e.oe_val = out_mask_pins, rotl16(data, c.out_base)
                elif fa == 5:
                    nxt["pc"] = data & 31
                elif fa == 6:
                    nxt["isr"], nxt["isr_cnt"] = data, n
        elif op == 4:                                  # PUSH / PULL
            is_pull, cond_bit, block = bool(arg & 0x80), bool(arg & 0x40), bool(arg & 0x20)
            if is_pull:
                skip = cond_bit and not osre
                if not skip:
                    if tx_empty:
                        if block:
                            stall = True
                        else:
                            nxt["osr"], nxt["osr_cnt"] = self.x, 0
                    else:
                        e.tx_pop = True
                        nxt["osr"], nxt["osr_cnt"] = tx.head, 0
            else:
                skip = cond_bit and self.isr_cnt < c.push_thresh
                if not skip:
                    if rx_full:
                        if block:
                            stall = True
                        else:
                            nxt["isr"], nxt["isr_cnt"] = 0, 0
                    else:
                        e.rx_push, e.rx_data = True, self.isr
                        nxt["isr"], nxt["isr_cnt"] = 0, 0
        elif op == 5:                                  # MOV
            srcs = dict(regs)
            srcs[3] = 0
            srcs[4] = self.crc
            srcs[5] = M16 if tx_empty else 0
            v = srcs.get(arg & 7, 0)
            mop = (arg >> 3) & 3
            if mop == 1:
                v = ~v & M16
            elif mop == 2:
                v = bitrev16(v)
            if fa == 0:
                e.out_mask, e.out_val = out_mask_pins, rotl16(v, c.out_base)
            elif fa == 1:
                nxt["x"] = v
            elif fa == 2:
                nxt["y"] = v
            elif fa == 5:
                nxt["pc"] = v & 31
            elif fa == 6:
                nxt["isr"], nxt["isr_cnt"] = v, 0
            elif fa == 7:
                nxt["osr"], nxt["osr_cnt"] = v, 0
            elif fa == 3:
                nxt["crc"] = v & lowmask(c.crc_w)
        elif op == 6:                                  # IRQ
            clear, wait, idx = bool(arg & 0x40), bool(arg & 0x20), arg & 7
            if wait and (not self.irq_armed or (irq_flags >> idx) & 1):
                stall = True
                if not self.irq_armed:
                    e.irq_set |= 1 << idx
                    self.irq_armed = True
            elif clear:
                e.irq_clr |= 1 << idx
            elif not wait:
                if arg & 0x10:                         # IRQ NEXT
                    e.trig_out = {1: self.crc != 0, 2: self.crc == 0}.get(c.trig_cond, True)
                else:
                    e.irq_set |= 1 << idx
        else:                                          # SET
            if fa == 0:
                e.out_mask, e.out_val = set_mask_pins, rotl16(fb, c.set_base)
            elif fa == 1:
                nxt["x"] = fb
            elif fa == 2:
                nxt["y"] = fb
            elif fa == 4:
                e.oe_mask, e.oe_val = set_mask_pins, rotl16(fb, c.set_base)

        # functional coverage
        opname = ["JMP", "WAIT", "IN", "OUT", "PUSHPULL", "MOV", "IRQ", "SET"][op]
        self.cov["stall " + opname if stall else "exec " + opname] += 1
        if not stall:
            if e.tx_pop:
                self.cov["tx pop (" + ("autopull" if op == 3 else "pull") + ")"] += 1
            if e.rx_push:
                self.cov["rx push (" + ("autopush" if op == 2 else "push") + ")"] += 1
            if op == 0 and nxt["pc"] == fb:
                self.cov["jmp taken"] += 1
            if op == 1 and (arg >> 5) & 3 == 3:
                self.cov["timed wait " + ("timed out" if self.y == 0 and "y" not in nxt else "matched")] += 1
            if op == 4 and not e.tx_pop and not e.rx_push and "osr" in nxt:
                self.cov["pull from empty, non-blocking"] += 1
            if nxt["pc"] != self.wrap_next() and op != 0:
                self.cov["pc written by OUT/MOV"] += 1
            if "crc" in nxt and op in (2, 3):
                self.cov["crc fed by " + ("IN" if op == 2 else "OUT")] += 1
            if self.pc == c.wrap_top and op != 0:
                self.cov["wrap"] += 1
            if e.trig_out:
                self.cov["trigger sent (" + ("irq next" if op == 6 else "timeout") + ")"] += 1
            if e.trig_consume:
                self.cov["trigger consumed"] += 1
            if e.rx_push and c.chain_data:
                self.cov["chained push"] += 1
        if side_en:
            self.cov["side-set " + ("pindir" if c.side_pindir else "value")] += 1
        if delay and not stall:
            self.cov["delay > 0"] += 1

        if stall:
            # a stalled instruction changes nothing except IRQ WAIT arming
            e.tx_pop = e.rx_push = False
            e.out_mask = e.oe_mask = 0
            e.irq_clr = 0
            e.trig_out = e.trig_consume = False
        else:
            self.irq_armed = False
            for k, v in nxt.items():
                setattr(self, k, v)

        # side-set: applied on every attempt, wins over OUT/SET/MOV on its pins
        if side_en:
            sm_mask = rotl16(lowmask(c.side_count), c.side_base)
            sv = rotl16(side_val, c.side_base) & sm_mask
            if c.side_pindir:
                e.oe_mask |= sm_mask
                e.oe_val = (e.oe_val & ~sm_mask) | sv
            else:
                e.out_mask |= sm_mask
                e.out_val = (e.out_val & ~sm_mask) | sv
        return e

    def wrap_next(self):
        return self.cfg.wrap_bottom if self.pc == self.cfg.wrap_top else (self.pc + 1) & 31


class PemChip:
    def __init__(self, num_sm=2, fifo_depth=4):
        self.imem = [0] * 32
        self.sm = [PemEngine() for _ in range(num_sm)]
        self.tx = [Fifo(fifo_depth) for _ in range(num_sm)]
        self.rx = [Fifo(fifo_depth) for _ in range(num_sm)]
        self.link = [None] * num_sm   # chained word in flight into engine i's TX FIFO
        self._landed = set()
        self.irq = 0
        self.od_mask = 0
        self.pin_out = 0
        self.pin_oe = 0

    def restart(self, i):
        self.sm[i].restart()
        self.tx[i].items.clear()
        self.rx[i].items.clear()
        self.link[i] = None

    class _LinkView:
        """What a chaining engine sees as 'full': the next TX FIFO, counting a
        word already in flight on the link."""
        def __init__(self, fifo, in_flight):
            self.full = len(fifo.items) + int(in_flight) >= fifo.depth

    def push_target(self, i):
        """Where engine i's pushes go: its RX FIFO, or (CHAIN_DATA) over a
        one-clock link into the next engine's TX FIFO. Engines form a ring:
        i -> (i + 1) mod N."""
        n = len(self.sm)
        if not self.sm[i].cfg.chain_data:
            return self.rx[i]
        dn = (i + 1) % n
        return self._LinkView(self.tx[dn], self.link[dn] is not None)

    def host_tx_push(self, i, v):
        """A host write to engine i's TX FIFO in the clock just stepped; ignored
        while the previous engine feeds that FIFO (CHAIN_DATA) or when a
        chained word landed there in the same clock."""
        n = len(self.sm)
        if not self.sm[(i - 1) % n].cfg.chain_data and i not in self._landed:
            self.tx[i].push(v)

    def step(self, pins_in):
        """One system clock. pins_in is the synchronised 16-bit pin vector the
        engines see this cycle."""
        n = len(self.sm)
        for i, sm in enumerate(self.sm):
            sm.trig_in = self.sm[(i - 1) % n].trig_q
        effects = [sm.step(self.imem[sm.pc], pins_in, self.irq, self.tx[i], self.push_target(i))
                   for i, sm in enumerate(self.sm)]
        out, oe, irq = self.pin_out, self.pin_oe, self.irq
        for i, e in enumerate(effects):
            out = (out & ~e.out_mask) | (e.out_val & e.out_mask)
            oe = (oe & ~e.oe_mask) | (e.oe_val & e.oe_mask)
            irq = (irq & ~e.irq_clr) | e.irq_set
        # FIFO handshakes all land on the same clock edge: pops first, then
        # words arriving over the links, then pushes into RX FIFOs
        for i, e in enumerate(effects):
            if e.tx_pop:
                self.tx[i].pop()
        self._landed = set()
        for i in range(n):
            if self.link[i] is not None:
                self.tx[i].push(self.link[i])
                self._landed.add(i)
        new_link = [None] * n
        for i, e in enumerate(effects):
            if e.rx_push:
                if self.sm[i].cfg.chain_data:
                    new_link[(i + 1) % n] = e.rx_data & M16
                else:
                    self.rx[i].push(e.rx_data)
        self.link = new_link
        # chain triggers: registered in the sender, seen by the next engine
        for i, sm in enumerate(self.sm):
            sm.trig_pend = (sm.trig_pend or sm.trig_in) and not effects[i].trig_consume
        for i, sm in enumerate(self.sm):
            sm.trig_q = effects[i].trig_out
        self.pin_out, self.pin_oe, self.irq = out & M16, oe & M16, irq & 0xFF
        return effects

    def pads(self):
        """(uio_out, uio_oe, uo_out[7:1]) as the pads see them."""
        oe_eff = (self.pin_oe & ~self.od_mask) | (self.pin_oe & self.od_mask & ~self.pin_out)
        out_eff = self.pin_out & ~self.od_mask
        return out_eff & 0xFF, oe_eff & 0xFF, (out_eff >> 8) & 0x7F
