#!/usr/bin/env python3
# Copyright (c) 2027 Elliott Sato
# SPDX-License-Identifier: Apache-2.0
"""pemasm: assembler for the PEM pin-engine ISA (see docs/isa.md).

Usage:
    python3 tools/pemasm.py examples/uart_tx.pem            # print hex words
    python3 tools/pemasm.py examples/uart_tx.pem -o out.json

Also importable: assemble(text) -> Program.
"""
import argparse
import json
import re
import sys
from dataclasses import dataclass, field

OP = {"jmp": 0, "wait": 1, "in": 2, "out": 3, "pushpull": 4, "mov": 5, "irq": 6, "set": 7}
JMP_COND = {"": 0, "!x": 1, "x--": 2, "!y": 3, "y--": 4, "x!=y": 5, "pin": 6, "!osre": 7}
IN_SRC = {"pins": 0, "x": 1, "y": 2, "null": 3, "isr": 6, "osr": 7}
OUT_DST = {"pins": 0, "x": 1, "y": 2, "null": 3, "pindirs": 4, "pc": 5, "isr": 6}
MOV_DST = {"pins": 0, "x": 1, "y": 2, "crc": 3, "pc": 5, "isr": 6, "osr": 7}
MOV_SRC = {"pins": 0, "x": 1, "y": 2, "null": 3, "crc": 4, "status": 5, "isr": 6, "osr": 7}
SET_DST = {"pins": 0, "x": 1, "y": 2, "pindirs": 4}
WAIT_SRC = {"gpio": 0, "pin": 1, "irq": 2}


class AsmError(Exception):
    pass


@dataclass
class Program:
    name: str = ""
    words: list = field(default_factory=list)
    labels: dict = field(default_factory=dict)
    side_count: int = 0
    side_opt: bool = False
    side_pindirs: bool = False
    wrap_bottom: int = 0
    wrap_top: int = -1
    origin: int = 0

    def relocated(self, origin):
        """Return words and wrap addresses for loading at imem[origin]."""
        words = []
        for w in self.words:
            if (w >> 13) == 0:  # JMP: relocate target
                w = (w & ~0x1F) | ((w + origin) & 0x1F)
            words.append(w)
        return words, self.wrap_bottom + origin, self.wrap_top + origin

    def to_dict(self):
        return {
            "name": self.name, "words": self.words, "labels": self.labels,
            "side_count": self.side_count, "side_opt": self.side_opt,
            "side_pindirs": self.side_pindirs,
            "wrap_bottom": self.wrap_bottom, "wrap_top": self.wrap_top,
        }


def _num(tok, line_no):
    try:
        return int(tok, 0)
    except ValueError:
        raise AsmError(f"line {line_no}: expected a number, got '{tok}'")


def assemble(text):
    prog = Program()
    lines = []
    # pass 1: directives, labels, instruction list
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = re.split(r"[;#]|//", raw, maxsplit=1)[0].strip()
        if not line:
            continue
        while True:
            m = re.match(r"^([A-Za-z_]\w*):\s*(.*)$", line)
            if not m:
                break
            prog.labels[m.group(1)] = len(lines)
            line = m.group(2).strip()
        if not line:
            continue
        if line.startswith("."):
            parts = line.split()
            d = parts[0].lower()
            if d == ".program":
                prog.name = parts[1] if len(parts) > 1 else ""
            elif d == ".side_set":
                prog.side_count = _num(parts[1], line_no)
                prog.side_opt = "opt" in parts[2:]
                prog.side_pindirs = "pindirs" in parts[2:]
                if prog.side_count + prog.side_opt > 5 or prog.side_count > 3:
                    raise AsmError(f"line {line_no}: side-set too wide")
            elif d == ".wrap_target":
                prog.wrap_bottom = len(lines)
            elif d == ".wrap":
                prog.wrap_top = len(lines) - 1
            else:
                raise AsmError(f"line {line_no}: unknown directive {d}")
            continue
        lines.append((line_no, line))
    if prog.wrap_top < 0:
        prog.wrap_top = len(lines) - 1
    if len(lines) > 32:
        raise AsmError(f"program has {len(lines)} instructions; the engine holds 32")

    side_bits = prog.side_count + (1 if prog.side_opt else 0)
    max_delay = (1 << (5 - side_bits)) - 1

    def value(tok, line_no):
        if tok in prog.labels:
            return prog.labels[tok]
        return _num(tok, line_no)

    # pass 2: encode
    for line_no, line in lines:
        side = None
        delay = 0
        m = re.search(r"\[\s*([^\]]+)\]\s*$", line)
        if m:
            delay = _num(m.group(1), line_no)
            line = line[: m.start()].strip()
        m = re.search(r"\bside\s+(\S+)\s*$", line)
        if m:
            side = _num(m.group(1), line_no)
            line = line[: m.start()].strip()
        if delay > max_delay:
            raise AsmError(f"line {line_no}: delay {delay} > {max_delay} with this side-set")
        if side is None and prog.side_count and not prog.side_opt:
            raise AsmError(f"line {line_no}: side-set value required (.side_set is not opt)")
        if side is not None and not prog.side_count:
            raise AsmError(f"line {line_no}: 'side' used without .side_set")

        mnem, _, rest = line.partition(" ")
        mnem = mnem.lower()
        args = [a.strip().lower() for a in rest.split(",")] if rest.strip() else []
        arg8 = 0
        if mnem == "nop":
            op, arg8 = OP["mov"], (MOV_DST["y"] << 5) | MOV_SRC["y"]
        elif mnem == "jmp":
            op = OP["jmp"]
            if len(args) == 1:
                toks = args[0].split()
                cond, target = ("", toks[0]) if len(toks) == 1 else (toks[0], toks[1])
            else:
                cond, target = args[0], args[1]
            if cond not in JMP_COND:
                raise AsmError(f"line {line_no}: bad jmp condition '{cond}'")
            arg8 = (JMP_COND[cond] << 5) | (value(target, line_no) & 0x1F)
        elif mnem == "wait":
            op = OP["wait"]
            toks = " ".join(args).replace(",", " ").split()
            if len(toks) >= 2 and toks[1] == "trig":
                # wait for the chain trigger from the previous engine
                pol = _num(toks[0], line_no)
                timed = len(toks) > 2 and toks[2] == "timeout"
                arg8 = (pol << 7) | ((3 << 5) | 16 if timed else (2 << 5)) | 8
                toks = None
            else:
                pol, src, idx = _num(toks[0], line_no), toks[1], _num(toks[2], line_no)
                timed = len(toks) > 3 and toks[3] == "timeout"
                if src not in WAIT_SRC:
                    raise AsmError(f"line {line_no}: bad wait source '{src}'")
            if toks is None:
                pass
            elif timed:
                if src not in ("pin", "irq"):
                    raise AsmError(f"line {line_no}: 'timeout' works with pin or irq")
                arg8 = (pol << 7) | (3 << 5) | (16 if src == "irq" else 0) | (idx & 15)
            else:
                arg8 = (pol << 7) | (WAIT_SRC[src] << 5) | (idx & 0x1F)
        elif mnem in ("in", "out"):
            op = OP[mnem]
            table = IN_SRC if mnem == "in" else OUT_DST
            if args[0] not in table:
                raise AsmError(f"line {line_no}: bad {mnem} operand '{args[0]}'")
            n = _num(args[1], line_no)
            if not 1 <= n <= 16:
                raise AsmError(f"line {line_no}: bit count must be 1..16")
            arg8 = (table[args[0]] << 5) | (n & 0x1F if n < 16 else 0)
        elif mnem in ("push", "pull"):
            op = OP["pushpull"]
            flags = " ".join(args).split()
            cond = ("iffull" in flags) if mnem == "push" else ("ifempty" in flags)
            block = "noblock" not in flags
            arg8 = ((mnem == "pull") << 7) | (cond << 6) | (block << 5)
        elif mnem == "mov":
            op = OP["mov"]
            dst, src = args[0], args[1].replace(" ", "")
            mop = 0
            if src.startswith(("!", "~")):
                mop, src = 1, src[1:]
            elif src.startswith("::"):
                mop, src = 2, src[2:]
            if dst not in MOV_DST or src not in MOV_SRC:
                raise AsmError(f"line {line_no}: bad mov operands")
            arg8 = (MOV_DST[dst] << 5) | (mop << 3) | MOV_SRC[src]
        elif mnem == "irq":
            op = OP["irq"]
            toks = " ".join(args).split()
            if toks == ["next"]:
                arg8 = 0x10                 # trigger the next engine (see CHAINCTRL)
            else:
                mode = toks[0] if len(toks) == 2 else "set"
                idx = _num(toks[-1], line_no)
                arg8 = ((mode == "clear") << 6) | ((mode == "wait") << 5) | (idx & 7)
        elif mnem == "set":
            op = OP["set"]
            if args[0] not in SET_DST:
                raise AsmError(f"line {line_no}: bad set destination '{args[0]}'")
            v = _num(args[1], line_no)
            if not 0 <= v <= 31:
                raise AsmError(f"line {line_no}: set value must be 0..31")
            arg8 = (SET_DST[args[0]] << 5) | v
        else:
            raise AsmError(f"line {line_no}: unknown instruction '{mnem}'")

        field5 = delay
        if side is not None:
            if side >= (1 << prog.side_count):
                raise AsmError(f"line {line_no}: side value too wide")
            sv = side | ((1 << prog.side_count) if prog.side_opt else 0)
            field5 |= sv << (5 - side_bits)
        prog.words.append((op << 13) | (field5 << 8) | arg8)
    return prog


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("source")
    ap.add_argument("-o", "--output", help="write JSON (words, wrap, side-set) here")
    a = ap.parse_args()
    try:
        prog = assemble(open(a.source).read())
    except AsmError as e:
        sys.exit(f"{a.source}: {e}")
    if a.output:
        with open(a.output, "w") as f:
            json.dump(prog.to_dict(), f, indent=2)
    else:
        for i, w in enumerate(prog.words):
            print(f"{i:2d}: {w:04x}")
        print(f"wrap {prog.wrap_bottom}..{prog.wrap_top}, side-set {prog.side_count}"
              f"{' opt' if prog.side_opt else ''}")


if __name__ == "__main__":
    main()
