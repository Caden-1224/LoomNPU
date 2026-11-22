SIM ?= verilator
TOPLEVEL_LANG ?= verilog
VERILOG_SOURCES = $(PWD)/../rtl/core_top.sv
TOPLEVEL = core_top
MODULE = test_m0
EXTRA_ARGS += --trace
include $(shell cocotb-config --makefiles)/Makefile.sim
