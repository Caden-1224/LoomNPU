# M0 / M1 / M2 / M3 选档：一次仿真只编一个核，testbench 的观测缝不变。
# 核文件顶层模块同名 core_top、端口与观测数组（regs / imem / dmem / pc，
# m2 起另有 vregs）一致，所以 test_m0 / test_m1a / test_m1b / test_m2 /
# test_m3 共用 common.py，换核只改这一行变量。
SIM ?= verilator
TOPLEVEL_LANG ?= verilog
TOPLEVEL = core_top
EXTRA_ARGS += --trace

# CORE：m0  = 单周期基线（rtl/core_top.sv，冻结不改）
#       m1a = 五级流水全停顿，m1b = 五级流水 + forwarding（同在 rtl/core_m1.sv，
#             用 FORWARD 参数区分）。m1b 档在下面用 -GFORWARD=1 编译。
#       m2  = M2 核骨架：M1b 标量前端固化（rtl/core_m2.sv，forwarding 恒开、
#             不再有参数；vregs 观测数组本档起出现，向量后端 M2 02 票起叠加）。
#       m3  = M3 命令流核（rtl/core_m3.sv）：复用 M2 标量前端与向量后端，
#             增加 VSTART / 描述符取数 / job FSM；本档起可验证空 job 闭环。
# 选未知档由上面的 $(error) 拦住，不会静默跑回 m0 冒充绿色回归。
CORE ?= m0
ifneq ($(filter m0 m1a m1b m2 m3,$(CORE)),$(CORE))
$(error CORE 只能是 m0 / m1a / m1b / m2 / m3，当前为 '$(CORE)')
endif

VERILOG_SOURCES = $(PWD)/../rtl/$(if $(filter m0,$(CORE)),core_top,$(if $(filter m2,$(CORE)),core_m2,$(if $(filter m3,$(CORE)),core_m3,core_m1))).sv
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
