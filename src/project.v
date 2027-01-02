/*
 * Copyright (c) 2027 Elliott Sato
 * SPDX-License-Identifier: Apache-2.0
 *
 * PEM: a reprogrammable protocol emulator for Tiny Tapeout (IHP 130nm).
 *
 * NUM_SM small pin engines share a 32 x 16-bit instruction memory. The host
 * loads programs and moves data through an SPI target port on ui_in[2:0] /
 * uo_out[0]. See docs/architecture.md and docs/isa.md.
 *
 * Pin map
 *   ui_in[0]   host SCK        uo_out[0]    host MISO
 *   ui_in[1]   host CS_n       uo_out[7:1]  engine pins 8..14 (output only)
 *   ui_in[2]   host MOSI       uio[7:0]     engine pins 0..7 (bidirectional)
 *   ui_in[7:3] engine pins 8..12 (input only)
 */
`default_nettype none

module tt_um_satoe8_pem #(
    parameter NUM_SM = 2
) (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);
  localparam [15:0] PEM_ID = 16'hE301;   // chip id / version read at register 0x00

  // ---------------- reset synchroniser ----------------
  reg [1:0] rst_sync;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) rst_sync <= 2'b00;
    else        rst_sync <= {rst_sync[0], 1'b1};
  end
  wire rstn = rst_sync[1];

  // ---------------- engine pin inputs (synchronised) ----------------
  reg [12:0] pin_sync1, pin_sync2;
  always @(posedge clk) begin
    if (!rstn) begin
      pin_sync1 <= 13'd0;
      pin_sync2 <= 13'd0;
    end else begin
      pin_sync1 <= {ui_in[7:3], uio_in};
      pin_sync2 <= pin_sync1;
    end
  end
  wire [15:0] pins_in = {3'b000, pin_sync2};

  // ---------------- host port ----------------
  wire        h_wr_en, h_wr_imem, h_rd_imem, h_rd_ack, h_miso;
  wire [7:0]  h_wr_addr, h_rd_addr;
  wire [15:0] h_wr_data;
  reg  [15:0] h_rd_data;

  pem_host_spi host (
      .clk(clk), .rst_n(rstn),
      .sck_in(ui_in[0]), .cs_n_in(ui_in[1]), .mosi_in(ui_in[2]), .miso(h_miso),
      .wr_en(h_wr_en), .wr_imem(h_wr_imem), .wr_addr(h_wr_addr), .wr_data(h_wr_data),
      .rd_imem(h_rd_imem), .rd_addr(h_rd_addr), .rd_data(h_rd_data), .rd_ack(h_rd_ack)
  );

  wire reg_wr = h_wr_en && !h_wr_imem;

  // ---------------- instruction memory (32 x 16, flops for now) ----------------
  // Reset to 0 so no flop is ever unknown: silicon flops power up random, and
  // gate-level simulation showed unknown instruction bits leaking into the pin
  // logic of a disabled engine.
  reg [15:0] imem [0:31];
  integer k;
  always @(posedge clk) begin
    if (!rstn) begin
      for (k = 0; k < 32; k = k + 1) imem[k] <= 16'd0;
    end else if (h_wr_en && h_wr_imem) begin
      imem[h_wr_addr[4:0]] <= h_wr_data;
    end
  end

  // ---------------- global registers ----------------
  reg  [NUM_SM-1:0] sm_enable;
  reg  [7:0]        irq_flags;
  reg  [15:0]       od_mask;      // open-drain pins
  reg  [15:0]       pin_out, pin_oe;

  // per-engine registers (held inside g_sm, exported here for readback)
  wire [15:0] r_clkdiv   [0:NUM_SM-1];
  wire [15:0] r_execctrl [0:NUM_SM-1];
  wire [15:0] r_shiftctl [0:NUM_SM-1];
  wire [15:0] r_pinctrl0 [0:NUM_SM-1];
  wire [15:0] r_pinctrl1 [0:NUM_SM-1];
  wire [15:0] r_crcpoly  [0:NUM_SM-1];
  wire [15:0] r_crcctrl  [0:NUM_SM-1];
  wire [15:0] sm_crc     [0:NUM_SM-1];
  wire [3:0]  r_chainctl [0:NUM_SM-1];
  reg  [NUM_SM-1:0] sm_restart;

  // engine wires
  wire [4:0]  sm_pc        [0:NUM_SM-1];
  wire [31:0] sm_pc_oh     [0:NUM_SM-1];
  wire [15:0] sm_out_mask  [0:NUM_SM-1];
  wire [15:0] sm_out_val   [0:NUM_SM-1];
  wire [15:0] sm_oe_mask   [0:NUM_SM-1];
  wire [15:0] sm_oe_val    [0:NUM_SM-1];
  wire [7:0]  sm_irq_set   [0:NUM_SM-1];
  wire [7:0]  sm_irq_clr   [0:NUM_SM-1];
  wire [NUM_SM-1:0] tx_full, tx_afull, tx_empty, rx_full, rx_afull, rx_empty, tx_pop, rx_push;
  wire [15:0] tx_head [0:NUM_SM-1];
  wire [15:0] rx_head [0:NUM_SM-1];
  wire [15:0] rx_din  [0:NUM_SM-1];
  // engine chaining: engine g talks to engine (g+1) mod NUM_SM (a ring)
  wire [NUM_SM-1:0] sm_trig, sm_trig_pend, chain_data;
  wire [NUM_SM-1:0] link_v;      // a chained word in flight into engine g's TX FIFO

  // register address decode: 0x00-0x0F global, 0x10*(n+1) + k per engine
  wire [3:0] wr_sm  = h_wr_addr[7:4] - 4'd1;
  wire [3:0] rd_sm  = h_rd_addr[7:4] - 4'd1;
  wire       wr_glb = (h_wr_addr[7:4] == 4'd0);
  wire       rd_glb = (h_rd_addr[7:4] == 4'd0);

  genvar g;
  generate
    for (g = 0; g < NUM_SM; g = g + 1) begin : g_sm
      wire wr_this = reg_wr && !wr_glb && (wr_sm == g);
      wire rd_this = !h_rd_imem && !rd_glb && (rd_sm == g);

      // neighbours in the chaining ring
      localparam integer UP = (g + NUM_SM - 1) % NUM_SM;   // feeds this engine
      localparam integer DN = (g + 1) % NUM_SM;            // this engine feeds

      reg [15:0] clkdiv, execctrl, shiftctl, pinctrl0, pinctrl1, crcpoly, crcctrl;
      reg [3:0]  chainctl;
      always @(posedge clk) begin
        if (!rstn) begin
          clkdiv   <= 16'd1;
          execctrl <= 16'h001F;   // wrap_top = 31, wrap_bottom = 0
          shiftctl <= 16'd0;
          pinctrl0 <= 16'd0;
          pinctrl1 <= 16'd0;
          crcpoly  <= 16'd0;
          crcctrl  <= 16'd0;
          chainctl <= 4'd0;
        end else if (wr_this) begin
          case (h_wr_addr[3:0])
            4'h2: clkdiv   <= h_wr_data;
            4'h3: execctrl <= h_wr_data;
            4'h4: shiftctl <= h_wr_data;
            4'h5: pinctrl0 <= h_wr_data;
            4'h6: pinctrl1 <= h_wr_data;
            4'h8: crcpoly  <= h_wr_data;
            4'h9: crcctrl  <= h_wr_data;
            4'hB: chainctl <= h_wr_data[3:0];
            default: ;
          endcase
        end
      end
      assign r_clkdiv[g]   = clkdiv;
      assign r_execctrl[g] = execctrl;
      assign r_shiftctl[g] = shiftctl;
      assign r_pinctrl0[g] = pinctrl0;
      assign r_pinctrl1[g] = pinctrl1;
      assign r_crcpoly[g]  = crcpoly;
      assign r_crcctrl[g]  = crcctrl;
      assign r_chainctl[g] = chainctl;
      assign chain_data[g] = chainctl[0];

      // Chain link into this engine: the previous engine's push (CHAIN_DATA)
      // is registered here and lands in this TX FIFO one clock later, so no
      // combinational path runs from one engine into the next.
      reg         lnk_v;
      reg  [15:0] lnk_d;
      always @(posedge clk) begin
        if (!rstn || sm_restart[g]) begin
          lnk_v <= 1'b0;
          lnk_d <= 16'd0;
        end else begin
          lnk_v <= chain_data[UP] && rx_push[UP];
          if (chain_data[UP] && rx_push[UP]) lnk_d <= rx_din[UP];
        end
      end
      assign link_v[g] = lnk_v;

      // TX FIFO: fed by the host, or by the link when the previous engine has
      // CHAIN_DATA set (host writes to this TX FIFO are then ignored)
      wire        host_tx_wr = wr_this && h_wr_addr[3:0] == 4'h0;
      wire        tx_push_in = lnk_v || (host_tx_wr && !chain_data[UP]);
      wire [15:0] tx_din_in  = lnk_v ? lnk_d : h_wr_data;
      // this engine's pushes go to its own RX FIFO, or over the link to the
      // next TX FIFO; a word in flight counts toward that FIFO's 4 words
      wire        push_full  = chain_data[g] ? (tx_full[DN] || (tx_afull[DN] && link_v[DN]))
                                             : rx_full[g];

      pem_fifo txf (
          .clk(clk), .rst_n(rstn), .flush(sm_restart[g]),
          .push(tx_push_in), .din(tx_din_in),
          .pop(tx_pop[g]), .dout(tx_head[g]), .full(tx_full[g]), .afull(tx_afull[g]), .empty(tx_empty[g])
      );
      pem_fifo rxf (
          .clk(clk), .rst_n(rstn), .flush(sm_restart[g]),
          .push(rx_push[g] && !chain_data[g]), .din(rx_din[g]),
          .pop(h_rd_ack && rd_this && h_rd_addr[3:0] == 4'h1), .dout(rx_head[g]),
          .full(rx_full[g]), .afull(rx_afull[g]), .empty(rx_empty[g])
      );

      // fetch: OR of the words whose one-hot select bit is set (exactly one)
      reg [15:0] instr;
      integer w;
      always @(*) begin
        instr = 16'd0;
        for (w = 0; w < 32; w = w + 1)
          instr = instr | (imem[w] & {16{sm_pc_oh[g][w]}});
      end

      pem_sm sm (
          .clk(clk), .rst_n(rstn), .enable(sm_enable[g]), .restart(sm_restart[g]),
          .clkdiv(r_clkdiv[g]), .execctrl(r_execctrl[g]), .shiftctrl(r_shiftctl[g]),
          .pinctrl0(r_pinctrl0[g]), .pinctrl1(r_pinctrl1[g]),
          .crcpoly(r_crcpoly[g]), .crcctrl(r_crcctrl[g]), .crc(sm_crc[g]),
          .chainctrl(r_chainctl[g]),
          .pc(sm_pc[g]), .pc_oh(sm_pc_oh[g]), .instr(instr),
          .pins_in(pins_in),
          .pin_out_mask(sm_out_mask[g]), .pin_out_val(sm_out_val[g]),
          .pin_oe_mask(sm_oe_mask[g]), .pin_oe_val(sm_oe_val[g]),
          .tx_empty(tx_empty[g]), .tx_data(tx_head[g]), .tx_pop(tx_pop[g]),
          .rx_full(push_full), .rx_push(rx_push[g]), .rx_data(rx_din[g]),
          .irq_flags(irq_flags), .irq_set(sm_irq_set[g]), .irq_clr(sm_irq_clr[g]),
          .trig_in(sm_trig[UP]), .trig_q(sm_trig[g]), .trig_pend(sm_trig_pend[g])
      );
    end
  endgenerate

  // global registers, IRQ flags and pin merge (higher engine index wins)
  integer i;
  reg [15:0] nxt_out, nxt_oe;
  reg [7:0]  nxt_irq;
  always @(*) begin
    nxt_out = pin_out;
    nxt_oe  = pin_oe;
    nxt_irq = irq_flags;
    if (reg_wr && h_wr_addr == 8'h03) nxt_irq = nxt_irq & ~h_wr_data[7:0];  // write 1 to clear
    for (i = 0; i < NUM_SM; i = i + 1) begin
      nxt_out = (nxt_out & ~sm_out_mask[i]) | (sm_out_val[i] & sm_out_mask[i]);
      nxt_oe  = (nxt_oe  & ~sm_oe_mask[i])  | (sm_oe_val[i]  & sm_oe_mask[i]);
      nxt_irq = (nxt_irq & ~sm_irq_clr[i]) | sm_irq_set[i];
    end
  end

  always @(posedge clk) begin
    if (!rstn) begin
      sm_enable  <= {NUM_SM{1'b0}};
      sm_restart <= {NUM_SM{1'b0}};
      irq_flags  <= 8'd0;
      od_mask    <= 16'd0;
      pin_out    <= 16'd0;
      pin_oe     <= 16'd0;
    end else begin
      sm_restart <= {NUM_SM{1'b0}};
      pin_out    <= nxt_out;
      pin_oe     <= nxt_oe;
      irq_flags  <= nxt_irq;
      if (reg_wr && wr_glb) begin
        case (h_wr_addr[3:0])
          4'h1: begin
            sm_enable  <= h_wr_data[NUM_SM-1:0];
            sm_restart <= h_wr_data[8 +: NUM_SM];
          end
          4'h4: od_mask <= h_wr_data;
          default: ;
        endcase
      end
    end
  end

  // status word: 4 bits per engine {rx_empty, rx_full, tx_empty, tx_full}
  reg [15:0] status;
  always @(*) begin
    status = 16'd0;
    for (i = 0; i < NUM_SM; i = i + 1)
      status[4*i +: 4] = {rx_empty[i], rx_full[i], tx_empty[i], tx_full[i]};
  end

  // host read mux
  always @(*) begin
    h_rd_data = 16'd0;
    if (h_rd_imem) begin
      h_rd_data = imem[h_rd_addr[4:0]];
    end else if (rd_glb) begin
      case (h_rd_addr[3:0])
        4'h0: h_rd_data = PEM_ID;
        4'h1: h_rd_data = {8'd0, {(8-NUM_SM){1'b0}}, sm_enable};
        4'h2: h_rd_data = status;
        4'h3: h_rd_data = {8'd0, irq_flags};
        4'h4: h_rd_data = od_mask;
        4'h5: h_rd_data = pins_in;
        4'h6: h_rd_data = pin_out;
        4'h7: h_rd_data = pin_oe;
        default: ;
      endcase
    end else begin
      for (i = 0; i < NUM_SM; i = i + 1) begin
        if (rd_sm == i) begin
          case (h_rd_addr[3:0])
            4'h1: h_rd_data = rx_empty[i] ? 16'd0 : rx_head[i];   // empty FIFO reads 0
            4'h2: h_rd_data = r_clkdiv[i];
            4'h3: h_rd_data = r_execctrl[i];
            4'h4: h_rd_data = r_shiftctl[i];
            4'h5: h_rd_data = r_pinctrl0[i];
            4'h6: h_rd_data = r_pinctrl1[i];
            4'h7: h_rd_data = {11'd0, sm_pc[i]};
            4'h8: h_rd_data = r_crcpoly[i];
            4'h9: h_rd_data = r_crcctrl[i];
            4'hA: h_rd_data = sm_crc[i];
            4'hB: h_rd_data = {7'd0, sm_trig_pend[i] | sm_trig[(i + NUM_SM - 1) % NUM_SM], 4'd0, r_chainctl[i]};
            default: ;
          endcase
        end
      end
    end
  end

  // ---------------- pads ----------------
  // open-drain pins: drive low when the engine writes 0 (with pindir = 1),
  // float when it writes 1
  wire [15:0] oe_eff  = (pin_oe & ~od_mask) | (pin_oe & od_mask & ~pin_out);
  wire [15:0] out_eff = pin_out & ~od_mask;

  assign uio_out = out_eff[7:0];
  assign uio_oe  = oe_eff[7:0];
  assign uo_out  = {out_eff[14:8], h_miso};

  wire _unused = &{ena, oe_eff[15:8], out_eff[15], 1'b0};

endmodule
