# LoomNPU

借鉴 Google Coral NPU 解耦思想的简化自研 RISC-V 标量核 + 精简向量单元（建设中）。

## 目录

- `rtl/`：SystemVerilog 源码
- `tb/`：cocotb 测试与 hex 程序

## 仿真

环境为 WSL2 Ubuntu-22.04 + Verilator + cocotb，入口见 `tb/Makefile`。
