/*
 * Copyright (c) 2027 Elliott Sato
 * SPDX-License-Identifier: Apache-2.0
 *
 * pem_fifo: small synchronous FIFO (default 4 x 16) used between the host
 * port and each pin engine. Push and pop in the same cycle are allowed.
 * Push when full and pop when empty are ignored.
 */
`default_nettype none

module pem_fifo #(
    parameter WIDTH = 16,
    parameter DEPTH_LOG2 = 2
) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             flush,
    input  wire             push,
    input  wire [WIDTH-1:0] din,
    input  wire             pop,
    output wire [WIDTH-1:0] dout,   // head of the FIFO (valid when !empty)
    output wire             full,
    output wire             afull,  // one free slot left
    output wire             empty
);
  localparam DEPTH = 1 << DEPTH_LOG2;

  reg [WIDTH-1:0] mem [0:DEPTH-1];
  reg [DEPTH_LOG2-1:0] rd_ptr, wr_ptr;
  reg [DEPTH_LOG2:0]   count;

  assign empty = (count == 0);
  assign full  = (count == DEPTH);
  assign afull = (count == DEPTH - 1);
  assign dout  = mem[rd_ptr];

  wire do_push = push && (!full || pop);
  wire do_pop  = pop && !empty;

  integer k;
  always @(posedge clk) begin
    if (!rst_n) begin
      for (k = 0; k < DEPTH; k = k + 1) mem[k] <= {WIDTH{1'b0}};
    end else if (do_push && !flush) begin
      mem[wr_ptr] <= din;
    end
  end

  always @(posedge clk) begin
    if (!rst_n || flush) begin
      rd_ptr <= 0;
      wr_ptr <= 0;
      count  <= 0;
    end else begin
      if (do_push) begin
        wr_ptr <= wr_ptr + 1'b1;
      end
      if (do_pop) rd_ptr <= rd_ptr + 1'b1;
      case ({do_push, do_pop})
        2'b10: count <= count + 1'b1;
        2'b01: count <= count - 1'b1;
        default: ;
      endcase
    end
  end
endmodule
