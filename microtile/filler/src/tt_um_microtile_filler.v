/*
 * Copyright (c) 2026 Tiny Tapeout
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

// Filler for an empty slot of a micro tile container: outputs tied low, inputs unused.
module tt_um_microtile_filler (
    input  wire [7:0] ui_in,   // Dedicated inputs
    output wire [7:0] uo_out,  // Dedicated outputs
    input  wire       clk,     // clock
    input  wire       rst_n    // reset_n - low to reset
);

  assign uo_out = 8'h00;

  // List all unused inputs to prevent warnings
  wire _unused = &{ui_in, clk, rst_n, 1'b0};

endmodule
