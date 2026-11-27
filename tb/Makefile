# M0 / M1 双核选档：一次仿真只编一个核，testbench 的观测缝不变。
# 两个核文件顶层模块同名 core_top、端口与观测数组（regs / imem / dmem / pc）一致，
# 所以 test_m0 / test_m1a / test_m1b 共用 common.py，换核只改这一行变量。
SIM ?= verilator
TOPLEVEL_LANG ?= verilog
TOPLEVEL = core_top
EXTRA_ARGS += --trace

# CORE：m0 = 单周期基线（rtl/core_top.sv，冻结不改）
#       m1a = 五级流水全停顿，m1b = 五级流水 + forwarding（同在 rtl/core_m1.sv，
#       由 M1 的 02/03 票创建，用 FORWARD 参数区分）。
# 两档 RTL 还没写：眼下选 m1a/m1b 会因缺 rtl/core_m1.sv 由 make 直接报错并指名
# 缺的文件，不会静默跑回 m0 冒充绿色流水线回归。
CORE ?= m0
ifneq ($(filter m0 m1a m1b,$(CORE)),$(CORE))
$(error CORE 只能是 m0 / m1a / m1b，当前为 '$(CORE)')
endif

VERILOG_SOURCES = $(PWD)/../rtl/$(if $(filter m0,$(CORE)),core_top,core_m1).sv
MODULE = test_$(CORE)

# 每档一个构建目录：cocotb 的构建依赖只有 VERILOG_SOURCES，MODULE 与编译参数变了
# 都不触发重编。共用一个 sim_build 时换档会直接跑上一档的旧二进制——m1b 的
# -GFORWARD 从未进过 elab 却照样「14/14 PASS」，那会废掉 M1a/M1b 的对比证据。
SIM_BUILD := sim_build/$(CORE)

ifeq ($(CORE),m1b)
# 编译期参数放 COMPILE_ARGS：EXTRA_ARGS 会同时传给仿真运行时，-G 只属于 elab。
COMPILE_ARGS += -GFORWARD=1
endif

include $(shell cocotb-config --makefiles)/Makefile.sim
