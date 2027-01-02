/*
 * Copyright (c) 2027 Elliott Sato
 * SPDX-License-Identifier: Apache-2.0
 *
 * pem_sm: one pin engine. It runs a 16-bit instruction stream from the shared
 * instruction memory, one instruction per enabled tick, with cycle-exact
 * delays and side-set. See docs/isa.md for the instruction set.
 *
 * Pin space is 16 pins (see docs/architecture.md). The engine does not own the
 * pin registers: it emits per-cycle write masks and values, and the top level
 * merges them.
 */
`default_nettype none

module pem_sm (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        enable,
    input  wire        restart,

    // configuration (from registers)
    input  wire [15:0] clkdiv,
    input  wire [15:0] execctrl,
    input  wire [15:0] shiftctrl,
    input  wire [15:0] pinctrl0,
    input  wire [15:0] pinctrl1,
    input  wire [15:0] crcpoly,
    input  wire [15:0] crcctrl,
    input  wire [3:0]  chainctrl,   // [1] trigger on timed-WAIT timeout, [3:2] IRQ NEXT condition

    // instruction fetch: pc, plus the same value as a one-hot select so the
    // fetch is one AND-OR level deep instead of a 5-level mux tree on pc
    output reg  [4:0]  pc,
    output reg  [31:0] pc_oh,
    output reg  [15:0] crc,
    input  wire [15:0] instr,

    // pins
    input  wire [15:0] pins_in,
    output reg  [15:0] pin_out_mask,
    output reg  [15:0] pin_out_val,
    output reg  [15:0] pin_oe_mask,
    output reg  [15:0] pin_oe_val,

    // TX FIFO (host -> engine)
    input  wire        tx_empty,
    input  wire [15:0] tx_data,
    output reg         tx_pop,

    // RX FIFO (engine -> host)
    input  wire        rx_full,
    output reg         rx_push,
    output reg  [15:0] rx_data,

    // shared IRQ flags
    input  wire [7:0]  irq_flags,
    output reg  [7:0]  irq_set,
    output reg  [7:0]  irq_clr,

    // chain trigger: trig_q is this engine's trigger, registered, so nothing
    // combinational crosses between engines; trig_in is the previous engine's
    // trig_q. A WAIT ... trig sees trig_pend | trig_in, so a trigger sent in
    // one clock can be taken in the next.
    input  wire        trig_in,
    output reg         trig_q,
    output reg         trig_pend
);
  // ---------------- configuration fields ----------------
  wire [4:0] wrap_top    = execctrl[4:0];
  wire [4:0] wrap_bottom = execctrl[9:5];
  wire [4:0] entry_pc    = execctrl[14:10];   // PC after restart

  wire       out_shr     = shiftctrl[0];
  wire       in_shr      = shiftctrl[1];
  wire       autopull    = shiftctrl[2];
  wire       autopush    = shiftctrl[3];
  wire [4:0] pull_thresh = (shiftctrl[7:4]  == 4'd0) ? 5'd16 : {1'b0, shiftctrl[7:4]};
  wire [4:0] push_thresh = (shiftctrl[11:8] == 4'd0) ? 5'd16 : {1'b0, shiftctrl[11:8]};

  wire [3:0] out_base    = pinctrl0[3:0];
  wire [4:0] out_count   = pinctrl0[8:4];
  wire [3:0] set_base    = pinctrl0[12:9];
  wire [2:0] set_count   = pinctrl0[15:13];

  wire [3:0] in_base     = pinctrl1[3:0];
  wire [3:0] side_base   = pinctrl1[7:4];
  wire [1:0] side_count  = pinctrl1[9:8];
  wire       side_pindir = pinctrl1[10];
  wire [3:0] jmp_pin     = pinctrl1[14:11];
  wire       side_opt    = pinctrl1[15];

  // ---------------- helpers ----------------
  function [15:0] rotl16(input [15:0] v, input [3:0] s);
    rotl16 = (v << s) | (v >> (5'd16 - {1'b0, s}));
  endfunction
  function [15:0] rotr16(input [15:0] v, input [3:0] s);
    rotr16 = (v >> s) | (v << (5'd16 - {1'b0, s}));
  endfunction
  function [15:0] lowmask(input [4:0] n);  // n in 0..16
    lowmask = (n >= 5'd16) ? 16'hFFFF : ((16'h1 << n) - 16'h1);
  endfunction
  function [15:0] bitrev16(input [15:0] v);
    integer i;
    for (i = 0; i < 16; i = i + 1) bitrev16[i] = v[15-i];
  endfunction
  // CRC / LFSR: one step of a w-bit MSB-first LFSR with input bit b
  function [15:0] crc_step(input [15:0] c, input b, input [15:0] poly, input [4:0] w);
    reg [15:0] m;
    begin
      m = lowmask(w);
      crc_step = ((c << 1) & m) ^ ((b ^ c[w - 5'd1]) ? (poly & m) : 16'd0);
    end
  endfunction

  // CRC configuration
  wire [4:0] crc_w        = (crcctrl[4:0] == 5'd0 || crcctrl[4:0] > 5'd16) ? 5'd16 : crcctrl[4:0];
  wire       crc_feed_out = crcctrl[5];   // bits leaving on OUT PINS
  wire       crc_feed_in  = crcctrl[6];   // bits arriving on IN PINS

  // chain trigger configuration
  wire       trig_on_timeout = chainctrl[1];
  wire [1:0] trig_cond       = chainctrl[3:2];   // IRQ NEXT: 0/3 always, 1 if CRC != 0, 2 if CRC == 0
  reg        trig_out;                           // trigger sent this clock (registered into trig_q)
  wire       trig_seen = trig_pend || trig_in;   // what WAIT ... trig sees

  // ---------------- state ----------------
  reg [15:0] x, y, osr, isr;
  reg [4:0]  osr_cnt, isr_cnt;   // bits shifted out of OSR / into ISR (0..16)
  reg [4:0]  delay_cnt;
  reg [15:0] div_cnt;
  reg        irq_armed;          // IRQ WAIT: flag already raised, now waiting

  wire [15:0] div_eff = (clkdiv == 16'd0) ? 16'd1 : clkdiv;
  wire        tick    = enable && (div_cnt >= div_eff - 16'd1);

  // ---------------- decode ----------------
  wire [2:0] op     = instr[15:13];
  wire [4:0] dsfld  = instr[12:8];
  wire [7:0] arg    = instr[7:0];
  wire [2:0] f_a    = arg[7:5];
  wire [4:0] f_b    = arg[4:0];

  // split the delay / side-set field
  wire [2:0] side_bits = {1'b0, side_count} + {2'b0, side_opt};   // field bits used by side-set
  wire [4:0] delay     = dsfld & (5'h1F >> side_bits);
  wire [4:0] side_raw  = dsfld >> (3'd5 - side_bits);
  wire       side_en   = (side_count != 2'd0) && (side_opt ? side_raw[side_count] : 1'b1);
  wire [15:0] side_val = {13'd0, side_raw[2:0]} & lowmask({3'd0, side_count});

  wire [4:0] bitcnt = (f_b == 5'd0 || f_b > 5'd16) ? 5'd16 : f_b;

  wire [15:0] pins_rel = rotr16(pins_in, in_base);
  wire        x_nz     = (x != 16'd0);
  wire        y_nz     = (y != 16'd0);
  wire        osre     = (osr_cnt >= pull_thresh);

  // OUT: data source (autopull may refill OSR in the same cycle)
  wire        need_pull   = (op == 3'b011) && autopull && osre;
  wire [15:0] osr_src     = need_pull ? tx_data : osr;
  wire [4:0]  osr_cnt_src = need_pull ? 5'd0 : osr_cnt;
  wire [15:0] out_data = out_shr ? (osr_src & lowmask(bitcnt))
                                 : ((osr_src >> (5'd16 - bitcnt)) & lowmask(bitcnt));
  wire [15:0] osr_shifted = out_shr ? ((bitcnt == 5'd16) ? 16'd0 : (osr_src >> bitcnt))
                                    : ((bitcnt == 5'd16) ? 16'd0 : (osr_src << bitcnt));
  wire [5:0]  osr_sum      = {1'b0, osr_cnt_src} + {1'b0, bitcnt};
  wire [4:0]  osr_cnt_next = (osr_sum > 6'd16) ? 5'd16 : osr_sum[4:0];

  // IN: source value and shifted ISR
  reg [15:0] in_src;
  always @(*) begin
    case (f_a)
      3'd0: in_src = pins_rel;
      3'd1: in_src = x;
      3'd2: in_src = y;
      3'd6: in_src = isr;
      3'd7: in_src = osr;
      default: in_src = 16'd0;
    endcase
  end
  wire [15:0] in_bits = in_src & lowmask(bitcnt);
  wire [15:0] isr_shifted = in_shr
      ? ((bitcnt == 5'd16) ? in_bits : ((isr >> bitcnt) | (in_bits << (5'd16 - bitcnt))))
      : ((bitcnt == 5'd16) ? in_bits : ((isr << bitcnt) | in_bits));
  wire [5:0]  isr_sum      = {1'b0, isr_cnt} + {1'b0, bitcnt};
  wire [4:0]  isr_cnt_next = (isr_sum > 6'd16) ? 5'd16 : isr_sum[4:0];
  wire        in_autopush  = (op == 3'b010) && autopush && (isr_sum >= {1'b0, push_thresh});

  // MOV: source value with operation
  reg [15:0] mov_src;
  always @(*) begin
    case (arg[2:0])
      3'd0: mov_src = pins_rel;
      3'd1: mov_src = x;
      3'd2: mov_src = y;
      3'd4: mov_src = crc;                               // CRC
      3'd5: mov_src = tx_empty ? 16'hFFFF : 16'h0000;   // STATUS
      3'd6: mov_src = isr;
      3'd7: mov_src = osr;
      default: mov_src = 16'd0;
    endcase
  end
  wire [15:0] mov_val = (arg[4:3] == 2'd1) ? ~mov_src :
                        (arg[4:3] == 2'd2) ? bitrev16(mov_src) : mov_src;

  // WAIT condition
  reg wait_ok;
  always @(*) begin
    case (arg[6:5])
      2'd0: wait_ok = (pins_in[arg[3:0]] == arg[7]);
      2'd1: wait_ok = (pins_rel[arg[3:0]] == arg[7]);
      // IRQ flag, or (arg[3] = 1) the chain trigger
      2'd2: wait_ok = (arg[3] ? trig_seen : irq_flags[arg[2:0]]) == arg[7];
      // timed wait: pin (arg[4] = 0) or IRQ flag / chain trigger (arg[4] = 1), counting Y down
      default: wait_ok = arg[4] ? ((arg[3] ? trig_seen : irq_flags[arg[2:0]]) == arg[7])
                                : (pins_rel[arg[3:0]] == arg[7]);
    endcase
  end

  // stall conditions (instruction does not complete this tick)
  reg stall;
  always @(*) begin
    case (op)
      3'b001: stall = !wait_ok && !(arg[6:5] == 2'd3 && !y_nz);   // timed wait gives up at Y = 0
      3'b010: stall = in_autopush && rx_full;
      3'b011: stall = need_pull && tx_empty;
      3'b100: stall = arg[7] ? (arg[5] && tx_empty && !(arg[6] && !osre))                        // PULL block
                             : (arg[5] && rx_full && !(arg[6] && (isr_cnt < push_thresh)));      // PUSH block
      3'b110: stall = arg[5] && (!irq_armed || irq_flags[arg[2:0]]);   // IRQ WAIT
      default: stall = 1'b0;
    endcase
  end

  // JMP condition
  reg jmp_ok;
  always @(*) begin
    case (f_a)
      3'd0: jmp_ok = 1'b1;
      3'd1: jmp_ok = !x_nz;
      3'd2: jmp_ok = x_nz;
      3'd3: jmp_ok = !y_nz;
      3'd4: jmp_ok = y_nz;
      3'd5: jmp_ok = (x != y);
      3'd6: jmp_ok = pins_in[jmp_pin];
      default: jmp_ok = !osre;
    endcase
  end

  wire [4:0] pc_seq = (pc == wrap_top) ? wrap_bottom : (pc + 5'd1);
  wire       issue  = tick && (delay_cnt == 5'd0);

  // pin write helpers
  wire [15:0] out_pin_mask = rotl16(lowmask(out_count), out_base);
  wire [15:0] set_pin_mask = rotl16(lowmask({2'b0, set_count}), set_base);
  wire [15:0] side_pin_mask = rotl16(lowmask({3'd0, side_count}), side_base);

  // ---------------- next-state logic (combinational) ----------------
  // FIFO handshakes, IRQ strobes and pin writes are combinational outputs so
  // the FIFOs / pin registers update at the same clock edge as the engine.
  reg [4:0]  n_pc, n_delay;
  reg [15:0] n_x, n_y, n_osr, n_isr;
  reg [4:0]  n_osr_cnt, n_isr_cnt;
  reg        n_irq_armed;
  reg [15:0] n_crc;
  reg        trig_consume;
  wire       crc_is_zero = (crc == 16'd0);
  wire       next_ok     = (trig_cond == 2'd1) ? !crc_is_zero :
                           (trig_cond == 2'd2) ?  crc_is_zero : 1'b1;
  // the CRC sees one bit per OUT / IN PINS: the first bit to leave the OSR
  // (the bit on out_base) or the bit read from in_base
  wire        out_feed0 = out_shr ? out_data[0] : out_data[bitcnt - 5'd1];

  always @(*) begin
    n_pc = pc; n_delay = delay_cnt;
    n_x = x; n_y = y; n_osr = osr; n_isr = isr;
    n_osr_cnt = osr_cnt; n_isr_cnt = isr_cnt;
    n_irq_armed = irq_armed;
    n_crc = crc;
    tx_pop = 1'b0; rx_push = 1'b0; rx_data = isr;
    irq_set = 8'd0; irq_clr = 8'd0;
    trig_out = 1'b0; trig_consume = 1'b0;
    pin_out_mask = 16'd0; pin_out_val = 16'd0;
    pin_oe_mask  = 16'd0; pin_oe_val  = 16'd0;

    if (tick && delay_cnt != 5'd0) n_delay = delay_cnt - 5'd1;

    if (issue) begin
      if (!stall) begin
        n_pc        = pc_seq;
        n_delay     = delay;
        n_irq_armed = 1'b0;

        case (op)
          3'b000: begin // JMP
            if (f_a == 3'd2) n_x = x - 16'd1;
            if (f_a == 3'd4) n_y = y - 16'd1;
            if (jmp_ok) n_pc = f_b;
          end
          3'b001: begin // WAIT (wait-for-1 on an IRQ flag / the trigger consumes it when it matched)
            if (wait_ok && arg[7] && (arg[6:5] == 2'd2 || (arg[6:5] == 2'd3 && arg[4]))) begin
              if (arg[3]) trig_consume = 1'b1;
              else        irq_clr[arg[2:0]] = 1'b1;
            end
            // a timed wait that gave up can tell the next engine
            if (arg[6:5] == 2'd3 && !wait_ok && trig_on_timeout) trig_out = 1'b1;
          end
          3'b010: begin // IN
            if (f_a == 3'd0 && crc_feed_in) n_crc = crc_step(crc, in_bits[0], crcpoly, crc_w);
            if (in_autopush) begin
              rx_push   = 1'b1;
              rx_data   = isr_shifted;
              n_isr     = 16'd0;
              n_isr_cnt = 5'd0;
            end else begin
              n_isr     = isr_shifted;
              n_isr_cnt = isr_cnt_next;
            end
          end
          3'b011: begin // OUT
            if (need_pull) tx_pop = 1'b1;
            if (f_a == 3'd0 && crc_feed_out) n_crc = crc_step(crc, out_feed0, crcpoly, crc_w);
            n_osr     = osr_shifted;
            n_osr_cnt = osr_cnt_next;
            case (f_a)
              3'd0: begin pin_out_mask = out_pin_mask; pin_out_val = rotl16(out_data, out_base); end
              3'd1: n_x = out_data;
              3'd2: n_y = out_data;
              3'd4: begin pin_oe_mask = out_pin_mask; pin_oe_val = rotl16(out_data, out_base); end
              3'd5: n_pc = out_data[4:0];
              3'd6: begin n_isr = out_data; n_isr_cnt = bitcnt; end
              default: ;
            endcase
          end
          3'b100: begin // PUSH / PULL
            if (arg[7]) begin // PULL
              if (!(arg[6] && !osre)) begin
                if (!tx_empty) begin
                  tx_pop = 1'b1;
                  n_osr  = tx_data;
                end else begin
                  n_osr  = x;       // non-blocking pull from an empty FIFO
                end
                n_osr_cnt = 5'd0;
              end
            end else begin    // PUSH
              if (!(arg[6] && (isr_cnt < push_thresh))) begin
                if (!rx_full) begin
                  rx_push = 1'b1;
                  rx_data = isr;
                end
                n_isr     = 16'd0;
                n_isr_cnt = 5'd0;
              end
            end
          end
          3'b101: begin // MOV
            case (f_a)
              3'd0: begin pin_out_mask = out_pin_mask; pin_out_val = rotl16(mov_val, out_base); end
              3'd1: n_x = mov_val;
              3'd2: n_y = mov_val;
              3'd5: n_pc = mov_val[4:0];
              3'd6: begin n_isr = mov_val; n_isr_cnt = 5'd0; end
              3'd7: begin n_osr = mov_val; n_osr_cnt = 5'd0; end
              3'd3: n_crc = mov_val & lowmask(crc_w);
              default: ;
            endcase
          end
          3'b110: begin // IRQ (arg[4] = 1: IRQ NEXT, a trigger to the next engine)
            if (arg[6]) irq_clr[arg[2:0]] = 1'b1;
            else if (!arg[5]) begin
              if (arg[4]) trig_out = next_ok;
              else        irq_set[arg[2:0]] = 1'b1;
            end
          end
          default: begin // SET
            case (f_a)
              3'd0: begin pin_out_mask = set_pin_mask; pin_out_val = rotl16({11'd0, f_b}, set_base); end
              3'd1: n_x = {11'd0, f_b};
              3'd2: n_y = {11'd0, f_b};
              3'd4: begin pin_oe_mask = set_pin_mask; pin_oe_val = rotl16({11'd0, f_b}, set_base); end
              default: ;
            endcase
          end
        endcase
      end else if (op == 3'b001 && arg[6:5] == 2'd3) begin
        n_y = y - 16'd1;          // timed wait: one tick less left
      end else if (op == 3'b110 && arg[5] && !irq_armed) begin
        // IRQ WAIT: raise the flag once, then stall until someone clears it
        irq_set[arg[2:0]] = 1'b1;
        n_irq_armed = 1'b1;
      end

      // side-set is applied whenever the instruction is attempted, and it
      // wins over OUT / SET / MOV on the pins it shares with them
      if (side_en) begin
        if (side_pindir) begin
          pin_oe_mask = pin_oe_mask | side_pin_mask;
          pin_oe_val  = (pin_oe_val & ~side_pin_mask) | (rotl16(side_val, side_base) & side_pin_mask);
        end else begin
          pin_out_mask = pin_out_mask | side_pin_mask;
          pin_out_val  = (pin_out_val & ~side_pin_mask) | (rotl16(side_val, side_base) & side_pin_mask);
        end
      end
    end
  end

  // ---------------- state registers ----------------
  always @(posedge clk) begin
    if (!rst_n || restart) begin
      pc        <= entry_pc;
      pc_oh     <= 32'd1 << entry_pc;
      x         <= 16'd0;
      y         <= 16'd0;
      osr       <= 16'd0;
      isr       <= 16'd0;
      osr_cnt   <= 5'd16;   // OSR starts empty
      isr_cnt   <= 5'd0;
      delay_cnt <= 5'd0;
      div_cnt   <= 16'd0;
      irq_armed <= 1'b0;
      crc       <= 16'd0;
    end else if (enable) begin
      div_cnt   <= tick ? 16'd0 : div_cnt + 16'd1;
      pc        <= n_pc;
      pc_oh     <= 32'd1 << n_pc;
      x         <= n_x;
      y         <= n_y;
      osr       <= n_osr;
      isr       <= n_isr;
      osr_cnt   <= n_osr_cnt;
      isr_cnt   <= n_isr_cnt;
      delay_cnt <= n_delay;
      irq_armed <= n_irq_armed;
      crc       <= n_crc;
    end
  end

  // the trigger latch runs every clock, enabled or not, so no trigger is lost
  always @(posedge clk) begin
    if (!rst_n || restart) begin
      trig_pend <= 1'b0;
      trig_q    <= 1'b0;
    end else begin
      trig_pend <= trig_seen && !trig_consume;
      trig_q    <= trig_out;
    end
  end
endmodule
