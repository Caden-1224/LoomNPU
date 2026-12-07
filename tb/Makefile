# M0 / M1 / M2 / m2s / M3 选档：一次仿真只编一个核，testbench 的观测缝不变。
# 核文件顶层模块同名 core_top、端口与观测数组（regs / imem / dmem / pc，
# m2 起另有 vregs）一致，所以六个 test_<core> 共用 common.py。
SIM ?= verilator
TOPLEVEL_LANG ?= verilog
TOPLEVEL = core_top
EXTRA_ARGS += --trace

# CORE：m0  = 单周期基线（rtl/core_top.sv，冻结不改）
#       m1a = 五级流水全停顿，m1b = 五级流水 + forwarding（同在 rtl/core_m1.sv，
#             用 FORWARD 参数区分）。m1b 档在下面用 -GFORWARD=1 编译。
#       m2  = 加向量档（rtl/core_m2.sv，VECTOR_EN=1 默认）：M1b 标量前端
#             固化 + 解耦向量后端，vregs 观测数组本档起出现。
#       m2s = 纯标量档（同一份 core_m2.sv，VECTOR_EN=0）：向量后端在
#             elaboration 期剥离；共享标量 ISA，不观测 vregs。
#       m3  = M3 命令流核（rtl/core_m3.sv）：复用 M2 标量前端与向量后端，
#             增加 VSTART / 描述符取数 / job FSM；本档起可验证空 job 闭环。
#       s3  = 裸机档三（同一份 core_m3.sv）：16 KiB 指令 / 64 KiB 数据、
#             EXT_ISA=1（AUIPC/JALR/MUL/BLTU/BGEU），向量与 job 照旧启用。
#       s3s = 裸机纯标量档：与 s3 同一份源码，elaboration 期剥掉向量与命令流。
# 选未知档由上面的 $(error) 拦住，不会静默跑回 m0 冒充绿色回归。
CORE ?= m0
ifneq ($(filter m0 m1a m1b m2 m2s m3 s3 s3s,$(CORE)),$(CORE))
$(error CORE 只能是 m0 / m1a / m1b / m2 / m2s / m3 / s3 / s3s，当前为 '$(CORE)')
endif

VERILOG_SOURCES = $(PWD)/../rtl/$(if $(filter m0,$(CORE)),core_top,$(if $(filter m2 m2s,$(CORE)),core_m2,$(if $(filter m3 s3 s3s,$(CORE)),core_m3,core_m1))).sv
MODULE = test_$(CORE)

# 每档一个构建目录：cocotb 的构建依赖只有 VERILOG_SOURCES，MODULE 与编译参数变了
# 都不触发重编。共用一个 sim_build 时换档会直接跑上一档的旧二进制——m1b 的
# -GFORWARD 从未进过 elab 却照样「14/14 PASS」，那会废掉 M1a/M1b 的对比证据。
SIM_BUILD := sim_build/$(CORE)

ifeq ($(CORE),m1b)
# 编译期参数放 COMPILE_ARGS：EXTRA_ARGS 会同时传给仿真运行时，-G 只属于 elab。
COMPILE_ARGS += -GFORWARD=1
endif

ifeq ($(CORE),m2s)
# m2s 与 m2 共用 RTL，只在 elaboration 期剥掉向量后端；参数不能进 EXTRA_ARGS。
COMPILE_ARGS += -GVECTOR_EN=0
endif

ifneq ($(filter s3 s3s,$(CORE)),)
# 裸机两档的存储布局与标量 ISA 都在 elab 期定死：imem 16 KiB（字索引 12 位）、
# dmem 64 KiB（14 位）、EXT_ISA=1。三档（m3/s3/s3s）各自独立构建目录，不复用
# 旧二进制——参数变了而 VERILOG_SOURCES 没变，共用 sim_build 会静默跑旧核。
COMPILE_ARGS += -GIMEM_IDX_W=12 -GDMEM_IDX_W=14 -GEXT_ISA=1
endif

ifeq ($(CORE),s3s)
# s3s 连向量译码一起剥：custom-0 在它这里等价于未知 opcode（按 NOP 流过）。
COMPILE_ARGS += -GVECTOR_EN=0
endif

include $(shell cocotb-config --makefiles)/Makefile.sim
