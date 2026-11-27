# 开发笔记

本文件按时间顺序记录每次开发的重要数据、实现方法与踩坑。规则见 `AGENTS.md` 的「开发笔记」一节。

## 2026-11-22 · M0 单周期 RV32I 子集核

### 里程碑

完成 M0 spec 的 6 张票：01 环境、02 最小核、03 算术/逻辑/立即数、04 LW/SW、05 分支与跳转、06 全量回归与周期基线。

### 重要数据

- 工具链：WSL2 Ubuntu-22.04；Verilator **5.028**（源码安装，`/usr/local/bin/verilator`）；cocotb **1.9.2**（Python 3.10）；GTKWave **3.3.104**。
- 指令集：13 条 RV32I 子集，全部标准编码：ADD / SUB / AND / OR / XOR / SLT / ADDI / LUI / LW / SW / BEQ / BNE / JAL。
- 回归：14 个 cocotb 定向测试，**14/14 PASS，0 skip**。
- 周期基线：`tb/hex/loop.hex` 动态 17 条指令，第 17 周期末进入自环；**CPI = 1.0**。
- 关键测试值：RAW 链 x1=3 / x2=6 / x3=9；LW/SW 往返 dmem[4]=42；JAL 链接 x2=8（PC=4 + 4）；SLT 有符号 -1 < 1 得 1。
- 关键提交：`268c3a1`（02 最小核）→ `d81512d`（03 算术）→ `806d625`（04 访存）→ `2ea94ed`（05 分支）→ `c0b89d2`（06 基线）→ `14ed8e3`（审查修复）。

### 实现方法

- **单周期组织**：一个 `always_ff @(posedge clk)` 内完成 fetch → decode → execute → writeback；块内用阻塞赋值算好 `wb_en / wb_rd / wb_data / next_pc`，最后统一非阻塞更新 `regs` 与 `pc`。
- **存储**：Harvard 式顶层数组 `imem[0:255]` / `dmem[0:255]`；`pc[9:2]` 作字索引；LW/SW 忽略地址低 2 位（字对齐天花板）。
- **x0**：复位后 `regs[0]` 恒 0；所有写回统一加 `if (wb_en && wb_rd != 0)` 守卫，读侧不需要额外 mux。
- **立即数**：I/S/B/J 四种拼接严格按 RV32I 手册位序重排；SLT 用 `$signed` 比较。
- **复位**：同步高电平，pc=0、regs 全清；dmem 不参与复位，由程序自己的 SW 初始化。
- **验证缝**：唯一测试缝是 `core_top` 顶层（clk/rst + 顶层数组）；测试只断言架构状态与周期数。cocotb 读信号需 `await ReadOnly()`，ReadOnly 相位不能写 rst，释放复位前用 `Timer(1ns)` 回到可写相位。
- **测试组织**：`tb/test_m0.py` 共用 `load_hex / do_reset / run_cycles / read_reg / boot` helper；hex 文件保持纯 8 位格式，逐行汇编与期望见 `tb/hex/README.md`。
- **文档**：`docs/m0-cycle-baseline.md` 记录基线程序、实测数据、环境版本与复现命令。

### 踩坑

- 首次 apt 被 dpkg 中断，`dpkg --configure -a` 后重装成功。
- `await RisingEdge(clk)` 后立即读信号会读到旧值，必须再 `await ReadOnly()` 等 always_ff 的非阻塞更新落定。
- `/mnt/d` 跨文件系统构建有 clock skew 警告且慢；迁到 WSL ext4 后消失并明显加速。

## 2026-11-23 · WSL 公开仓库拆分

### 重要数据

- 私有工作区：`D:\Desktop\LoomNPU`（保留 `.scratch` / `.agents` / `AGENTS.md` / `LoomNPU.md`）。
- 公开仓库：`/home/caden/work/LoomNPU`（WSL ext4），18 个文件；按 M0 六个里程碑拆成 6 个提交（`74d4d8d` 2026-11-10 → `d29ac0f` 2026-11-23）。
- 公开仓库内容：`rtl/`、`tb/`、`README.md`、`.gitignore`；不含 docs、GLOSSARY、LoomNPU 规划文档与 AI 脚手架。
- 公开仓库回归：14/14 PASS（WSL 原生 ext4）。

### 实现方法

- 用 `git archive --format=tar HEAD -- rtl tb` 从私有仓库导出白名单文件，避免把私有 git 历史与文档带到公开仓库。
- 公开仓库新建独立历史，不复制 D 盘仓库的 `.git`；六个提交按 01-06 票的内容顺序拆分，日期从 11-10 分布到 11-23，最终树与工作区一致。
- 后续以公开仓库为代码主仓库；私有仓库保留规划与过程资料。

## 2026-11-23 · M1 票 01：双核选档（prefactor）

### 里程碑

M1 票 01 完成：`tb/Makefile` 增加 `CORE` 选档（m0 / m1a / m1b），testbench 公共 helper 抽成 `tb/common.py`，test_m0.py 只改导入。M0 基线核 `rtl/core_top.sv` 一字未动。流水线 RTL 与 M1a/M1b 测试分别属于 02 / 03 票，本票刻意留空，选这两档时由 make 直接报错。

### 重要数据

- 环境：WSL2 Ubuntu-22.04 ext4 `/home/caden/work/LoomNPU`；Verilator **5.028**、cocotb **1.9.2**（Python 3.10）。
- `make CORE=m0`（清 `sim_build`）：**TESTS=14 PASS=14 FAIL=0 SKIP=0**，sim time 1572.01 ns；构建目录 `sim_build/m0`。
- 第二次 `make CORE=m0`：**0 次 `verilator -cc`**（同档复用），仍 14/14 PASS。
- 默认 `make`（`CORE ?= m0`）：**14/14 PASS，0 skip**。
- `make CORE=m1a` / `CORE=m1b`：exit=**2**，`No rule to make target '.../rtl/core_m1.sv'`；`make CORE=bogus`：exit=**2**，`Makefile:16: *** CORE 只能是 m0 / m1a / m1b`。
- 文件 md5：`tb/Makefile` `6bb77bafd09cf85c8b9f9f371b2afbba`；`tb/common.py` `0585bca4a336f8ba50947c646497e2d9`；`tb/test_m0.py` `0b0961a1e47e6c798271e814484bd36b`；`rtl/core_top.sv` `d79d6e4aaaa831ada85c7e7928f38386`（未改）。

### 实现方法

- **选档**：`CORE ?= m0` + 一条 `filter` 白名单校验；`VERILOG_SOURCES` 用 `$(if $(filter m0,$(CORE)),core_top,core_m1).sv` 切换，`MODULE = test_$(CORE)`。三档只差一个文件名与一个测试模块名，不再每档重复赋值。
- **不做假绿**：未知 `CORE` 由 `$(error)` 停；m1a/m1b 在 02/03 票之前缺 `rtl/core_m1.sv`，make 自己报「No rule to make target」并指名缺的文件。刻意不写 `$(wildcard)` 存在性守卫——那是给不存在的文件写脚手架，make 的报错已经够清楚。
- **每档独立构建目录**：`SIM_BUILD := sim_build/$(CORE)`。cocotb 的构建依赖只有 `VERILOG_SOURCES`，`MODULE` 与编译参数变了不会重编；共用目录时换档会复用上一档的 `Vtop`。
- **FORWARD 走 `COMPILE_ARGS`**：cocotb `Makefile.verilator` 把 `EXTRA_ARGS` 同时传给 `verilator -cc`（第 64 行）与仿真运行时（第 74 行），`-G` 只属于编译期，因此 `COMPILE_ARGS += -GFORWARD=1`；`make -p CORE=m1b` 已确认生效。
- **helper 抽取**：`HEX_DIR / load_hex / do_reset / run_cycles / read_reg / boot` 逐字搬到 `tb/common.py`，行为零改动；test_m0.py 只留 `from common import boot, do_reset, read_reg, run_cycles`。cocotb 的 `Makefile.sim` 自带 `export PYTHONPATH := $(PWD):...`，导入开箱可用。

### 踩坑与修复

- **换档复用 `sim_build` 是本次唯一的真坑**：cocotb 只把源文件当依赖，`MODULE`/`COMPILE_ARGS` 变了不重编，于是「m1b 的 `-GFORWARD=1` 从未进过 elab，却跑出 14/14 PASS」。修复是每档独立构建目录，而不是靠人肉 `rm -rf`。
- **`-G` 参数别放 `EXTRA_ARGS`**：它会被传到仿真运行时；编译期参数用 `COMPILE_ARGS`。
- 私有侧与 WSL 侧快照用 md5 对齐；`git status --short` 确认 `rtl/core_top.sv` 无改动，基线冻结有据。
- M0 的相位坑（`RisingEdge` 后须 `ReadOnly`）随 helper 搬进 common.py，未重新踩。

## 2026-11-27 · M1 票 02：M1a 五级流水全停顿核

### 里程碑

M1 票 02 完成：新增 `rtl/core_m1.sv`（模块名 core_top，FORWARD 参数就位）与 `tb/test_m1a.py` 22 项定向回归，新增 9 个 hex fixture；M0 基线核与 14 项回归未动。WSL 公开仓库两个提交：`17e8c1d`（01 选档，补交）、`a8d00e2`（02 M1a）。

### 重要数据

- 环境：WSL2 Ubuntu-22.04 ext4 `/home/caden/work/LoomNPU`；Verilator **5.028**、cocotb **1.9.2**、Python 3.10。
- `make CORE=m1a`（清 `sim_build/m1a`）：**22/22 PASS，0 skip**，sim time 3660.02 ns；`make CORE=m0`：**14/14 PASS**，1572.01 ns；clean build 无 Verilator warning。
- 精确周期 N（状态首次齐全，两边夹逼）：smoke 5 / arith 23 / x0 6 / raw 17 / lwsw 11 / lwsw_multi 25 / lwsw_neg 15 / sw_nowrite 10 / beq 20 / bne 15 / jal_link 6 / loop 42；新增 raw_d2 9 / raw_d3 9 / load_use 15 / branch_dep 13 / branch_dep_nt 12 / sw_data_dep 11 / jal_link_dep 9 / flush_probe 13 / x0_nostall 7。
- loop.hex M1a = **42**：理想 20 + 终点前停顿 14 + 4 次 taken×2；末轮 BNE 的 3 拍停顿在终点后，不计入。M0 同口径为 16（原 17 是进入自环口径）。
- md5：`core_m1.sv` `7d713db43597ef0a0031e53643301a4a`，`test_m1a.py` `f4d0760c8929cefda2cdbdb7668292b9`，`hex/README.md` `50acc0065967e2989dfb381be621d3b4`。
- M1a 周期高于 M0 属预期（4 拍填充 + 停顿 + 冲刷）；不写对 M0 的加速比。

### 实现方法

- 五级单模块分段，级间 packed struct + valid；ID 级全停顿 hazard（`raw_hazard` function 对 EX/MEM/WB 三段套用，rd≠0、x0 与未用源字段排除）；EX 决议分支/JAL，taken 同拍 flush IF/ID 与 ID/EX、flush 优先于 stall；WB 保留 rd≠0 守卫；dmem 不复位。
- 周期断言统一「N−1 未齐 / N 齐」两边夹逼；每个 docstring 写推导，按实际执行序号计（被冲刷指令不占序号）。
- 测试本地 boot 包装：每个测试开头清 256 字 dmem，再调 common.boot；用于 dmem 的 N−1 断言与 flush 探针。
- 波形用 VCD 内部信号核对：raw 的 id_stall 窗口为周期 3–5 / 7–9 / 11–13；flush_probe 在 edge8 后 if_id/id_ex valid 同拍清 0，错误路径 SW 从未进 IF/ID，ex_mem 全程无 mem_write。

### 踩坑与修复

- **dmem 在同一仿真进程的测试间残留**：RTL 按约定不复位 dmem，多个 cocotb 测试共享模型；sw_nowrite 的「第 9 拍 dmem[4] 应为 0」被前一个 lwsw 测试写入的 42 打破。修复是 test_m1a.py 的本地 boot 包装在载入程序前清 dmem（common.py 未改）。
- **flush 探针存 x3 观察不到**：x3 被正确冲刷后为 0，错误路径 SW 即使漏杀也写 0。改为 SW 存 x1=1，让漏杀在 dmem 上可见。
- **arith 的终点不是最后写回指令**：d14 SLT 写 0 与初值相同，按「状态首次齐全」N=23 而非 24。
- **x0_nostall 原程序无可观测终值**：只写 x1=0 时复位态就是终态；加 `ADDI x2,x0,7` 使无停顿/误停可区分（N=7 vs 10）。
- 票内 raw.hex 手算示例与仓库现有 fixture 不是同一程序；以实际 fixture 重推 N=17。
- 01 票的 WSL 提交一直待确认；本次按 /implement 一并提交（`17e8c1d`），02 为 `a8d00e2`。
