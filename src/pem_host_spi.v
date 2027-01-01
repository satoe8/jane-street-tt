/*
 * Copyright (c) 2027 Elliott Sato
 * SPDX-License-Identifier: Apache-2.0
 *
 * pem_host_spi: SPI target (mode 0, MSB first) that gives the host
 * (e.g. the demo board's RP2350) access to instruction memory and registers.
 * SCK, CS_n and MOSI are oversampled in the system clock domain, so SCK must
 * be at most clk/8.
 *
 * Transaction: CS_n low, then bytes:
 *   [cmd] [addr] [data_hi data_lo]*
 *   cmd 0x01 WRITE_IMEM  words go to imem[addr], addr auto-increments
 *   cmd 0x02 READ_IMEM   words come back on MISO, addr auto-increments
 *   cmd 0x03 WRITE_REG   words go to reg[addr] (address does not increment,
 *                        so a burst to a TX FIFO register pushes many words)
 *   cmd 0x04 READ_REG    words come back from reg[addr] (no increment; a burst
 *                        on an RX FIFO register pops one word per 16 bits)
 * A read's side effect (FIFO pop) happens only after the host has clocked out
 * the whole 16-bit word.
 */
`default_nettype none

module pem_host_spi (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        sck_in,
    input  wire        cs_n_in,
    input  wire        mosi_in,
    output wire        miso,

    // write port
    output reg         wr_en,
    output reg         wr_imem,      // 1 = imem, 0 = register
    output reg  [7:0]  wr_addr,
    output reg  [15:0] wr_data,

    // read port: rd_data is combinational for rd_addr; rd_ack pulses when a
    // read word has been fully shifted out (used to pop FIFOs)
    output reg         rd_imem,
    output reg  [7:0]  rd_addr,
    input  wire [15:0] rd_data,
    output reg         rd_ack
);
  localparam CMD_WR_IMEM = 8'h01;
  localparam CMD_RD_IMEM = 8'h02;
  localparam CMD_WR_REG  = 8'h03;
  localparam CMD_RD_REG  = 8'h04;

  // 2-flop synchronisers
  reg [2:0] sck_s, cs_s;
  reg [1:0] mosi_s;
  always @(posedge clk) begin
    if (!rst_n) begin
      sck_s  <= 3'b000;
      cs_s   <= 3'b111;
      mosi_s <= 2'b00;
    end else begin
      sck_s  <= {sck_s[1:0], sck_in};
      cs_s   <= {cs_s[1:0], cs_n_in};
      mosi_s <= {mosi_s[0], mosi_in};
    end
  end
  wire cs_active = !cs_s[1];
  wire sck_rise  = cs_active && (sck_s[2:1] == 2'b01);
  wire sck_fall  = cs_active && (sck_s[2:1] == 2'b10);

  reg [2:0]  bit_cnt;
  reg [6:0]  sh_in;
  reg [7:0]  sh_out;
  reg [1:0]  byte_idx;     // 0 = cmd, 1 = addr, 2 = hi, 3 = lo (then 2,3,...)
  reg [7:0]  cmd;
  reg [7:0]  data_hi;
  reg        load_pending; // load a fresh byte on the next falling edge
  reg [7:0]  lo_hold;      // low byte of the word being read

  wire [7:0] rx_byte  = {sh_in, mosi_s[1]};
  wire       is_read  = (cmd == CMD_RD_IMEM) || (cmd == CMD_RD_REG);

  assign miso = cs_active ? sh_out[7] : 1'b0;

  always @(posedge clk) begin
    wr_en  <= 1'b0;
    rd_ack <= 1'b0;
    if (!rst_n || !cs_active) begin
      bit_cnt      <= 3'd0;
      sh_in        <= 7'd0;
      sh_out       <= 8'd0;
      byte_idx     <= 2'd0;
      load_pending <= 1'b0;
      if (!rst_n) begin
        cmd     <= 8'd0;
        data_hi <= 8'd0;
        lo_hold <= 8'd0;
        wr_imem <= 1'b0;
        wr_addr <= 8'd0;
        wr_data <= 16'd0;
        rd_imem <= 1'b0;
        rd_addr <= 8'd0;
      end
    end else begin
      if (sck_rise) begin
        sh_in   <= rx_byte[6:0];
        bit_cnt <= bit_cnt + 1'b1;
        if (bit_cnt == 3'd7) begin
          load_pending <= 1'b1;
          case (byte_idx)
            2'd0: begin
              cmd      <= rx_byte;
              byte_idx <= 2'd1;
            end
            2'd1: begin
              wr_addr  <= rx_byte;
              rd_addr  <= rx_byte;
              wr_imem  <= (cmd == CMD_WR_IMEM);
              rd_imem  <= (cmd == CMD_RD_IMEM);
              byte_idx <= 2'd2;
            end
            2'd2: begin
              data_hi  <= rx_byte;
              byte_idx <= 2'd3;
            end
            default: begin  // low byte: finish the word
              byte_idx <= 2'd2;
              if (cmd == CMD_WR_IMEM || cmd == CMD_WR_REG) begin
                wr_en   <= 1'b1;
                wr_data <= {data_hi, rx_byte};
              end
              if (is_read) rd_ack <= 1'b1;
            end
          endcase
        end
      end

      if (sck_fall) begin
        if (load_pending) begin
          load_pending <= 1'b0;
          if (is_read && byte_idx == 2'd2) begin
            sh_out  <= rd_data[15:8];
            lo_hold <= rd_data[7:0];
          end else if (is_read && byte_idx == 2'd3) begin
            sh_out <= lo_hold;
          end else begin
            sh_out <= 8'd0;
          end
        end else begin
          sh_out <= {sh_out[6:0], 1'b0};
        end
      end

      // imem addresses advance once the word has been written / read
      if (wr_en && wr_imem) wr_addr <= wr_addr + 1'b1;
      if (rd_ack && rd_imem) rd_addr <= rd_addr + 1'b1;
    end
  end
endmodule
