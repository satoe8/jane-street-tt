# Plan to the deadline

Deadline: **11:59 PM AoE, Monday Jan 18, 2027** (3:59 AM Pacific, Tue Jan 19).
Aim to submit on Jan 18 during the day Pacific; Jan 17 is the buffer day.

| day | goal | done when |
|---|---|---|
| Fri Jan 1 | Create the GitHub repo (private is fine until submission), push this starter, let the GDS action run on the 8x4 skeleton | gds + precheck + test workflows green, first area and timing numbers |
| Sat Jan 2 | Python instruction-set simulator (golden model) and a random-program test that runs RTL and ISS side by side | random programs match for 10k+ cycles |
| Sun Jan 3 | UART RX and I2C controller examples (open drain, ACK check); fix what the random tests found | 4 protocol tests pass |
| Mon Jan 4 | Feature 1: timed WAIT and pulse capture | clock stretching and auto-baud tests pass |
| Tue Jan 5 | Feature 2: CRC / LFSR unit | CRC-8/16 match a Python reference on random data |
| Wed Jan 6 | Feature 3: engine chaining; try 4 engines; GDS run | timing closes at 50 MHz, utilisation known |
| Thu Jan 7 | Gate-level sim in CI; formal checks (SymbiYosys) on FIFO and host port. Dentist 3 to 4 PM | GL test green |
| Fri Jan 8 | Morning: RTL feature freeze. Flight at 1:44 PM: write architecture and ISA docs offline | docs drafted |
| Sat Jan 9 | "Unplanned protocol" demos using the new features: WS2812 + 1-Wire, and CAN frame or USB low-speed packet TX | demos pass in sim |
| Sun Jan 10 | Verification write-up: strategy, coverage, bugs found | draft done |
| Mon Jan 11 to Thu Jan 14 | Classes start. 1 to 2 hours an evening: bug fixes, RP2350 host script, README polish | no open bugs |
| Fri Jan 15 | Final GDS + precheck, tag release candidate | green on tagged commit |
| Sat Jan 16 | Polish write-up, AI-use disclosure, optional demo video | write-up final |
| Sun Jan 17 | Buffer. Make the repo public and re-run CI there | public repo green |
| Mon Jan 18 | Submit through the form Tiny Tapeout posts | submitted |

If something slips: drop engine chaining first, then the CRC unit. A clean
design with 3 protocols and a strong verification write-up still competes.
