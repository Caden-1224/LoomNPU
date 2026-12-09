# LoomNPU

以 Google 开源 Coral NPU 为第一参考架构、吸收其发射-执行分离思想的自研 RISC-V 标量核 + 精简向量单元，及配套裸机软件栈。单人边做边学项目，本文档定义项目的统一用词。

## Language

**LoomNPU**:
项目名（织机隐喻：经线纬线交错＝解耦执行，织出有序布＝按序退休）。核心方法：**以 Google 开源 Coral NPU（`google-coral/coralnpu`，Apache-2.0）为第一参考架构**，吸收其发射-执行分离组织与配置化多档思想，自主实现简化版 RISC-V 标量核 + 向量加速单元，并配套裸机软件栈。对外描述统一为「以 Google 开源 Coral NPU 为第一参考架构的 RISC-V 标量核 + 向量加速单元，支持 NPU 式命令流执行」，名字保留但不宣称是独立 NPU。
_Avoid_: 独立 NPU、NPU 加速器（指代本项目整体时）、Coral NPU 复现/分支

**Decoupled（解耦）**:
标量前端发射向量指令后不等待其完成、继续取指执行；向量后端独立执行，结果按程序序退休。本项目不做乱序执行。
_Avoid_: 乱序、out-of-order（本项目明确不含寄存器重命名/发射队列）

**Custom vector extension（自定义向量扩展）**:
已确认的精简向量指令集：VLEN=128（4×32bit lane）、v0–v7、VLE32 / VSE32 / VMAC / VXOR 四条指令；custom-0 编码，非 RVV 1.0 兼容，经内联汇编访问。逐字段布局与微架构参数见 ADR-0001。
_Avoid_: RVV、标准向量扩展、RVV intrinsics

**MUL**:
RV32M 最小子集中的一条指令：opcode `0110011`、funct7=`0000001`、funct3=`000`，结果为 `rs1 × rs2` 的低 32 位，回绕、无饱和、无标志位。m2s/m2 共享，EX 单周期完成；低 32 位乘积与有符号 / 无符号解释无关。MULH/DIV/REM 不在当前范围。
_Avoid_: 完整 RV32M（当前只实现 MUL）

**m2s / 纯标量档**:
同一份 `rtl/core_m2.sv` 在 `VECTOR_EN=0` 下的 elaboration 配置：保留 M1b 五级标量前端并共享 `MUL`，向量后端在 generate 分支中剥离。测试不观测 `vregs`；`loop.hex` 仍为 28 拍。
_Avoid_: 独立标量核文件（m2s 与 m2 同源）

**int8 ops（int8 点积 / 矩阵乘）**:
`tb/bare/int8ops.h` 的单一 API `int8_matvec(x, w, y, k, r)`：R 行 × K 列的 int8 矩阵乘（`K=1` 即点积），int32 累加按回绕处理。两档各有一份实现（标量 `mul` / 描述符 + `VLE32`/`VMAC`/`VXOR`/`VRED`），C 调用点与结果逐元素一致。行步长是 `kpad`，不是 `k`。
_Avoid_: GEMM / 矩阵乘加速器（当前只是 R×K 的小内核，且向量档在小尺度上不快）

**kpad**:
权重行之间实际的 32bit 字数步长，`kpad = (k + 3) & ~3`，即向上取整到 4 的倍数。后端按 4 lane 的 chunk 取数，行首必须落在 chunk 边界；C 的标量实现也按 `kpad` 走，两档对同一份权重内存的解释才一致。传 `k` 而不是 `kpad` 会让第二行起读错位（实测 dot 由 `-246` 变 `-241`）。
_Avoid_: 补齐（补齐只是手段，`kpad` 是行步长这个契约）

**指令白名单（instruction allow-list）**:
`tb/bare/elf2img.py` 的 `ALLOWED`：映像里允许出现的助记符集合。它的定义与 `rtl/core_m3.sv` 的译码同源——放行「RTL 真的译码」且「产物真的出现」的交集；未译码的指令在 RTL 里是 NOP，所以必须由审计在仿真之前拦下。新增一条指令 = 译码（`EXT_ISA` 门控）+ 白名单一行 + 直方图确认；语义与流水线依赖再由手写汇编夹具（`tb/bare/isa_probe.S`）跑边角值钉住，不能只靠 C 产物顺手覆盖。
_Avoid_: RV32I 全集放行、按 opcode 放水（审计会失去意义）

**互相关（cross-correlation）**:
模型库实现里被叫作 conv 的那个操作：权重保持原序、不翻转，`out[r][c] = Σ in[r+kr][c+kc] * k[kr][kc]`。它与数学定义的卷积差一次 180° 翻转；票 04 的用例用非对称核把两者区分开（翻转后 `out[0][0]` 由 `4` 变 `15`）。
_Avoid_: 卷积（不指明「互相关、权重不翻转」时）

**valid 窗口（valid window）**:
卷积输出位置对应的、完整落在输入内部的那个窗口；输出形状 = 输入 − 核 + 1。票 04 只支持 valid：没有边界补图、不换 stride、不处理「一个合法窗口都形不成」的形状。
_Avoid_: same padding / SAME（本项目不做补边）

**量化推理契约（quantized inference contract）**:
目标侧 MLP 推理的固定数值与顺序：第一层「原始和 → 加 bias → ReLU → 右移 `shift[i]` → 饱和到 127」，第二层「原始和 → 加 bias → argmax」。累加与 bias 用 int32，右移量 0…31 来自模型数据；bias 与累加都保证不溢出。06、07 复用同一条路径与同一份结果布局，不做 fixture 专用分支。
_Avoid_: 量化公式、Q格式（本项目只固定这几步，不引入 scale/zero-point 概念）

**隐藏激活（hidden activation）**:
目标侧写进 dmem、再作为第二层输入的中间向量。它必须由目标代码写出（不能拿导出/测试里的现成值代替），这样 dmem 里看到的就是第二层真正消费的值。
_Avoid_: 中间层输出、特征图（本文语境统一用隐藏激活）

**Logits / 并列取最小类别（argmax tie-break）**:
第二层加 bias 后的 10 个类别得分。类别取 `argmax`，并列时保留最小类别号；不做 softmax，不把得分当概率。票 05 用两个 logit 都是 132 的并列用例钉住这条，再用只改一个 bias 的变体证明判分不是写死下标。
_Avoid_: 概率、置信度（不是 softmax 输出）

**加速比（周期数比口径）**:
同一 kernel、同一数据、同一结果地址在两档下的实测周期数之比。本项目的 16 元素点积为 `N_scalar / N_vector = 182 / 92 ≈ 1.98×`；只表示 Verilator 仿真周期数，不表示频率、功耗或面积收益。
_Avoid_: 性能提升 X×、加速 X×（没有「周期数比」限定时）

**Lane（通道）**:
向量寄存器中并行处理的一个 32bit 元素。M2 的 VLEN=128，因此有 4 个 lane；lane i 位于 `vregs[v][32*i +: 32]`。
_Avoid_: 通道（术语统一用 lane）

**Instruction queue（指令队列）**:
解耦前端与后端的 FIFO。M2 深度 4；向量指令在 ID 发射入队后，标量前端继续取指，后端按序消费队头。
_Avoid_: 发射队列（本项目不做乱序发射）

**Scoreboard（记分板）**:
记录向量寄存器是否有未退休写的 8bit 表。M2 在发射时置位目的 vd、退休时清除；向量指令的源或目的命中就在 ID 停顿，防止 RAW/WAW。
_Avoid_: 依赖表（统一用 scoreboard）

**ROB（reorder buffer，重排序缓冲）**:
暂存已完成向量结果、按程序序退休的队列。M2 深度 4；单后端按序完成，所以 ROB 暂不真正重排，但「队头 done 才退休、退休才写 vregs」的结构与规则已实现。
_Avoid_:  retire queue（本项目用 ROB）

**Retire（退休）**:
指令的结果正式成为架构状态的一步。M2 中 ROB 队头 done 时退休：写 vregs、清 scoreboard；VSE 只完成 dmem 写入，不写 vregs。
_Avoid_: 完成（complete 是后端执行完，不等于退休）


**Descriptor（描述符）**:
内存中描述一层计算的数据结构，由运行时填写、命令流状态机消费。本项目采用 6 字 matvec 描述符：in_base / w_base / out_base / K / R / done，均为 32bit 字，地址按字节计；字段契约见 ADR-0002。
_Avoid_: command buffer、命令包（指代本结构时）

**Command stream execution（命令流执行）**:
NPU 式工作模式：硬件状态机按描述符自动遍历存储完成整层计算，复用向量 MAC 通路，CPU 提交 job；等待期间独立标量算术/分支可前进，访存与程序向量受 barrier 限制。M3 已实现；参考 ARM Ethos-U 命令流与 NVIDIA NVDLA job 提交模型，业界通用 NPU 形态，非 Coral NPU 特征。
_Avoid_: 指令驱动（指代本模式时）

**VSTART**:
启动命令流 job 的自定义指令，采用 custom-0 opcode、funct3=100、I-type 布局，rd 字段为 0；以 rs1 + imm 给出描述符字节地址。
_Avoid_: 启动向量指令（它不进入向量 instruction queue）

**VLDMAC**:
把「读一行权重」「读一个 x 块」和「这一行的 4 个 MAC」合成一条内部微操作：
一拍读两条地址 `dmem[w_addr+0..3]` 与 `dmem[x_addr+0..3]`，同拍做
`acc[l] += w[l] * x[l]`。没有 ISA 编码，只由 job 命令流生成。它替代了
「逐行 `VLE W` + `VMAC`」两条微操作，又吃掉了组内共享的 `VLE x`（ADR-0012）；
退休时不写 `v1`/`v2`。
P07（ADR-0011）后四个 lane 同拍执行；P06 时它是 4 拍、第 l 拍算 lane l。

**VRED**:
把向量寄存器的四个 lane 求和并写成一个输出字的内部微操作，没有 ISA 编码。它复用既有后端与 ROB，不构成独立计算数据通路。
_Avoid_: 归约指令（本项目没有对外暴露的 VRED 编码）

**Job**:
从一次描述符提交到 done 置位的硬件自主执行过程，包含描述符取数与按行生成的向量微操作；不等同于单条向量指令。
_Avoid_: 命令包、一次 VLE（指代完整 job 时）

**留出样本（held-out sample）**:
训练开始前从测试集里登记、带原始字节校验的样本，训练与量化全程不参与；部署回归与周期实测用它随机化不够、但要能复现的那一次推理。
_Avoid_: 测试集图片（指代单张时）、验证样本（本项目没有调参验证集）

**镜像边界（image extent）**:
一份 dmem 镜像覆盖到哪一字。定义成「最后一个已装载 section 的末尾」，而不是「最后一个非零字」——参数表末尾的 0 也是数据，落在镜像外就会读到 dmem 旧内容。
_Avoid_: 镜像长度（容易被理解成文件字节数）

**四 lane 并行（four-lane parallel execution）**:
向量后端一拍对 dmem 读 4 字、同拍算完四个 lane（`VLE`/`VMAC`/`VLDMAC`/`VXOR`/
`VRED`）；只有 `VSE` 仍逐 lane 4 拍，因为写口每拍写一个字。它把「一拍一个 MAC」
换成「一拍四个 MAC」，代价是利用率分母必须改成 `拍数 × 4`（ADR-0011）。
_Avoid_: SIMD 宽度（这个 backend 的 lane 数固定为 4，不是可配置 VLEN）

**模型级 MAC 利用率（model-level MAC utilization）**:
整段模型窗口内，逻辑有效 MAC 数除以「窗口拍数 × 每拍可执行的 lane 数」得到的百分比。P07（ADR-0011）后 s3 四 lane 同拍执行，分母为 `拍数 × 4`；早期「逐 lane 每拍一个 MAC」口径下的 71.92 % / 87.7 % 保留为历史，不与新数字直接比较。分子不计 bias、padding 与归约。
_Avoid_: 加速比、吞吐利用率（本项目刻意回避这两种说法描述硬件优劣）

**Done flag**:
描述符第 5 个字表示的完成标志，由软件写 0、硬件在 job 完成后写 1，供软件轮询。
_Avoid_: 中断状态（当前完成通知采用轮询，不用中断）

## Milestones

**M0**:
单周期 RV32I 子集核，手写指令 hex + cocotb 断言验证。目标是建立取指→译码→执行→写回的完整心智模型。

**M1**:
经典五级流水线里程碑，拆 M1a（全停顿冒险处理）与 M1b（加 forwarding）两步；同一程序与 M0 对比周期数。

**M2**:
解耦向量后端（指令队列 + 记分板 + 按序退休），即规划文档的档位一。VLEN=128、v0–v7、VLE32 / VSE32 / VMAC / VXOR 与 custom-0 编码已确认；队列 / ROB 深度均为 4，采用合并发射预算。四档回归与周期观测已闭环。M2 当时「不宣称加速比」的前提是标量 ISA 无 `MUL`、没有公平基线；档位二补上 `MUL` 后该前提消除，历史记录不改写。

**M3**:
NPU 命令流模式：描述符 + 硬件状态机自主执行整层计算，档位三的硬件前置。VSTART、6 字 matvec 描述符、VRED 与 done 轮询已实现，五档 clean 回归 15 / 22 / 26 / 46 / 56 全绿；实测数据见 `docs/m3-cycle-observation.md`。

**档位三**:
双档（`CORE=s3s` 标量 / `CORE=s3` 描述符）裸机 C 栈：真 ELF → imem/dmem 镜像，C 自己填描述符并轮询 done，跑真实 MNIST 量化模型的完整推理。八档回归 15 / 22 / 26 / 46 / 35 / 56 / 10 / 9 = 219 全绿，装载器 283 项检查。固定样本（t10k 第 0 张）的模型级周期：s3 **4 009** 拍、s3s **127 991** 拍，比值 **31.93×**，绝对吞吐 **3.17 MAC/拍**，四 lane 口径的模型级 MAC 利用率 **79.2 %**（ADR-0011 四 lane 同拍 + ADR-0012 把 x 装载折进 `VLDMAC`）；口径与产物 md5 见 `docs/s3-model-cycles.md`。

**档位二**:
在 M2 同一份 RTL 上用 `VECTOR_EN` 参数生成 m2s / m2 两档，并补共享标量 `MUL`。16 元素点积实测 m2s N=182、m2 N=92，周期数比约 1.98×；六档 clean 回归 15 / 22 / 26 / 46 / 35 / 56 = 200 全绿。数据与复现见 `docs/s2-cycle-comparison.md`，决策见 ADR-0003。
