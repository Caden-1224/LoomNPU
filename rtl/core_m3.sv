// ============================================================================
// core_top — M3 命令流核（标量前端 = M1b 规则，向量后端 = M2 解耦通路）
//
// 原理：M3 在 M2 核之上增加「提交后硬件自主执行」的控制形态。软件用
// VSTART 提交 dmem 中 6 字描述符，job FSM 自己取描述符、等向量侧排空，
// 最后把 done 标志写回 1。job FSM 在描述符取数后按行生成 matvec 微操作，
// 全部复用 M2 的队列 / 后端 / ROB / 记分板。R=0 保留空 job；R>=1 时按行
// 执行 matvec，每行再按 4 元素块迭代，acc 跨块保持、输入指针每行复位。
// 数据流如下：
//
//   imem → IF → ID ─┬─→ EX → MEM → WB → regs     标量五级（M1b 规则固化）
//                   │ 发射 vec_issue
//                   ▼
//              指令队列（深度 4，FIFO；条目传编号与地址，不传数据）
//                   ▼
//              向量后端（单执行单元，逐 lane 4 拍）↔ dmem
//                   ▼
//              ROB（深度 4，按序退休）→ vregs
//
//   VSTART → job FSM（J_FETCH → J_GEN[行/块循环] → J_FLAG）→ dmem[done]=1
//               │ 每行 VXOR，块间 VLE/VLE/VMAC，行尾 VRED；指针全用 +=
//               └─ 复用 M2 的队列、后端、ROB 与 dmem 写口，不另建数据通路
//
//   记分板（8bit，每 vreg 一位）：发射置位、退休清位；命中的向量指令在 ID 停。
//
// 解耦的关键在发射：向量指令进队列的那一拍，ID/EX 只注入一个 bubble，
// pc 与 IF/ID 照常前进，后面的标量指令继续在五级里走。向量结果先压 ROB，
// 排到队头才写 vregs；记分板让后续向量指令在 ID 等这个写回。03 票起支持
// VLE32（funct3=000）与 VSE32（funct3=001），04 票补齐 VMAC（010）与
// VXOR（011）——四条指令共用同一队列/ROB/记分板通路。VSE 的退休不写
// vregs、不碰记分板（is_store 条目只弹 ROB），并随双向 barrier 与标量
// 访存保持 dmem 程序序；VMAC/VXOR 是纯计算，不访存、与标量完全重叠，
// 但依赖链上的向量指令仍按记分板在 ID 串行（04 票 RAW/WAW 探针量化）。
//
// 标量前端仍是五级流水，相邻指令在不同级重叠执行，同一时刻最多五条在飞：
//
//   IF   →   ID   →   EX   →  MEM   →   WB
//   取指     译码     执行     访存     写回
//
// 级间用 pipeline register 把上一级的结果锁存给下一级；它们也是教学观测点，
// 波形里每一拍都能指出每条指令在哪一级。指令 i 在第 i 拍进入 IF，无停顿无
// 冲刷时第 i+4 拍在 WB 写回。
//
// 为什么 M2 不留 FORWARD 参数：M1 已用 m1a / m1b 两档完成「全停顿 vs
// forwarding」的对比，结论（forwarding 恒开、数据停顿只剩 load-use 一格）
// 由保留的 m1a / m1b 档承担基线。M2 的变量是向量后端；若把开关带进来，每个
// 回归都要先问「这是哪一档行为」，对照组反而模糊。所以 EX 入口的
// EX/MEM→EX 与 MEM/WB→EX 两条 forwarding 路径、ID 读的 MEM/WB→ID 旁路、
// load-use interlock 全部无条件生效——纯标量程序在 M2 与 M1b 上必须逐拍
// 一致（loop.hex 均为 28 拍），这是本核不改写标量时序的强断言。
//
// ponytail: 整文件复制 core_m2.sv 再叠加命令流控制，是 M3 的刻意近路：
// 天花板是 M2 后端或标量前端的后续修复要在三个 RTL 文件同步。升级路径：
// 需要改动时先把共用部分抽成 include 或独立模块，各档各自组合；本票前端
// 与 M2 向量后端冻结，所以先复制，不用「复用」口号掩盖结构成本。
//
// ponytail: 单个模块、按流水级分段组织，不预拆 hazard unit / ALU 子模块。
// 五级在一个文件里从上到下读完，正好对应波形里的五栏；拆模块属于为未来投机
// 抽象。升级路径：某一级膨胀到影响可读性（最可能是 EX 或 hazard 检测）时再拆。
//
// ponytail: 顶层数组名（regs/imem/dmem/vregs）直接暴露给 cocotb 层次化引用，
// 与 M0 相同的已知天花板。升级路径：需要稳定观测接口时加 observation wrapper，
// 而不是往核里加 debug 端口。
//
// ponytail: 分支与 JAL 在 EX 级决议，taken 时冲刷 IF/ID 与 ID/EX，固定 2 拍
// 惩罚（目标指令比理想顺序流晚 2 拍进 EX）。这是刻意简化：EX 决议组合路径
// 短、逻辑直白。升级路径是 ID 级提前决议或分支预测，M2 不做。
// ============================================================================
// 三档共用同一份 RTL，差异全部落在 elaboration 参数上（不在运行时开关）：
//   m3  ：默认值。256 字双存储、不含 AUIPC/JALR/MUL/无符号分支，与 M3 票的
//         历史 ISA 与周期数逐拍一致。
//   s3  ：IMEM_IDX_W=12、DMEM_IDX_W=14（16 KiB / 64 KiB 哈佛布局）、EXT_ISA=1。
//   s3s ：同 s3，但 VECTOR_EN=0 —— 向量后端与命令流在 elaboration 期被
//         generate 剥离，标量前端/存储布局/MUL 保持与 s3 完全相同。
// 指令存储索引宽度是「越过旧核 256 字边界」的关键：宽度决定截断是否存在，
// 不是靠软件小心不越界。
module core_top #(
    parameter int   IMEM_IDX_W = 8,       // 指令字数 2**8 = 256（m3 历史布局）
    parameter int   DMEM_IDX_W = 8,       // 数据字数 2**8 = 256（m3 历史布局）
    parameter int   VECTOR_EN  = 1,       // s3s 在 elaboration 期剥掉向量后端
    parameter int   EXT_ISA    = 0        // AUIPC / JALR / MUL / BLTU / BGEU
) (
    input  logic clk,
    input  logic rst
);

    // 向量 / job 的字地址、计数与指针全部用 AW 位：AW 就是 dmem 的字索引导
    // 宽度（m3 = 8，s3/s3s = 14）。票 01 时它们还是 8bit + 一层零扩展函数
    // （vec_word_addr）；票 02 把字段真正加宽后，那个函数退化成恒等映射，
    // 直接删掉——「加宽到与存储同宽」比「每处读都过一层转换」少一处撒谎点。
    // 计数类（块数 / 块指针 / 行计数）也取 AW：dmem 最多 2**AW 字，一行最多
    // 2**AW 个元素，K/4 的块数因此装得下；K 的 32bit 原值只留在 desc_k 里，
    // 使用时按 [AW-1:0] 切片——切片越界说明软件给的 K 超出该档存储，属非法 job。
    localparam int AW = DMEM_IDX_W;

    // ---- 架构状态（与 M0 同名同宽，测试缝不变）----------------------------
    // 32×32bit 寄存器堆。x0 不设特殊存储：复位清零后，所有写回都带
    // `rd != 0` 守卫，因此 regs[0] 永远是 0，读侧不需要额外 mux。
    logic [31:0] regs [0:31];

    // 向量寄存器堆：8 × 128bit（v0-v7）；v0 无特殊语义，不是恒零寄存器。
    // lane 打包约定（全 M2 通用）：lane i 占 vregs[v][32*i +: 32]，lane 0 是
    // 最低 32 位、对应 dmem 低地址字；128bit 期望值 =
    // d[3]<<96 | d[2]<<64 | d[1]<<32 | d[0]。
    // 写入口只有一条：ROB 队头退休（retire）时写回（02 票起）；复位清零。
    logic [127:0] vregs [0:7];

    // 指令 ROM：2**IMEM_IDX_W 字，字寻址。pc 是字节地址，所以用
    // pc[IMEM_IDX_W+1:2] 取字索引（低 2 位是字节内偏移，只支持字对齐）。
    // 索引宽度 = 存储容量：宽度不足时高位被丢掉、地址回绕到低处（旧核
    // 256 字的截断行为），本票就是要让这个回绕不可能发生。
    logic [31:0] imem [0:(1 << IMEM_IDX_W) - 1];

    // 数据 RAM：2**DMEM_IDX_W 字，字寻址；LW/SW 读写它，与 imem 完全独立。
    logic [31:0] dmem [0:(1 << DMEM_IDX_W) - 1];

    // 程序计数器：字节地址，含义与 M0 观测一致——它是 IF 级本拍取指的地址。
    logic [31:0] pc;

    // ---- 流水级间寄存器（pipeline register）-------------------------------
    // 每个寄存器都带 valid 位：valid=0 的「空泡」（bubble）随流水线前进，
    // 在各级不写寄存器堆、不写 dmem、不决议分支——相当于一个空操作占位。
    //
    // 为什么每级要锁存这些量：下一级只应该看到本拍采样到的值，不能再回头
    // 组合读取会变化的源（比如 pc 或寄存器堆）。把「本拍算完的结果」锁进
    // 寄存器，下一拍它才稳定，这就是流水的边界。

    // IF/ID：取到的指令与它自己的 pc。指令字保留原样，译码放到 ID 级做，
    // 这样「取指」与「译码」的职责边界和课本框图一致。
    typedef struct packed {
        logic        valid;
        logic [31:0] pc;
        logic [31:0] instr;
    } if_id_t;

    // ID/EX：译码后的控制信号 + 从寄存器堆读出的操作数 + 已扩展的立即数。
    // 操作数在 ID 级读一次就锁住；M2 固化的 forwarding 规则允许它锁到旧值，
    // 由 EX 入口的 forwarding 或 ID 的 MEM/WB 旁路纠正。EX 级不直接读寄存器堆，
    // 所有修正都走显式路径，波形里能一层层指出来。
    typedef struct packed {
        logic        valid;
        logic [31:0] pc;          // 分支目标与 JAL 链接值都以自身 pc 为基准
        logic [4:0]  rs1;         // 源寄存器号：EX 入口 forwarding 据此选路
        logic [4:0]  rs2;
        logic        uses_rs1;    // 该指令真的读 rs1（LUI/JAL 的字段不是源）
        logic        uses_rs2;
        logic [31:0] rs1_v;       // 操作数 A（ALU / 访存地址 / 分支比较）
        logic [31:0] rs2_v;       // 操作数 B（ALU / store data / 分支比较）
        logic [31:0] imm;         // 已按类型拼接并符号扩展的立即数
        logic [4:0]  rd;
        logic        wb_en;       // 会写寄存器堆（仍可能被 rd==0 守卫丢弃）
        logic        mem_read;    // LW
        logic        mem_write;   // SW
        logic        is_beq;
        logic        is_bne;
        logic        is_bltu;     // 无符号比较分支（EXT_ISA）
        logic        is_bgeu;
        logic        is_bge;      // 有符号比较分支（EXT_ISA）：C 的 int 循环
        logic        is_jal;
        logic        is_jalr;     // 链接 + 间接跳转：目标 = rs1+imm（EXT_ISA）
        logic        alu_use_imm; // ALU 的 B 口选 imm 而不是 rs2_v
        logic [3:0]  alu_op;      // 0–7 沿用 M0/M1 编码，MUL/AUIPC 追加为 8/9
    } id_ex_t;

    // EX/MEM：EX 算出的 ALU 结果（或访存地址）+ 待写入 dmem 的 store data。
    // store data 在 EX 级随寄存器带下来，MEM 级直接写 dmem，不再读寄存器堆。
    typedef struct packed {
        logic        valid;
        logic [31:0] alu_result;  // ALU 结果，或 LW/SW 的字节地址
        logic [31:0] store_data;  // SW 要写进 dmem 的值
        logic [4:0]  rd;
        logic        wb_en;
        logic        mem_read;    // MEM 级据此选择 dmem 读出数据进 WB
        logic        mem_write;
    } ex_mem_t;

    // MEM/WB：写回数据已经选好（LW 取 dmem 读出值，其余取 ALU 结果），
    // WB 级只做「写寄存器堆」这一件事。
    typedef struct packed {
        logic        valid;
        logic [31:0] wb_data;
        logic [4:0]  rd;
        logic        wb_en;
    } mem_wb_t;

    if_id_t  if_id;
    id_ex_t  id_ex;
    ex_mem_t ex_mem;
    mem_wb_t mem_wb;

    // ---- M3 向量后端与命令流状态：队列 / 记分板 / ROB / 后端 FSM ----------
    // 解耦结构对照：标量前端是「执行即前进」的流水线；向量后端是「前端只管
    // 生产、后端只管消费」的独立循环，中间用 FIFO 解耦。四个结构各司其职：
    //
    //   指令队列（instruction queue）：前端在 ID 发射时把「要做的事」压进来，
    //     后端按序取队头执行。条目只存指令编号（vd/vs1/vs2）与已算好的访存
    //     地址，不存 128bit 操作数——操作数由后端执行时读 vregs（spec 决策）。
    //   记分板（scoreboard）：8bit，每 vreg 一位，标记「该寄存器还有未退休的
    //     写」。发射前查它挡 RAW/WAW；退休时清位。它是前后端之间唯一的
    //     寄存器级同步点——标量指令不读 vregs，永远不查记分板。
    //   ROB（reorder buffer）：深度 4 的按序退休队列。后端完成的结果先进
    //     ROB，排到队头才写 vregs。单后端按序完成时 ROB 不会真正重排，
    //     它是教学件 + M3/多执行单元扩展的结构预留（见下方 ponytail）。
    //   后端 FSM（IDLE/RUN）：单执行单元，每条指令固定 4 个 lane 周期，
    //     一拍处理一个 lane；lane 3 完成的同一沿把结果压入 ROB、弹出队列。

    // 队列条目：op + 寄存器编号 + 字地址。000=VLE32、001=VSE32、
    // 010=VMAC、011=VXOR 是程序指令；100=VRED 仅由 job FSM 内部生成，
    // 没有 ISA 编码。VSTART 也占 funct3=100，但它不进队列，不会与 VRED 混淆。
    localparam logic [2:0] OP_VLE  = 3'd0;
    localparam logic [2:0] OP_VSE  = 3'd1;
    localparam logic [2:0] OP_VMAC = 3'd2;
    localparam logic [2:0] OP_VXOR = 3'd3;
    localparam logic [2:0] OP_VRED = 3'd4;

    typedef struct packed {
        logic [2:0] op;        // 向量队列操作码；指令来自 funct3，VRED 仅内部使用
        logic [2:0] vd;        // 目的向量寄存器号（低 3 位；VSE 无目的）
        logic [2:0] vs1;       // 第一源（VMAC/VXOR 使用）
        logic [2:0] vs2;       // 第二源；VSE 的存储数据源
        logic [AW-1:0] addr_word; // dmem 字索引，与存储同宽（票 02 加宽）
    } vec_q_t;

    // ROB 条目：valid/done 区分「已压入」与「可退休」；result 是 128bit
    // 向量结果；is_store 标记 VSE/VRED（存储退休不写 vregs、不清记分板）；
    // is_mem 标记访存类向量指令（VLE/VSE/VRED），退休沿用它递减 pending。
    typedef struct packed {
        logic         valid;
        logic         done;
        logic         is_store;
        logic         is_mem;
        logic [2:0]   vd;
        logic [127:0] result;
    } rob_t;

    // 队列：移位阵列（shift array），q[0] 恒为队头；弹出时整体前移，
    // 压入写 q_next[弹出后的计数]。用移位阵列而不是环形指针：队头永远是
    // q[0]，波形里读队列不需要先算头指针，代价只是每拍 4 条整宽搬移。
    vec_q_t q [0:3];
    vec_q_t q_next [0:3];
    logic [2:0] q_count, q_count_next;

    // 记分板：1 = 该 vreg 有未退休的写。发射置位、退休清位（见时序块）。
    logic [7:0] scoreboard, scoreboard_next;

    // ROB：与队列同款的移位阵列，rob[0] 恒为队头。
    rob_t rob [0:3];
    rob_t rob_next [0:3];
    logic [2:0] rob_count, rob_count_next;

    // ponytail: 单后端按序完成时 ROB 不会真正重排——完成顺序 = 程序序，
    // 队头必是最老的指令。M2 的 ROB 是教学件（让「按序退休」看得见）+
    // M3 / 多执行单元扩展的结构预留。升级路径：后端乱序完成时，「队头
    // done 才退休」的条件不变，ROB 才真正承担重排；M2 不需要也不实现。

    // 后端 FSM：IDLE 无工作、RUN 正在逐 lane 执行队头。lane_cnt 是「本拍
    // 处理第几个 lane」，work 是 128bit 累积寄存器（每拍填一个 32bit 槽）。
    localparam logic B_IDLE = 1'b0;
    localparam logic B_RUN  = 1'b1;
    logic bstate;
    logic [1:0] lane_cnt;
    logic [127:0] work, work_next;

    // ---- M3 命令流状态：job FSM / 描述符寄存器 --------------------------
    // descriptor 是软件与硬件的契约边界：6 个连续字依次放输入基址、权重
    // 基址、输出基址、K、R、done。硬件只用 6 拍把它们读进寄存器，之后按
    // job FSM 自主行动；done 是完成通知，软件用 LW 轮询。
    // 四个状态：IDLE 等提交，FETCH 逐字取描述符，GEN 流水生成微操作，
    // FLAG 等最后一条退休并写 done。R=0 在 FETCH 末直接进 FLAG，保持空 job
    // 的完成时序；R>=1 才进 GEN。
    localparam logic [1:0] J_IDLE  = 2'd0;
    localparam logic [1:0] J_FETCH = 2'd1;
    localparam logic [1:0] J_GEN   = 2'd2;
    localparam logic [1:0] J_FLAG  = 2'd3;

    logic [1:0]  jstate;
    logic        job_active;
    logic [AW-1:0] desc_word;
    // 描述符数据寄存器故意不复位：与队列 / ROB 数组同理，只有 jstate=
    // J_FETCH 时才读取；复位后的第一次 VSTART 会把 6 个字全部覆盖。
    // fcnt 仍显式复位，保证上电后的取数从字 0 开始。
    // ponytail: 省掉描述符数据寄存器的复位树。天花板是复位后不能靠观测
    // 描述符寄存器判断状态；升级路径：若需要确定性上电快照，再补显式复位。
    logic [2:0]  fcnt;
    logic [2:0]  gen_step;  // 生成阶段，见 PH_* 局部参数
    // 05 票：四行一组共享一次 x 装载。组内四行各自持有一个 acc（v3..v6），
    // 块循环在外、行循环在内，同一块的 x 只装一次。
    localparam logic [2:0] PH_ZERO    = 3'd0,  // 组首逐行 VXOR 清零 acc
                           PH_LOADX   = 3'd1,  // VLE v2, x 块（四行共用）
                           PH_ROWLOAD  = 3'd2,  // VLE v1, 当前行权重块
                           PH_MAC     = 3'd3,  // VMAC acc, v1, v2
                           PH_RED     = 3'd4;  // 组尾逐行 VRED 写 y
    logic [1:0]  g_row;      // 组内行号 0..3
    // 行主序下 W[r][0] 的地址可递推为 w_base + r*K；只做 +=K，不建乘法器。
    // row_cnt 是组首行号（0/4/8/…），同时是 y 的行偏移；w_grp_ptr 是组首行的
    // W 基址，w_row_ptr 是组内当前行的 W 基址。宽度是 AW：行号与字索引同宽，
    // y[r] 的加法不会在低位截断。
    logic [AW-1:0] row_cnt, w_grp_ptr, w_row_ptr;
    // K>4 时，每行拆成多个 4 元素块。acc 跨块保持；权重与输入块指针每块 +=4。
    logic [AW-1:0] chunk_cnt, w_chunk_ptr, x_chunk_ptr, chunks_minus1;
    // 组内实际行数：最后一组可能不足 4 行（R=10 → 4+4+2）。row_cnt 是 4 的
    // 倍数，所以差值的低 3 位就是剩余行数；差值 >4 时取 4。
    logic [2:0] rows_in_grp;
    always_comb begin
        if (desc_r - 32'(row_cnt) > 32'd4) begin
            rows_in_grp = 3'd4;
        end else begin
            rows_in_grp = desc_r[2:0] - row_cnt[2:0];
        end
    end
    logic [AW-1:0] desc_in_w, desc_w_w, desc_out_w;
    logic [31:0] desc_k, desc_r, desc_done;
    logic [AW-1:0] desc_fetch_word;
    logic [31:0] desc_fetch_data;

    // ---- IF 级：取指 + PC 更新 --------------------------------------------
    // 指令 ROM 组合读：本拍 pc 指向哪条，if_instr 就是哪条。pc 的更新
    // （+4 / 保持 / 跳转目标）统一放在时序块的末尾按优先级决定。
    logic [31:0] if_instr;
    assign if_instr = imem[pc[IMEM_IDX_W+1:2]];

    // ---- ID 级：译码 ------------------------------------------------------

    // 立即数拼接：位序严格照 RV32I 手册，与 M0 已验证的写法逐字相同，
    // 不重新推导。I/S/B/J 四种格式各自把分散的立即数位段拼回 32 位。
    logic [31:0] id_imm_i, id_imm_s, id_imm_b, id_imm_j;
    assign id_imm_i = {{20{if_id.instr[31]}}, if_id.instr[31:20]};
    assign id_imm_s = {{20{if_id.instr[31]}}, if_id.instr[31:25], if_id.instr[11:7]};
    assign id_imm_b = {{19{if_id.instr[31]}}, if_id.instr[31], if_id.instr[7],
                       if_id.instr[30:25], if_id.instr[11:8], 1'b0};
    assign id_imm_j = {{11{if_id.instr[31]}}, if_id.instr[31], if_id.instr[19:12],
                       if_id.instr[20], if_id.instr[30:21], 1'b0};

    // ALU 操作码：在 ID 级译出、随 ID/EX 带到 EX 级。把「做什么运算」与
    // 「操作数是谁」分开锁存，EX 级就只剩一个纯组合 ALU。
    // 0–7 沿用 M0/M1 编码，所以 m3 默认档的 EX 路径逐拍不变；8/9/10 是
    // EXT_ISA 档追加的三条，因此 opcode 字段加宽到 4bit。
    localparam logic [3:0] ALU_ADD   = 4'd0;
    localparam logic [3:0] ALU_SUB   = 4'd1;
    localparam logic [3:0] ALU_AND   = 4'd2;
    localparam logic [3:0] ALU_OR    = 4'd3;
    localparam logic [3:0] ALU_XOR   = 4'd4;
    localparam logic [3:0] ALU_SLT   = 4'd5;
    localparam logic [3:0] ALU_LUI   = 4'd6;  // 结果 = 立即数
    localparam logic [3:0] ALU_JAL   = 4'd7;  // 结果 = 自身 pc + 4（链接值）
    localparam logic [3:0] ALU_MUL   = 4'd8;  // 低 32 位乘积（回绕），RV32M 最小集
    localparam logic [3:0] ALU_AUIPC = 4'd9;  // 结果 = 自身 pc + U-type 立即数
    // 左移：C 的地址缩放（`w + r*kpad` 之于 32 位元素）与掩码运算都落成
    // slli/andi，编译器不会替你避开。移位器就是一根 32 位桶形移位器。
    localparam logic [3:0] ALU_SLL   = 4'd10; // 结果 = rs1 << shamt（EXT_ISA）
    localparam logic [3:0] ALU_SRA   = 4'd11; // 结果 = 有符号 rs1 >>> shamt（EXT_ISA）

    // 译码输出（全部在 ID 级组合产生，下一拍随 ID/EX 锁存）。
    logic [31:0] id_imm;
    logic [4:0]  id_rd;
    logic        id_wb_en;
    logic        id_mem_read;
    logic        id_mem_write;
    logic        id_is_beq;
    logic        id_is_bne;
    logic        id_is_bltu;
    logic        id_is_bgeu;
    // 有符号比较分支（EXT_ISA）：C 的 `for (i = 0; i < n; i++)` 在 n 为 int
    // 时把退出条件落成 bge（含 i>=0 的守卫）。EX 只看锁存的 id_ex，所以比较
    // 种类必须存成标志，不能到 EX 再重新译码指令字。只补编译器实际用到的
    // 这一个：同族的 blt 等真有产物再按同一模式（译码 4 行）加。
    logic        id_is_bge;
    logic        id_is_jal;
    logic        id_is_jalr;
    logic        id_alu_use_imm;
    logic [3:0]  id_alu_op;   // 0–7 沿用 M0/M1 编码，MUL=8 / AUIPC=9 / SLL=10
    // 本指令是否真的把 rs1/rs2 当源寄存器用。这组信号只给 hazard 检测用：
    // LUI/JAL 的 [19:15]/[24:20] 字段是 rd 不是 rs，若不加区分就会误停顿。
    logic        id_uses_rs1;
    logic        id_uses_rs2;

    // 向量译码（M2 02/03/04 票）：custom-0 + funct3 选指令：
    // 000=VLE32、001=VSE32、010=VMAC、011=VXOR。字段按各指令布局复用：
    //   VLE32 I-type：[19:15]=rs1 基址、[11:7]=vd；
    //   VSE32 S-type：[19:15]=rs1 基址、[24:20]=vs（存储数据源）；
    //   VMAC/VXOR R-type：[24:20]=vs2、[19:15]=vs1、[11:7]=vd。
    // M3 的 VSTART（funct3=100）也用 I-type 基址，但它只触发 job FSM，
    // 不是队列指令，所以 id_is_vec 与 id_is_vstart 必须严格分开。
    // 所以 id_vd 恒取 [9:7]、id_vs2 恒取 [22:20]、id_vs1 恒取 [17:15]
    // （各取低 3 位；寄存器号只用 0-7，高位截断不在测试范围——编码约定）。
    localparam logic [2:0] OP_VSTART = 3'd4;
    logic        id_is_vec;
    logic        id_is_vstart;
    logic [2:0]  id_vec_op;   // funct3，即队列里的 op 编码
    logic        id_is_vle, id_is_vse, id_is_vmac, id_is_vxor;
    logic [2:0]  id_vd;
    logic [2:0]  id_vs1, id_vs2;
    logic [31:0]    id_vec_addr;
    logic [AW-1:0]  id_vec_word;
    assign id_vd  = if_id.instr[9:7];
    assign id_vs1 = if_id.instr[17:15];
    assign id_vs2 = if_id.instr[22:20];
    assign id_vec_op = if_id.instr[14:12];
    assign id_is_vle  = id_is_vec && (id_vec_op == OP_VLE);
    assign id_is_vse  = id_is_vec && (id_vec_op == OP_VSE);
    assign id_is_vmac = id_is_vec && (id_vec_op == OP_VMAC);
    assign id_is_vxor = id_is_vec && (id_vec_op == OP_VXOR);

    always_comb begin
        id_rd         = if_id.instr[11:7];
        id_imm        = 32'd0;
        id_wb_en      = 1'b0;
        id_mem_read   = 1'b0;
        id_mem_write  = 1'b0;
        id_is_beq     = 1'b0;
        id_is_bne     = 1'b0;
        id_is_bltu    = 1'b0;
        id_is_bgeu    = 1'b0;
        id_is_bge     = 1'b0;
        id_is_jal     = 1'b0;
        id_is_jalr    = 1'b0;
        id_alu_use_imm = 1'b0;
        id_alu_op     = ALU_ADD;
        id_uses_rs1   = 1'b0;
        id_uses_rs2   = 1'b0;
        id_is_vec     = 1'b0;
        id_is_vstart  = 1'b0;

        case (if_id.instr[6:0])
            // ADDI / ANDI / SLLI（I-type）：rd = rs1 op imm。
            // ADDI 是 m3 默认档的唯一一条；ANDI/SLLI 由 EXT_ISA 档补上，
            // 因为 C 编译出的掩码（kpad 取整）与地址缩放必然用到它们。
            // SLLI 的立即数是 shamt[4:0]，不是符号扩展的 12 位立即数。
            7'b0010011: begin
                case (if_id.instr[14:12])
                    3'b000: begin
                        id_wb_en       = 1'b1;
                        id_uses_rs1    = 1'b1;
                        id_alu_use_imm = 1'b1;
                        id_imm         = id_imm_i;
                        id_alu_op      = ALU_ADD;
                    end
                    3'b111: if (EXT_ISA != 0) begin
                        id_wb_en       = 1'b1;
                        id_uses_rs1    = 1'b1;
                        id_alu_use_imm = 1'b1;
                        id_imm         = id_imm_i;
                        id_alu_op      = ALU_AND;
                    end
                    3'b001: if (EXT_ISA != 0) begin
                        id_wb_en       = 1'b1;
                        id_uses_rs1    = 1'b1;
                        id_alu_use_imm = 1'b1;
                        id_imm         = {27'd0, if_id.instr[24:20]};
                        id_alu_op      = ALU_SLL;
                    end
                    // XORI / SRAI：票 05 的 C 生成 `not`（xori -1）与「非负值右移」
                    // 的算术右移。SRAI 的移位量同样是 shamt[4:0]。
                    3'b100: if (EXT_ISA != 0) begin
                        id_wb_en       = 1'b1;
                        id_uses_rs1    = 1'b1;
                        id_alu_use_imm = 1'b1;
                        id_imm         = id_imm_i;
                        id_alu_op      = ALU_XOR;
                    end
                    // ponytail: funct3=101 一律译成算术右移。SRLI（imm[30]=0）不在
                    // 允许清单里，产物也不会出现；真要支持 SRLI 得先看 instr[30]。
                    3'b101: if (EXT_ISA != 0) begin
                        id_wb_en       = 1'b1;
                        id_uses_rs1    = 1'b1;
                        id_alu_use_imm = 1'b1;
                        id_imm         = {27'd0, if_id.instr[24:20]};
                        id_alu_op      = ALU_SRA;
                    end
                    default: ;  // 其他 I-type 不在清单：不写回
                endcase
            end

            // R-type：funct7+funct3 共同决定运算。ADD/SUB 的 funct3 相同，
            // 靠 funct7 的 bit30 区分——位序与 M0 相同。
            7'b0110011: begin
                id_uses_rs1 = 1'b1;
                id_uses_rs2 = 1'b1;
                id_wb_en    = 1'b1;
                case ({if_id.instr[31:25], if_id.instr[14:12]})
                    {7'b0000000, 3'b000}: id_alu_op = ALU_ADD;
                    {7'b0100000, 3'b000}: id_alu_op = ALU_SUB;
                    {7'b0000000, 3'b111}: id_alu_op = ALU_AND;
                    {7'b0000000, 3'b110}: id_alu_op = ALU_OR;
                    {7'b0000000, 3'b100}: id_alu_op = ALU_XOR;
                    {7'b0000000, 3'b010}: id_alu_op = ALU_SLT;
                    // SRA：变量移位量（来自寄存器），mlp 的每神经元右移用它。
                    {7'b0100000, 3'b101}: if (EXT_ISA != 0) id_alu_op = ALU_SRA;
                    // RV32M 只取 MUL（int8 dot/matvec 的最小充分集）：乘积
                    // 低 32 位与有无符号解释无关，所以不需要 $signed，也
                    // 不需要 MULH/DIV/REM。m3 默认档不认这条编码，退回不写回。
                    {7'b0000001, 3'b000}: begin
                        if (EXT_ISA != 0) id_alu_op = ALU_MUL;
                        else         id_wb_en  = 1'b0;
                    end
                    // 未支持的 funct 组合：不写回（与 M0 一致）。
                    default: id_wb_en = 1'b0;
                endcase
            end

            // LUI：高 20 位立即数搬到 rd[31:12]，低 12 位补零。
            7'b0110111: begin
                id_wb_en  = 1'b1;
                id_alu_op = ALU_LUI;
                id_imm    = {if_id.instr[31:12], 12'b0};
            end

            // AUIPC：rd = pc + (imm[31:12] << 12)。与 LUI 共用 U-type 立即数
            // 拼接，只是基准换成自身 pc。C 的「取符号地址」和 call 序列的
            // 前半段（auipc ra, 0）都靠它。
            7'b0010111: begin
                if (EXT_ISA != 0) begin
                    id_wb_en  = 1'b1;
                    id_alu_op = ALU_AUIPC;
                    id_imm    = {if_id.instr[31:12], 12'b0};
                end
            end

            // LW：地址 = rs1 + imm，数据在 MEM 级从 dmem 读出。
            7'b0000011: begin
                if (if_id.instr[14:12] == 3'b010) begin
                    id_wb_en       = 1'b1;
                    id_mem_read    = 1'b1;
                    id_uses_rs1    = 1'b1;
                    id_alu_use_imm = 1'b1;
                    id_imm         = id_imm_i;
                    id_alu_op      = ALU_ADD;
                end
            end

            // SW：地址 = rs1 + imm，数据 = rs2（EX 级随流水带到 MEM）。
            7'b0100011: begin
                if (if_id.instr[14:12] == 3'b010) begin
                    id_mem_write   = 1'b1;
                    id_uses_rs1    = 1'b1;
                    id_uses_rs2    = 1'b1;
                    id_alu_use_imm = 1'b1;
                    id_imm         = id_imm_s;
                    id_alu_op      = ALU_ADD;
                end
            end

            // BEQ / BNE：比较结果留到 EX 级决议（见 EX 段注释）。
            7'b1100011: begin
                id_uses_rs1 = 1'b1;
                id_uses_rs2 = 1'b1;
                id_imm      = id_imm_b;
                case (if_id.instr[14:12])
                    3'b000: id_is_beq = 1'b1;
                    3'b001: id_is_bne = 1'b1;
                    // 无符号比较：C 的 `for (i = a; i < b; i += 4)` 在地址
                    // 比较上就落成 bltu/bgeu（地址是「无符号小整数」，用有
                    // 符号分支会在高半区翻符号）。m3 默认档不认，按顺序流。
                    3'b110: if (EXT_ISA != 0) id_is_bltu = 1'b1;
                    3'b111: if (EXT_ISA != 0) id_is_bgeu = 1'b1;
                    // 有符号比较：C 的 int 循环落成 blt/bge。与无符号那两条
                    // 共用同一条比较器，只差解释方式。
                    3'b101: if (EXT_ISA != 0) id_is_bge = 1'b1;
                    default: ;  // 其他分支不在清单：按顺序执行
                endcase
            end

            // JAL：链接值（pc+4）走正常写回路径，目标地址在 EX 算出。
            7'b1101111: begin
                id_wb_en  = 1'b1;
                id_is_jal = 1'b1;
                id_imm    = id_imm_j;
                id_alu_op = ALU_JAL;
            end

            // JALR：链接值同样是 pc+4（走 ALU_JAL 的写回路径），但目标不是
            // pc 相对——是 rs1 + imm 再清最低位。C 的返回（ret → jalr x0,0(ra)）
            // 与间接调用都只用这一条，所以它是 EXT_ISA 档的必要缺口，不是补充。
            7'b1100111: begin
                if ((EXT_ISA != 0) && (if_id.instr[14:12] == 3'b000)) begin
                    id_wb_en       = 1'b1;
                    id_is_jalr     = 1'b1;
                    id_uses_rs1    = 1'b1;
                    id_alu_use_imm = 1'b1;
                    id_imm         = id_imm_i;
                    id_alu_op      = ALU_JAL;
                end
            end

            // custom-0（7'b0001011）：M2 自定义向量扩展 + M3 命令流启动。
            // 000=VLE32、001=VSE32、010=VMAC、011=VXOR；100=VSTART。
            // 其余 funct3 按未知处理——不发射、不写回，当空操作流过。
            // 向量指令的标量控制位全部保持默认 0：它在标量流水线里
            // 不写 regs、不访存、不决议分支；id_is_vec 只用来触发队列发射。
            // id_uses_rs1 只有访存形态置 1（rs1 是基址，要 ID 旁路与基址
            // 冒险检测）；VMAC/VXOR 的 [19:15]/[24:20] 是向量号不是标量源，
            // 参与标量 hazard/forwarding 会把向量号当寄存器号误停顿
            // （LUI/JAL 伪字段同款坑）——uses 全保持 0。
            // VSTART 是 I-type：uses_rs1=1，但其余控制位保持默认；它不
            // 进队列、不写 regs，不能混进 id_is_vec。
            // valid 门是必须的：复位释放前 IF/ID 里可能残留指令字。
            7'b0001011: begin
                if ((VECTOR_EN != 0) && if_id.valid &&
                    (id_vec_op == OP_VLE ||
                                    id_vec_op == OP_VSE ||
                                    id_vec_op == OP_VMAC ||
                                    id_vec_op == OP_VXOR)) begin
                    id_is_vec   = 1'b1;
                    id_uses_rs1 = (id_vec_op == OP_VLE) ||
                                  (id_vec_op == OP_VSE);
                end else if ((VECTOR_EN != 0) && if_id.valid &&
                             (id_vec_op == OP_VSTART)) begin
                    id_is_vstart = 1'b1;
                    id_uses_rs1  = 1'b1;
                end
            end

            // 未定义的 opcode：当作不写回的空操作顺序流过。M0 的单周期版
            // 用「pc 原地不动」表示非法指令；流水线里要复刻这一点会引入
            // 额外的取指冻结逻辑，而 13 条指令子集之外本来就不在测试范围。
            default: ;
        endcase
    end

    // ---- ID 级读寄存器堆 + MEM/WB→ID 旁路 --------------------------------
    // 寄存器堆组合读：用 IF/ID 里指令的 rs1/rs2 字段直接索引。写回发生在
    // WB 级的时钟沿（非阻塞），所以本拍读到的仍是「写回前」的旧值。
    //
    // MEM/WB→ID 旁路（M1b 引入、M2 固化）：为什么两条 EX forwarding 路径还不够？
    // 生产者比消费者早 3 个取指槽时，消费者在 ID 那一拍生产者在 MEM/WB；
    // 下一拍消费者进 EX，生产者已经写回并离开流水线，EX 入口两条路径都
    // 接不到它。一个容易忽略的细节：常说「WB 生效沿之后寄存器堆已是新值，
    // ID 组合读天然最新」，但那只对距离 ≥4 成立——距离 3 的 ID 读发生在
    // 写回沿之前。教科书用「寄存器堆写前半拍、读后半拍」补这一拍，本设计
    // 刻意不做半拍 tricks（M1 02 票契约），所以在 ID 读这一处显式旁路：命中
    // MEM/WB 的 wb_data 就直接送进 ID/EX 锁存器。它补的是 ID 读的同沿
    // 可见性，不是第三条 EX forwarding 路径；若命中更年轻的 EX/MEM 生产者，
    // 下一拍 EX 入口的 mux 会覆盖这里的值。
    //
    // ponytail: 用显式 MEM/WB→ID 旁路换掉寄存器堆「写前半拍/读后半拍」
    // tricks。天花板是 ID 读多一级组合 mux；升级路径：若将来允许寄存器堆
    // 写穿透，或把操作数读挪到 EX，这条旁路可以删掉。
    //
    // wb_hit 是 ID 旁路、EX 两条 forwarding 路径与 load-use 检测共用的谓词：
    // valid && wb_en && rd!=0 && rd==src。写一次，多处比较只换输入。
    function automatic logic wb_hit(input logic valid, input logic wb_en,
                                    input logic [4:0] rd, input logic [4:0] src);
        wb_hit = valid && wb_en && (rd != 5'd0) && (rd == src);
    endfunction

    logic [31:0] id_rs1_v, id_rs2_v;
    logic        id_wb_bypass_rs1, id_wb_bypass_rs2;

    // 旁路只对「本指令真的读这个源」生效：LUI/JAL 的 [19:15]/[24:20]
    // 字段不是源，不参与，和 hazard 检测的口径一致。
    assign id_wb_bypass_rs1 = id_uses_rs1 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd,
                                     if_id.instr[19:15]);
    assign id_wb_bypass_rs2 = id_uses_rs2 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd,
                                     if_id.instr[24:20]);

    always_comb begin
        id_rs1_v = id_wb_bypass_rs1 ? mem_wb.wb_data : regs[if_id.instr[19:15]];
        id_rs2_v = id_wb_bypass_rs2 ? mem_wb.wb_data : regs[if_id.instr[24:20]];
    end

    // 向量访存地址在 ID 级算：基址用已经过 MEM/WB→ID 旁路的 id_rs1_v，
    // 偏移按指令布局选立即数——VLE32 是 I-type（imm[11:0] 在 [31:20]），
    // VSE32 是 S-type（imm[11:5] 在 [31:25]、imm[4:0] 在 [11:7]）。
    // 这里不能图省事共用 id_imm_i：S-type 的 [24:20] 是 rs2（向量源号），
    // 会混进 I-type 立即数的低位——字节地址低 2 位虽被忽略，vs≥4 时 rs2
    // 的高位会把字索引整个抬错。vse_basic 用 v4 就是为了卡死这条通路。
    // 字索引 = 字节地址忽略低 2 位，取 AW 位（与 dmem 索引同宽；自然回绕，
    // 越过存储末端的地址仍会回绕，那是软件越界，不是宽度问题）。
    // 为什么不在 EX 算：向量指令根本不进 EX（发射即 bubble），地址必须在
    // 发射沿之前算好、随条目压进队列。这也是下面 vec_addr_hazard 要对 rs1
    // 做全停顿的原因——EX 入口的 forwarding mux 接不到这个地址。
    // 直接取和地址的 [AW+1:2] 位：字索引 = 字节地址 >> 2，正好取到 dmem 索引
    // 的全部有效位，不产生 32→AW 的隐式截断（Verilator WIDTHTRUNC 会直接报错）。
    // 和地址先落一条 wire：Verilator 不支持对括号表达式做位选。
    // VSTART 复用 I-type 地址公式；id_rs1_v 已含 MEM/WB→ID 旁路。
    assign id_vec_addr = id_rs1_v + (id_is_vse ? id_imm_s : id_imm_i);
    assign id_vec_word = id_vec_addr[AW+1:2];

    // ---- hazard 检测：只剩 load-use ---------------------------------------
    // 检测原则：只比较「本条指令实际用到的源」（id_uses_rs1/rs2），rd==0
    // 的写不参与（x0 恒零，避免无谓气泡）。
    //
    // M2 固化 M1b 的结论：EX/MEM 与 MEM/WB 的生产者由 EX 入口的 forwarding
    // 接住，距离 3 的生产者由上面的 MEM/WB→ID 旁路接住；唯一接不住的是
    // load-use——LW 的数据在 EX 级还没出（EX/MEM 里只有地址），消费者必须
    // 停一拍，等 LW 进 MEM/WB 后由 MEM/WB→EX 路径接住（数据在 wb_data）。
    // M1a 的全停顿检测只属于 m1a 档（core_m1.sv），M2 不保留这条死路径。
    //
    // ponytail: 停顿压到 load-use 一格。再往前是寄存器堆半拍 tricks、load
    // 提前一拍（MEM 组合旁路）或分支预测，M2 不做。
    logic id_load_use;

    // load-use：EX 段是本条指令唯一接不住的生产者。mem_read 说明它是 LW；
    // wb_hit 一次判完 valid/wb_en/rd≠0/命中，外面的 uses 门把 x0 与
    // LUI/JAL 的伪字段排除在外。
    assign id_load_use = if_id.valid && id_ex.mem_read &&
                         ((id_uses_rs1 &&
                           wb_hit(id_ex.valid, id_ex.wb_en, id_ex.rd,
                                  if_id.instr[19:15])) ||
                          (id_uses_rs2 &&
                           wb_hit(id_ex.valid, id_ex.wb_en, id_ex.rd,
                                  if_id.instr[24:20])));

    // ---- M2 向量发射与 ID 停顿 --------------------------------------------
    // 发射口在 ID：译码出向量指令后，满足三个条件才允许压队列：
    //   1. 目的 vreg 没有未退休的写（记分板命中，RAW/WAW 统一挡）；
    //   2. 发射预算未满（队列 + ROB 总在飞 ≤ 4）；
    //   3. 标量基址没有还在流水线里的生产者（基址在 ID 算，见上）。
    // 任何一条不满足就停 ID——与 load-use 同一套停顿机制：冻结 pc 与 IF/ID、
    // ID/EX 注 bubble。教学要点：ID 停顿冻结整个前端，排在后面的标量指令
    // 也过不去；解耦重叠只发生在向量成功发射之后（队列替它占住位置）。
    // 耦合线：标量侧读、向量侧写。VECTOR_EN=0 时 g_novec 把它们常量拉平，
    // 标量前端就完全看不见向量后端（与 m2s 同一套做法）。
    logic vec_sb_hit, vec_budget_full, vec_addr_hazard;
    logic id_vec_stall, id_vstart_stall, id_stall, vec_issue, vstart_issue;
    logic [3:0] vec_inflight;
    logic id_vec_is_mem;
    logic id_mem_barrier;
    logic [2:0] pending_vec_mem, pending_vec_mem_next;
    // 这三条组合结果同时被 g_vec（组合）与 g_vec_seq（时序）读，声明必须留在
    // 模块级：generate 块内声明的信号对兄弟块不可见。
    logic        rob_retire;   // ROB 队头 done：退休沿
    logic        be_start;     // IDLE 且队头可启动：本拍组合执行 lane 0
    logic        be_wide_load; // VLE：启动拍一次搬 4 字（05 票），完成沿同拍
    logic        fsm_push;     // 命令流本拍想压一条指令进队列

    // 向量→dmem 的耦合写口。原先 VSE 逐 lane 写 / VRED 完成沿写 / job done
    // 写是同一个 always_ff 里三段顺序 if，靠「后写覆盖先写」定语义；合成
    // 成一个写口时必须把这层顺序显式编码成优先级，否则 done 写会被丢。
    logic        vec_dmem_we;
    logic [AW-1:0] vec_dmem_waddr;  // 与队列 addr_word 同宽（票 02 加宽）
    logic [31:0] vec_dmem_wdata;
    logic        vec_done_we, vec_vred_we, vec_vse_we;

    // ID 停顿总门：load-use 与三条向量耦合线合流。这条 assign 必须在
    // generate 之外——它把标量 hazard 与（可能被剥掉的）向量停顿拼在一起，
    // 是标量前端唯一需要知道向量后端存在的地方。
    assign id_stall = id_load_use || id_vec_stall || id_vstart_stall ||
                      id_mem_barrier;

    // ---- EX 级：forwarding 选路 + ALU + 分支 / JAL 决议 + 访存地址计算 ----
    // M2（继承 M1b）的两条 forwarding 路径都在 EX 入口：ALU、分支比较、访存地址与 store data
    // 统一用选路后的 ex_rs1_v / ex_rs2_v，一条路径覆盖所有消费者。
    //   EX/MEM → EX：生产者刚在 EX 算完，结果在 ex_mem.alu_result；
    //   MEM/WB → EX：生产者在 WB，LW 的数据已在 mem_wb.wb_data（MEM 级选好的）。
    // newest-first：EX/MEM 比 MEM/WB 年轻。同一条 rd 两段都命中时（连续两条
    // 指令写同一寄存器）必须取 EX/MEM，否则拿到的是上一版旧值。
    //
    // 为什么没有第三条 WB→EX：WB 的写回沿就是本拍的时钟沿，写回后寄存器堆
    // 已是新值；比 WB 更年轻的消费者在 ID 组合读就能拿到，距离 3 的情形由
    // MEM/WB→ID 旁路处理。EX/MEM 里的 LW 只有地址、没有数据，但 load-use
    // 检测保证消费者不会在 LW 位于 EX/MEM 时进 EX，所以这里不必排除 LW。
    //
    // ponytail: 不设 WB→EX 第三种 forwarding。WB 写回沿与 EX 同拍，值已进
    // 寄存器堆；距离 3 的可见性由 ID 旁路显式补上。天花板是依赖 ID 读的
    // 同沿语义；升级路径：若允许寄存器堆写穿透或把操作数读挪到 EX，可删
    // ID 旁路，届时也不需要 WB→EX。
    //
    // 分支仍在 EX 决议（见文件头的 ponytail）：forwarding 只保证参与比较的
    // 操作数已是最新值，决议时机与 2 拍冲刷惩罚都不变。
    logic [31:0] ex_rs1_v, ex_rs2_v;
    logic [31:0] ex_op_b, ex_result, ex_target;
    // 乘法不额外起线：直接乘给 ex_result，32 位截断就是 RISC-V 要求的低 32 位，
    // 位模式与有无符号解释无关，所以不需要 $signed。单独起一根 ex_mul_prod
    // 让 Verilator 报 UNOPTFLAT——ex_op_b 在同一组 always_comb 里被算出来，
    // 乘法结果再回喂就是组合环。
    logic        ex_taken;
    logic        ex_fwd_rs1_exmem, ex_fwd_rs1_memwb;
    logic        ex_fwd_rs2_exmem, ex_fwd_rs2_memwb;

    // uses 门和 hazard 检测同口径：LUI/JAL 的伪源字段不参与选路。
    assign ex_fwd_rs1_exmem = id_ex.uses_rs1 &&
                              wb_hit(ex_mem.valid, ex_mem.wb_en, ex_mem.rd, id_ex.rs1);
    assign ex_fwd_rs1_memwb = id_ex.uses_rs1 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd, id_ex.rs1);
    assign ex_fwd_rs2_exmem = id_ex.uses_rs2 &&
                              wb_hit(ex_mem.valid, ex_mem.wb_en, ex_mem.rd, id_ex.rs2);
    assign ex_fwd_rs2_memwb = id_ex.uses_rs2 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd, id_ex.rs2);

    always_comb begin
        // 每口独立的 newest-first 三选一 mux；两条路径都未命中时直通 ID
        // 锁存值。
        if (ex_fwd_rs1_exmem)
            ex_rs1_v = ex_mem.alu_result;
        else if (ex_fwd_rs1_memwb)
            ex_rs1_v = mem_wb.wb_data;
        else
            ex_rs1_v = id_ex.rs1_v;

        if (ex_fwd_rs2_exmem)
            ex_rs2_v = ex_mem.alu_result;
        else if (ex_fwd_rs2_memwb)
            ex_rs2_v = mem_wb.wb_data;
        else
            ex_rs2_v = id_ex.rs2_v;
    end

    always_comb begin
        ex_op_b = id_ex.alu_use_imm ? id_ex.imm : ex_rs2_v;
        case (id_ex.alu_op)
            ALU_ADD: ex_result = ex_rs1_v + ex_op_b;
            ALU_SUB: ex_result = ex_rs1_v - ex_op_b;
            ALU_AND: ex_result = ex_rs1_v & ex_op_b;
            ALU_OR:  ex_result = ex_rs1_v | ex_op_b;
            ALU_XOR: ex_result = ex_rs1_v ^ ex_op_b;
            // SLT 必须按有符号比较（与 M0 相同）：-1 < 1 为真。
            ALU_SLT: ex_result = ($signed(ex_rs1_v) < $signed(ex_op_b)) ? 32'd1 : 32'd0;
            ALU_LUI: ex_result = id_ex.imm;
            ALU_JAL: ex_result = id_ex.pc + 32'd4;
            // MUL 的组合路径就是这一个乘法器，单周期出结果，不插拍：
            // int8 dot/matvec 的每 lane 一次乘累加都靠它。
            ALU_MUL:   ex_result = ex_rs1_v * ex_op_b;
            ALU_AUIPC: ex_result = id_ex.pc + id_ex.imm;
            // 只有低 5 位参与移位（RISC-V 规定），高位来自 shamt 之外的编码位。
            ALU_SLL:   ex_result = ex_rs1_v << ex_op_b[4:0];
            // 算术右移：高位补符号位（-8 >>> 2 = -2）。票 05 的 C 在 ReLU 之后
            // 才移位，值非负，所以这里与逻辑右移结果相同——但语义按 sra 写。
            ALU_SRA:   ex_result = $signed(ex_rs1_v) >>> ex_op_b[4:0];
            default: ex_result = 32'd0;
        endcase
    end

    // 分支目标 = 分支指令自身 pc + imm_b（不是 pc+4+imm），与 M0 语义一致。
    // JALR 是唯一的例外：目标是寄存器相对（rs1+imm），且 RISC-V 规定结果
    // 最低位清 0（指令必须半字对齐）。清位是 ISA 语义，不是简化。
    assign ex_target = id_ex.is_jalr
                     ? ((ex_rs1_v + id_ex.imm) & 32'hffff_fffe)
                     : (id_ex.pc + id_ex.imm);

    // taken = JAL/JALR 无条件，或四个条件分支比较成立。比较用的是 forwarding
    // 后的操作数：「先 forwarding、再比较」，分支操作数依赖前一条指令时 taken
    // 判定不会用旧值。BLTU/BGEU 必须按无符号比较——地址是高半区的无符号数，
    // 按有符号比会在 0x8000_0000 处翻符号。
    assign ex_taken = id_ex.valid &&
                      (id_ex.is_jal || id_ex.is_jalr ||
                       (id_ex.is_beq  && (ex_rs1_v == ex_rs2_v)) ||
                       (id_ex.is_bne  && (ex_rs1_v != ex_rs2_v)) ||
                       (id_ex.is_bltu && ($unsigned(ex_rs1_v) <  $unsigned(ex_rs2_v))) ||
                       (id_ex.is_bgeu && ($unsigned(ex_rs1_v) >= $unsigned(ex_rs2_v))) ||
                       (id_ex.is_bge  && ($signed(ex_rs1_v)   >= $signed(ex_rs2_v))));

    // ---- MEM 级：dmem 读写 ------------------------------------------------
    // 读是组合的：地址来自 EX/MEM 的 alu_result，字对齐直接取
    // [DMEM_IDX_W+1:2]（低 2 位是字节内偏移，只支持字对齐）。
    // 写是时序的：SW 在 MEM 级的时钟沿写 dmem。
    logic [31:0] mem_rdata, mem_wb_data;
    assign mem_rdata   = dmem[ex_mem.alu_result[DMEM_IDX_W+1:2]];
    // WB 数据选择：LW 取 dmem 读出值，其余（ALU/JAL/LUI）取 ALU 结果。
    assign mem_wb_data = ex_mem.mem_read ? mem_rdata : ex_mem.alu_result;

    // 向量后端与命令流的驱动逻辑：VECTOR_EN=0 时整块不 elaborate，标量前端
    // 只会看到 g_novec 里常量拉平的耦合线。信号声明留在模块级、只把驱动
    // 逻辑搬进 generate——与 m2s 同一套组织方式，驱动点只有这一份。
    generate
        if (VECTOR_EN != 0) begin : g_vec

    // 描述符取数的两级组合路径：先算字地址，再从 dmem 读。放在块内而不是
    // 模块级，s3s 剥掉后端时这两条线才不会留下「读未驱动信号」的口子。
    assign desc_fetch_word = desc_word + {{(AW-3){1'b0}}, fcnt};
    assign desc_fetch_data = dmem[desc_fetch_word];

    // 记分板命中：要用的 vreg 还有未退休写。按 op 查不同的位——
    //   VLE：查目的 vd（RAW 读旧值与 WAW 都由这一位挡住——单后端按序完成
    //        时 WAW 本来不会错序，但让第二条在发射口等，记分板语义最直白）；
    //   VSE：无目的寄存器，查存储数据源 vs2（源仍有未退休写则执行时读到旧值）；
    //   VMAC/VXOR：查两源 + 目的。vs1/vs2 是 RAW（后端执行时读 vregs 要读
    //        架构值），vd 是 WAW（vd 同时是累加器输入，所以这里也是 RAW 的
    //        一部分：VMAC 的 vd += ... 读旧 vd 也必须等旧写退休）。
    assign vec_sb_hit = id_is_vle ? scoreboard[id_vd] :
                        id_is_vse ? scoreboard[id_vs2] :
                        (id_is_vmac || id_is_vxor) ?
                            (scoreboard[id_vs1] || scoreboard[id_vs2] ||
                             scoreboard[id_vd]) : 1'b0;

    // 发射预算 = 队列 + ROB 的总在飞条数 ≤ 4。为什么不只看队列满：一条
    // 指令从队列弹出时结果正压进 ROB，若只看 q_count，会在「4 条在飞、
    // 3 条已完成未退休」时再放行第 5 条，ROB 溢出。合并预算让 ROB 永不
    // 溢出（q+rob ≤ 4 是不变式），后端因此不需要 ROB-full 等待态。
    // ponytail: 合并预算使有效窗口是 4 而不是队列 4 + ROB 4；升级路径是
    // 两个结构各自查满（队列满停前端、ROB 满停后端），需要给后端加
    // ROB-full 等待态，M2 不做。
    assign vec_inflight = {1'b0, q_count} + {1'b0, rob_count};
    assign vec_budget_full = (vec_inflight >= 4'd4);

    // 基址冒险：rs1 的生产者还在 ID/EX 或 EX/MEM，地址会算错。对这两段
    // 全停顿；生产者进 MEM/WB 后由 ID 旁路接住（距离 3 不停）。wb_hit 已
    // 含 rd!=0，rs1=x0 天然不命中。id_uses_rs1 门把 VMAC/VXOR 排除在外：
    // 它们的 [19:15] 是向量号 vs1，不是标量基址，否则会撞上同号标量生产者
    // 白停几拍。
    // ponytail: 基址冒险用全停顿而不是 ID 级三选一 forwarding mux，因为
    // 向量地址只在 ID 用一次、不进 EX，建 mux 不值得。升级路径：若停顿
    // 在周期证据里变贵，再把 EX 入口的两条 forwarding 复制到 ID。
    assign vec_addr_hazard = (id_is_vec || id_is_vstart) && id_uses_rs1 &&
        (wb_hit(id_ex.valid, id_ex.wb_en, id_ex.rd, if_id.instr[19:15]) ||
         wb_hit(ex_mem.valid, ex_mem.wb_en, ex_mem.rd, if_id.instr[19:15]));

    assign id_vec_stall = id_is_vec &&
                          (vec_sb_hit || vec_budget_full || vec_addr_hazard ||
                           job_active);

    // VSTART 只在本条 ID 停顿条件里判「空闲」，不能把 job_active 并进
    // id_stall 总门：那会把后面的标量算术也冻住，破坏 job 级解耦。
    // mem_gate_open 复用 M2 的后端启动门表达式，保证发射拍没有更老的
    // 标量 LW/SW 还压在 id_ex/ex_mem。
    assign id_vstart_stall = id_is_vstart &&
                             (job_active || (vec_inflight != 4'd0) ||
                              !mem_gate_open || vec_addr_hazard);

    // ---- 双向 memory barrier · 规则 1：标量访存等向量访存退休（03 票）----
    // dmem 只有一个写口，标量 MEM 级的 SW 与后端 VSE 不得同沿写；读也必须
    // 看到程序序上更早的写。标量方向用 pending_vec_mem 计数：VLE/VSE 发射
    // 沿 +1、退休沿 -1（同沿既发既退净变化由 pending_vec_mem_next 统一算）。
    // 标量 LW/SW 在 ID 看到它非零就停——与 load-use 同一套冻结机制，排在
    // 后面的标量指令一起等。计数器只挡标量访存，不挡向量指令：向量之间
    // 靠队列按序，本来就按程序序。
    //
    // valid 门不可省：flush 只清 IF/ID 的 valid 而保留 instr，若一条错误
    // 路径的 LW 字残留、恰好撞上 pending≠0，就会在气泡上错误地冻结 pc。
    //
    // ponytail: 全量 barrier 粗但正确——任何标量访存都等全部向量访存，
    // 不按地址区分。升级路径是地址重叠检测（只挡真冲突），M2 不做。
    // M3 再加 job_active 一项：描述符取数与 done 写回期间，任何标量访存
    // 都停在 ID。升级路径相同，地址范围检测或间隙放行可以让轮询真正与
    // job 重叠；当前全量钉住下，轮询 LW 退化为等待完成。
    assign id_vec_is_mem = id_is_vle || id_is_vse;
    assign id_mem_barrier = if_id.valid && (id_mem_read || id_mem_write) &&
                            ((pending_vec_mem != 3'd0) || job_active);

    // 取数 / done 写回的安全性：VSTART 发射拍 mem_gate_open=1，且发射沿
    // ID/EX 注 bubble；更年轻的标量 LW/SW 从下一拍起被 job_active 钉在
    // ID，进不了 id_ex/ex_mem。所以 6 拍描述符取数和 done 写回期间没有
    // 标量 dmem 写，不需要额外门。
    // 无死锁：job 从不等待标量前端；被钉住的访存停在 if_id，不参与
    // mem_gate_open，更老的访存最多 2 拍排空。后端启动门只查 id_ex/
    // ex_mem，不会反过来等 if_id。
    // 发射成功 ≠ 停顿：vec_issue 只让 ID/EX 拿 bubble，pc 与 IF/ID 照常
    // 前进（下一条指令继续取指）。冲刷优先于发射：taken 分支同拍必须杀死
    // 错误路径上的向量指令——它不得进队列、不得置记分板（与 M1「flush
    // 优先于 stall」同源）。VSTART 同理，不满足全部启动条件就不产生副作用。
    assign vec_issue = id_is_vec && !id_stall && !ex_taken;
    assign vstart_issue = id_is_vstart && !id_stall && !ex_taken;

    // ---- M2 向量后端：逐 lane 执行 + 队列/ROB 的下一状态 ------------------
    // 后端是一个两态 FSM：
    //   B_IDLE：队列非空 → 本拍组合执行 lane 0，沿上进入 RUN；
    //   B_RUN ：本拍组合执行 lane = lane_cnt（1/2/3），沿上推进计数；
    //           lane_cnt==3 的沿同时做三件事：结果（work_next，含 lane 3）
    //           压入 ROB、队列弹出、回到 IDLE。
    // lane 的数据动作按 op 区分：VLE 读 dmem 进 work；VSE 把 vregs 源 lane
    // 写进 dmem；VMAC 做一次 32bit 乘累加；VXOR 做一次 32bit 异或（04 票）。
    // VSE 的 dmem 写与标量 SW 的 MEM 写同款（时序写），并进同一个 always_ff
    // 写口（互斥由下方 barrier 保证，见时序块注释）。VMAC/VXOR 不访存，
    // 不进 pending 计数、不受后端 barrier 门约束。
    //
    // 队列/ROB 的压入与弹出都发生在同一个完成沿，所以它们的 next 阵列必须
    // 一起算：先按弹出前移，再在尾部追加压入，时序块整体非阻塞赋值。
    // 不要拆成两个 always_ff 驱动同一数组——同一沿的读改写会丢条目。
    //
    // ponytail: 单执行单元 + 逐 lane（4 拍/条）是刻意简化：时间形状在波形
    // 里可读、周期可手推。升级路径是多 lane 并行（4 个 dmem 读口 / 拆分
    // work 寄存器）或多执行单元，M2 不做。

    logic        be_complete;  // 后端完成拍：该拍末沿弹队列 + 压 ROB
    logic        be_active;    // 本拍后端在动（启动拍或 RUN 拍）
    logic        be_head_store;
    logic [1:0]  be_lane;
    logic [AW-1:0] be_word;
    logic [31:0] be_lane_rdata;
    logic [127:0] be_vd_val, be_vs1_val, be_vs2_val;
    logic [31:0] be_mul_a, be_mul_b, be_mul_prod;
    vec_q_t      id_q_push;
    vec_q_t      fsm_q_push;
    rob_t        be_rob_push;

    // 完成沿有两种：
    //   - 装载（VLE）：启动拍读满 4 字即完成，同一沿弹队列 + 压 ROB；
    //   - 其余（VSE/VMAC/VXOR/VRED）：lane 3 结束的沿才完成。
    // 弹出跟完成走而不是跟启动走：计算类指令启动拍之后条目还得留着给
    // lane 1..3 读地址。
    assign be_wide_load = (q[0].op == OP_VLE);
    assign be_complete = (be_start && be_wide_load) ||
                         ((bstate == B_RUN) && (lane_cnt == 2'd3));

    // 退休条件：ROB 非空且队头 done。rob_count 门是必需的——rob 数组本身
    // 不复位（省 4 个 135bit 寄存器的复位逻辑），复位后数组里可能残留
    // valid=1 的旧条目，靠计数把幽灵条目挡在退休逻辑之外。
    assign rob_retire = (rob_count != 3'd0) && rob[0].valid && rob[0].done;

    // ---- 双向 memory barrier · 规则 2：向量访存等标量访存排空（03 票）----
    // 后端启动 VLE/VSE 前，等标量流水线 id_ex 与 ex_mem 段内无在飞访存。
    // 门只查这两段、**绝不查 if_id**：更年轻的标量访存已经被规则 1 的
    // pending 计数器钉死在 ID（pending 在向量发射沿就 +1，比后端启动早），
    // 永远进不了 id_ex，不构成 dmem 冲突；若把 if_id 也放进条件，被钉住的
    // 标量 LW 会反过来挡住向量启动——互相等待，死锁。id_ex/ex_mem 里的
    // 标量访存是向量发射前就已入管的更老指令，最多 2 拍流过 MEM，等得起。
    // 门是组合条件，B_IDLE 每拍重新判；B_RUN 中途不判——lane 执行期间
    // 标量访存已被计数器钉在 ID，不会插进来。
    //
    // ponytail: 同样是全量 barrier（不按地址区分）。升级路径是地址重叠
    // 检测，M2 不做。
    logic mem_gate_open, be_head_is_mem, be_gate_open;
    assign mem_gate_open =
        !(id_ex.valid && (id_ex.mem_read || id_ex.mem_write)) &&
        !(ex_mem.valid && (ex_mem.mem_read || ex_mem.mem_write));
    assign be_head_is_mem = (q[0].op == OP_VLE) || (q[0].op == OP_VSE) ||
                            (q[0].op == OP_VRED);
    // 纯计算向量指令（04 票的 VMAC/VXOR）不受 barrier 约束。
    assign be_gate_open = !be_head_is_mem || mem_gate_open;

    // 启动拍 = IDLE 且队列非空且门开。be_active 覆盖「lane 0 的组合执行拍」
    // 与「RUN 的三个推进拍」——VSE 的 lane 0 写在启动沿生效，漏掉这一拍
    // 会整体差一拍。
    assign be_start  = (bstate == B_IDLE) && (q_count != 3'd0) && be_gate_open;
    assign be_active = (bstate == B_RUN) || be_start;

    // 本拍处理哪个 lane：IDLE 的启动拍固定 lane 0，RUN 拍是 lane_cnt。
    assign be_lane = (bstate == B_IDLE) ? 2'd0 : lane_cnt;
    // 字索引加法：addr_word 与 dmem 索引同宽（AW），lane 显式零扩展到同宽。
    // 结果回绕仍存在，但只在基址 + 3 越过 dmem 末端时发生（软件越界）。
    assign be_word = q[0].addr_word + {{(AW-2){1'b0}}, be_lane};
    assign be_lane_rdata = dmem[be_word];

    // 向量源操作数：执行时读 vregs（不在发射时快照）。正确性由「队列按序 +
    // ROB 按序退休 + 发射时记分板查源」保证——源 vreg 若有未退休写，发射
    // 就被挡住；执行期间更年轻的写不可能先退休。
    //
    // 特别地，后端在上一条退休的同一拍启动下一条时，读到的 vregs 仍是旧值；
    // 但下一条的 vd/vs 若与上一条 vd 相同，发射早被记分板挡到退休之后
    // （清位沿的下一拍才放行），所以同拍读旧值不构成错误。这就是解耦核里
    // 依赖链仍然串行的原因：记分板只让无冲突的指令重叠。
    assign be_head_store = (q[0].op == OP_VSE);

    // 执行期操作数：架构值 + ROB 前递。流水发射后，生产者完成即压 ROB，
    // 但要等退休才写 vregs；消费者下一拍启动时读到的是旧值。ROB 按序，
    // 扫描取最年轻的匹配写（后扫到的覆盖先扫到的）即可拿到正确值。
    // 存储条目没有结果，靠 is_store 排除。
    function automatic [127:0] rob_forward(input [2:0] idx);
        rob_forward = vregs[idx];
        for (int i = 0; i < 4; i++) begin
            if (rob[i].valid && !rob[i].is_store && (rob[i].vd == idx)) begin
                rob_forward = rob[i].result;
            end
        end
    endfunction

    assign be_vd_val  = rob_forward(q[0].vd);
    assign be_vs1_val = rob_forward(q[0].vs1);
    assign be_vs2_val = rob_forward(q[0].vs2);

    // VMAC 的 32bit 乘法：操作数与结果都显式声明 32bit。结果取低 32 位是
    // ISA 语义（回绕，无饱和/无标志位），不是溢出 bug；显式 32bit 中间量
    // 让 SV 的宽度扩展规则没有发挥空间。
    // ponytail: 每 lane 一拍一次乘加、结果截到 32bit；升级路径是 int8 打包
    // 乘加或多 lane 并行（M3/档位二），M2 不做。
    assign be_mul_a = be_vs1_val[32 * be_lane +: 32];
    assign be_mul_b = be_vs2_val[32 * be_lane +: 32];
    assign be_mul_prod = be_mul_a * be_mul_b;

    always_comb begin
        // 在旧值上覆盖本拍 lane 的 32bit 槽位；lane 3 完成时这个 work_next
        // 就是完整的 128bit 结果。压 ROB 必须用它，不能用在沿上才更新的
        // 旧 work——那会差最后一个 lane（本设计最容易差一拍的地方）。
        work_next = work;
        case (q[0].op)
            // 装载一次搬 4 个连续字：dmem 索引加 1/2/3 只在本拍组合路径上，
            // 结果整体写进 work_next（宽装载不经过 lane 循环）。
            OP_VLE: work_next = {dmem[be_word + AW'(3)], dmem[be_word + AW'(2)],
                                 dmem[be_word + AW'(1)], be_lane_rdata};
            OP_VMAC: begin
                // 启动拍（IDLE，lane 0）的累加器初值是旧 vd（整个 128bit，
                // 不能只初始化 lane 0，其余 lane 会残留上一次执行的 work）；
                // 之后各 lane 的初值是本指令已累加好的 work 槽位。
                if (bstate == B_IDLE) begin
                    work_next = be_vd_val;
                end
                work_next[32 * be_lane +: 32] =
                    (bstate == B_IDLE ? be_vd_val[32 * be_lane +: 32]
                                      : work[32 * be_lane +: 32]) + be_mul_prod;
            end
            OP_VXOR: begin
                // 4 个 lane 全部覆写，不需要初值（清零惯用法 vd=vd^vd）。
                // 源 vd 在发射时已被记分板保证无未退休写。
                work_next[32 * be_lane +: 32] =
                    be_vs1_val[32 * be_lane +: 32] ^
                    be_vs2_val[32 * be_lane +: 32];
            end
            OP_VRED: begin
                // VMAC 得到的是逐 lane 部分积，不是点积。VRED 用 work 的
                // lane0 槽做 32bit 累加器：启动拍清 0 再加 lane0，之后每拍
                // 加一个 lane。整 128bit 初值必须清掉，不能沿用上一条 work。
                if (bstate == B_IDLE) begin
                    work_next = 128'd0;
                end
                // 启动拍从 0 开始，不能读上一条 VMAC 残留的 work[31:0]。
                // 队列按序执行保证 VRED 启动时 vregs[3] 已是最后一条 VMAC 的
                // 完成值（VMAC 完成沿写 vreg，VRED 最早下一拍启动），无需在
                // 发射时快照源。
                work_next[31:0] = (bstate == B_IDLE ? 32'd0 : work[31:0]) +
                                  be_vs1_val[32 * be_lane +: 32];
            end
            default: work_next[32 * be_lane +: 32] = be_lane_rdata;
        endcase
    end

    // 发射条目：ID 级把译码结果打包。操作数不打包（传编号不传数据）。
    always_comb begin
        id_q_push.op        = id_vec_op;
        id_q_push.vd        = id_vd;
        // vs1 只有 R-type 计算形态有效；vs2 是 VSE 的存储数据源与
        // VMAC/VXOR 的第二源。VLE 的 [24:20] 是 imm[4:0]，不能填进来。
        id_q_push.vs1       = (id_is_vmac || id_is_vxor) ? id_vs1 : 3'd0;
        id_q_push.vs2       = (id_is_vse || id_is_vmac || id_is_vxor) ?
                              id_vs2 : 3'd0;
        id_q_push.addr_word = id_vec_word;
    end

    // 05 票的生成顺序：四行一组，块在外、行在内。
    //   组首：每行一条 VXOR 清零自己的 acc（acc 编号 = 3 + 行号）；
    //   每块：VLE v2 装 x（组内四行复用）→ 每行 VLE v1 装权重块 + VMAC；
    //   组尾：每行 VRED 把 acc 归约成 32bit 写 y[row_cnt + 行号]。
    // 相比 01 票的「每块装一次 x」，x 装载从 4 次降到 1 次，这是利用率从
    // ~44% 再推到 ~72% 的来源（VLE 本身在 05 票里已压到 1 拍）。
    always_comb begin
        fsm_q_push.op        = OP_VXOR;
        fsm_q_push.vd        = 3'd3 + {1'b0, g_row};
        fsm_q_push.vs1       = 3'd3 + {1'b0, g_row};
        fsm_q_push.vs2       = 3'd3 + {1'b0, g_row};
        fsm_q_push.addr_word = '0;
        case (gen_step)
            PH_LOADX: begin  // VLE v2, x 块
                fsm_q_push.op        = OP_VLE;
                fsm_q_push.vd        = 3'd2;
                fsm_q_push.vs1       = 3'd0;
                fsm_q_push.vs2       = 3'd0;
                fsm_q_push.addr_word = x_chunk_ptr;
            end
            PH_ROWLOAD: begin  // VLE v1, W 块
                fsm_q_push.op        = OP_VLE;
                fsm_q_push.vd        = 3'd1;
                fsm_q_push.vs1       = 3'd0;
                fsm_q_push.vs2       = 3'd0;
                fsm_q_push.addr_word = w_chunk_ptr;
            end
            PH_MAC: begin  // VMAC acc, v1, v2
                fsm_q_push.op        = OP_VMAC;
                fsm_q_push.vs1       = 3'd1;
                fsm_q_push.vs2       = 3'd2;
            end
            PH_RED: begin  // VRED acc → y[row_cnt + g_row]
                fsm_q_push.op        = OP_VRED;
                fsm_q_push.vd        = 3'd0;
                fsm_q_push.vs1       = 3'd3 + {1'b0, g_row};
                fsm_q_push.vs2       = 3'd0;
                fsm_q_push.addr_word = desc_out_w + row_cnt + AW'(g_row);
            end
            default: ;  // PH_ZERO：用上面的 VXOR 默认值
        endcase
    end

    // job FSM 的发射条件：队列与 ROB 各留一个空位就压入下一条，不等上一条
    // 完全退休。正确性来自「队列按序执行 + ROB 按序退休」：后端完成沿写
    // vregs，下一条最早在下一拍启动，读到的已是新值；同拍读旧值的情形被
    // 队列顺序排除。软件向量指令仍由记分板判据挡在发射前，job_active 期间
    // 它们进不了队列，FSM 是唯一生产者。稳态每条微操作 1 拍（VLE，05 票）
    // 或 4 拍（计算类，逐 lane）；剩余天花板是 lane 串行本身。
    assign fsm_push = (jstate == J_GEN) &&
                      (q_count != 3'd4) && (rob_count != 3'd4);

    // 完成条目：单后端按序完成，压入即 done。VSE/VRED 都是存储语义：
    // is_store=1 让退休只弹 ROB、不写 vregs；VRED 的 dmem 写已在完成沿发生。
    // is_mem 由 be_head_is_mem 统一给出，VRED 也参与 pending 计数。
    logic be_head_is_store;
    assign be_head_is_store = be_head_store || (q[0].op == OP_VRED);

    always_comb begin
        be_rob_push.valid    = 1'b1;
        be_rob_push.done     = 1'b1;
        be_rob_push.is_store = be_head_is_store;
        be_rob_push.is_mem   = be_head_is_mem;
        be_rob_push.vd       = q[0].vd;
        be_rob_push.result   = be_head_is_store ? 128'd0 : work_next;
    end

    // 队列 next：先整体前移（弹出），再在尾部追加（压入）。压入位置 =
    // q_count - pop，发射预算保证不越界（q+rob<4 ⇒ q≤3，弹后更小）。
    always_comb begin
        for (int i = 0; i < 4; i++) begin
            q_next[i] = q[i];
        end
        if (be_complete) begin
            for (int i = 0; i < 3; i++) begin
                q_next[i] = q[i + 1];
            end
        end
        // 压入索引取 2 位：发射预算保证压入时 q_count ≤ 3（q+rob<4），
        // 有弹出时更小，所以 [1:0] 不会截掉有效位。
        if (vec_issue || fsm_push) begin
            q_next[q_count[1:0] - (be_complete ? 2'd1 : 2'd0)] =
                job_active ? fsm_q_push : id_q_push;
        end
        q_count_next = q_count - (be_complete ? 3'd1 : 3'd0) +
                       ((vec_issue || fsm_push) ? 3'd1 : 3'd0);
    end

    // ROB next：与队列同款——退休（队头弹出）与压入可在同一沿发生。
    always_comb begin
        for (int i = 0; i < 4; i++) begin
            rob_next[i] = rob[i];
        end
        if (rob_retire) begin
            for (int i = 0; i < 3; i++) begin
                rob_next[i] = rob[i + 1];
            end
        end
        // 压入索引同理取 2 位：后端在跑说明队列非空（q≥1），预算不变式
        // q+rob ≤ 4 给出 rob ≤ 3；有退休时更小。
        if (be_complete) begin
            rob_next[rob_count[1:0] - (rob_retire ? 2'd1 : 2'd0)] = be_rob_push;
        end
        rob_count_next = rob_count - (rob_retire ? 3'd1 : 3'd0) +
                         (be_complete ? 3'd1 : 3'd0);
    end

    // 记分板 next：程序指令与 FSM 微操作同一规则——VLE/VMAC/VXOR 置 vd，
    // VSE/VRED 无目的不置位；退休清位不变。同一 vd 可能有多条未退休写，
    // 提前清位无碍：job 内没人查记分板，J_FLAG 等全排空后才放行软件指令。
    // 这里仍显式记账，维持「有未退休写就有位」的不变式。
    always_comb begin
        scoreboard_next = scoreboard;
        if ((vec_issue && (id_is_vle || id_is_vmac || id_is_vxor)) ||
            (fsm_push && ((fsm_q_push.op == OP_VLE) ||
                          (fsm_q_push.op == OP_VMAC) ||
                          (fsm_q_push.op == OP_VXOR)))) begin
            scoreboard_next[job_active ? fsm_q_push.vd : id_vd] = 1'b1;
        end
        if (rob_retire && !rob[0].is_store) begin
            scoreboard_next[rob[0].vd] = 1'b0;
        end
    end

    // pending 计数 next：VLE/VSE/VRED 发射 +1、退休 -1。VRED 虽然只写
    // 一个字，仍占一个后端访存周期，必须参与同一 barrier 记账。
    always_comb begin
        pending_vec_mem_next = pending_vec_mem +
            ((vec_issue && id_vec_is_mem) ? 3'd1 : 3'd0) +
            ((fsm_push && ((fsm_q_push.op == OP_VLE) ||
                           (fsm_q_push.op == OP_VRED))) ? 3'd1 : 3'd0) -
            ((rob_retire && rob[0].is_mem) ? 3'd1 : 3'd0);
    end

    // 三个 dmem 写来源的真值条件（优先级 done > VRED > VSE，见声明处注释）。
    assign vec_done_we = (jstate == J_FLAG) && (q_count == 3'd0) &&
                         (rob_count == 3'd0);
    assign vec_vred_we = be_complete && (q[0].op == OP_VRED);
    assign vec_vse_we  = be_active && be_head_store;
    assign vec_dmem_we = vec_done_we || vec_vred_we || vec_vse_we;
    // done 字段固定在描述符第 6 个字：字下标 5（0 基），不是字节
    // 偏移 6。写回地址只加字索引，不参与字节寻址。
    assign vec_dmem_waddr = vec_done_we ? (desc_word + AW'(5)) :
                            vec_vred_we ? q[0].addr_word : be_word;
    assign vec_dmem_wdata = vec_done_we ? 32'd1 :
                            vec_vred_we ? work_next[31:0] :
                            be_vs2_val[32 * be_lane +: 32];
        end else begin : g_novec
            // 没有向量后端：发射口、停顿、barrier、写口全部常量拉平。
            // id_stall 退化成纯 load-use——与 m1b/m2s 的标量前端完全一致。
            assign vec_issue       = 1'b0;
            assign vstart_issue    = 1'b0;
            assign id_vec_stall    = 1'b0;
            assign id_vstart_stall = 1'b0;
            assign id_mem_barrier  = 1'b0;
            assign vec_dmem_we     = 1'b0;
            assign vec_dmem_waddr  = '0;
            assign vec_dmem_wdata  = 32'd0;
            assign vec_done_we     = 1'b0;
            assign vec_vred_we     = 1'b0;
            assign vec_vse_we      = 1'b0;
        end
    endgenerate

    // ---- 时序：流水线推进 ------------------------------------------------
    // 更新顺序按「从后往前」写：WB 用旧 MEM/WB 写回，再把后级寄存器的
    // 新值从旧前级搬过来。块内全部非阻塞赋值，读到的都是本拍开始时的值。
    //
    // 停顿与冲刷的优先级：flush 优先于 stall。分支 taken 时，ID 里的指令
    // 无论是否命中冒险都要被杀死，不必再等它的生产者。
    always_ff @(posedge clk) begin
        if (rst) begin
            // 同步高电平复位：PC 归零、寄存器堆清零、所有 pipeline register
            // 的 valid 清 0（流水线各级视为空）。dmem 与 imem 不参与复位
            // （imem 由 testbench 在释放复位前载入，dmem 由程序自己初始化）。
            pc <= 32'd0;
            for (int i = 0; i < 32; i++) begin
                regs[i] <= 32'd0;
            end
            if_id.valid  <= 1'b0;
            id_ex.valid  <= 1'b0;
            ex_mem.valid <= 1'b0;
            mem_wb.valid <= 1'b0;

            // 向量后端 / job FSM / vregs 的状态复位在这个时序块之外
            // （g_vec_seq），VECTOR_EN=0 时那些状态根本不存在。
        end else begin
            // WB：写寄存器堆。rd==0 的写入被丢弃（x0 硬连线零），这是流水线
            // 化之后仍然成立的写守卫。
            if (mem_wb.valid && mem_wb.wb_en && (mem_wb.rd != 5'd0)) begin
                regs[mem_wb.rd] <= mem_wb.wb_data;
            end

            // MEM → MEM/WB
            mem_wb.valid   <= ex_mem.valid;
            mem_wb.wb_data <= mem_wb_data;
            mem_wb.rd      <= ex_mem.rd;
            mem_wb.wb_en   <= ex_mem.wb_en;

            // MEM：SW 写 dmem（bubble 与错误路径指令被 valid 挡在门外）。
            if (ex_mem.valid && ex_mem.mem_write) begin
                dmem[ex_mem.alu_result[DMEM_IDX_W+1:2]] <= ex_mem.store_data;
            end

            // 向量/命令流对 dmem 的全部写入走同一条耦合写口（三个来源已在
            // g_vec 里按优先级合成）。与标量 SW 同拍互斥由双向 barrier 保证：
            // VSE 在飞时标量 SW 被钉在 ID，job 取数/done 写期间同样钉住。
            if (vec_dmem_we) begin
                dmem[vec_dmem_waddr] <= vec_dmem_wdata;
            end

            // EX → EX/MEM。store data 用 EX 入口 forwarding 后的 ex_rs2_v：SW 的
            // rs2 在 ID 锁存时可能读到旧值，在 EX 做 forwarding 后随 EX/MEM 带到 MEM，
            // MEM 级直接写 dmem，不需要再为 store data 加一套 mux。
            // ponytail: 这条选择把 store data 的 forwarding 点固定在 EX；若将来 MEM
            // 级也要旁路（例如更长的流水），再在 MEM 入口加 mux。
            ex_mem.valid      <= id_ex.valid;
            ex_mem.alu_result <= ex_result;
            ex_mem.store_data <= ex_rs2_v;
            ex_mem.rd         <= id_ex.rd;
            ex_mem.wb_en      <= id_ex.wb_en;
            ex_mem.mem_read   <= id_ex.mem_read;
            ex_mem.mem_write  <= id_ex.mem_write;

            // ID → ID/EX：
            //   - flush（ex_taken）：ID 里的指令在错误路径上，杀死 → bubble；
            //   - stall：ID 里的指令留下继续等，EX 拿到 bubble；
            //   - 向量发射：指令被压进队列、不进 EX，EX 同样拿 bubble；
            //   - 正常：把 ID 的译码结果与操作数锁进 ID/EX。
            if (ex_taken || id_stall || vec_issue || vstart_issue) begin
                id_ex.valid <= 1'b0;
            end else begin
                id_ex.valid       <= if_id.valid;
                id_ex.pc          <= if_id.pc;
                // 源寄存器号随控制信号一起锁存：EX 入口的 forwarding 要用
                // 它和 ex_mem.rd / mem_wb.rd 比较，不能再回头看 IF/ID。
                id_ex.rs1         <= if_id.instr[19:15];
                id_ex.rs2         <= if_id.instr[24:20];
                id_ex.uses_rs1    <= id_uses_rs1;
                id_ex.uses_rs2    <= id_uses_rs2;
                id_ex.rs1_v       <= id_rs1_v;
                id_ex.rs2_v       <= id_rs2_v;
                id_ex.imm         <= id_imm;
                id_ex.rd          <= id_rd;
                id_ex.wb_en       <= id_wb_en;
                id_ex.mem_read    <= id_mem_read;
                id_ex.mem_write   <= id_mem_write;
                id_ex.is_beq      <= id_is_beq;
                id_ex.is_bne      <= id_is_bne;
                id_ex.is_bltu     <= id_is_bltu;
                id_ex.is_bgeu     <= id_is_bgeu;
                id_ex.is_bge      <= id_is_bge;
                id_ex.is_jal      <= id_is_jal;
                id_ex.is_jalr     <= id_is_jalr;
                id_ex.alu_use_imm <= id_alu_use_imm;
                id_ex.alu_op      <= id_alu_op;
            end

            // IF/ID 与 PC：
            //   - flush：清掉已取到的错误路径指令，pc 改跳目标地址；
            //   - stall：PC 与 IF/ID 一起保持（IF 会反复重取同一条）；
            //   - 正常（含向量发射）：把本拍取的指令锁进 IF/ID，pc 前进一条。
            // 注意发射与停顿的区别：vec_issue 走的就是「正常」这一支——
            // 向量指令离队进后端队列，前端继续取指，解耦从这里开始。
            if (ex_taken) begin
                if_id.valid <= 1'b0;
                pc          <= ex_target;
            end else if (id_stall) begin
                // 保持不动
            end else begin
                if_id.valid <= 1'b1;
                if_id.pc    <= pc;
                if_id.instr <= if_instr;
                pc          <= pc + 32'd4;
            end
        end
    end

    // 向量后端 / 队列 / ROB / job FSM 的沿更新。与标量 always_ff 分块只是为了
    // 让 VECTOR_EN=0 能把整块时序逻辑剥掉：两块写的是互不相交的信号集合，
    // 同一时钟沿上的非阻塞语义与原先单块完全一样。
    generate
        if (VECTOR_EN != 0) begin : g_vec_seq
            always_ff @(posedge clk) begin
                if (rst) begin
                    // 计数与 FSM 必须显式清零（Verilator 2-state 不依赖初值）。
                    // 队列/ROB 数组本身不复位——计数为 0 时不会有任何逻辑读到
                    // 它们的旧内容（退休逻辑用 rob_count 挡幽灵条目）。
                    for (int i = 0; i < 8; i++) begin
                        vregs[i] <= 128'd0;
                    end
                    q_count          <= 3'd0;
                    rob_count        <= 3'd0;
                    scoreboard       <= 8'd0;
                    pending_vec_mem  <= 3'd0;
                    bstate           <= B_IDLE;
                    lane_cnt         <= 2'd0;
                    work             <= 128'd0;

                    // M3：复位清 FSM / job_active / 取数计数。描述符寄存器不复位，
                    // 由第一次 J_FETCH 全量覆盖；jstate=J_IDLE 时不会读取旧内容。
                    jstate           <= J_IDLE;
                    job_active       <= 1'b0;
                    desc_word        <= '0;
                    fcnt             <= 3'd0;
                    gen_step         <= PH_ZERO;
                    g_row            <= 2'd0;
                    row_cnt          <= '0;
                    w_grp_ptr        <= '0;
                    w_row_ptr        <= '0;
                    chunk_cnt        <= '0;
                    w_chunk_ptr      <= '0;
                    x_chunk_ptr      <= '0;
                    chunks_minus1    <= '0;
                end else begin
                // ---- M2 向量后端：队列 / 记分板 / ROB / FSM 的沿更新 ----------
                // 退休：ROB 队头 done → 写 vregs、清记分板位（清位经
                // scoreboard_next 完成）。每拍最多退休一条，这是向量寄存器堆
                // 唯一的架构写入口。VSE 是存储：只弹 ROB，不写 vregs。
                if (rob_retire && !rob[0].is_store) begin
                    vregs[rob[0].vd] <= rob[0].result;
                end

                // 队列与 ROB 整体换到 next 状态（弹出/压入/退休可在同一沿组合）。
                for (int i = 0; i < 4; i++) begin
                    q[i]   <= q_next[i];
                    rob[i] <= rob_next[i];
                end
                q_count         <= q_count_next;
                rob_count       <= rob_count_next;
                scoreboard      <= scoreboard_next;
                pending_vec_mem <= pending_vec_mem_next;

                // ---- M3 job FSM：FETCH → GEN（R>0）或 FLAG（R=0）→ IDLE ----
                // 发射沿把字节地址转成字索引（低 2 位按 LW/SW 同款忽略）；6 拍
                // FETCH 每拍读一个字，fcnt==5 的沿按 R 进入 GEN 或 FLAG。FLAG 等
                // q+rob 全空，下一拍硬件才看到退休沿后的计数变化，写 done 并清 job_active。
                if (vstart_issue) begin
                    desc_word  <= id_vec_word;
                    job_active <= 1'b1;
                    jstate     <= J_FETCH;
                    fcnt       <= 3'd0;
                    gen_step   <= 3'd0;
                end else begin
                    case (jstate)
                        J_FETCH: begin
                            case (fcnt)
                                3'd0: desc_in_w  <= desc_fetch_data[AW+1:2];
                                3'd1: desc_w_w   <= desc_fetch_data[AW+1:2];
                                3'd2: desc_out_w <= desc_fetch_data[AW+1:2];
                                3'd3: desc_k     <= desc_fetch_data;
                                3'd4: desc_r     <= desc_fetch_data;
                                3'd5: desc_done  <= desc_fetch_data;
                                default: ;
                            endcase
                            fcnt <= fcnt + 3'd1;
                            if (fcnt == 3'd5) begin
                                // R=0 保留 01 票空 job 的完成沿；R>=1 进入
                                // 行/块循环。每次 FETCH 都从描述符重新初始化所有
                                // 生成器状态，不依赖复位值，多 job 才不会串状态。
                                jstate <= (desc_r != 32'd0) ? J_GEN : J_FLAG;
                                gen_step <= PH_ZERO;
                                g_row    <= 2'd0;
                                row_cnt  <= '0;
                                w_grp_ptr <= desc_w_w;
                                w_row_ptr <= desc_w_w;
                                // K>>2 是块数；FETCH 末沿锁存块数−1，GEN 不再
                                // 做除法/移位。K>=4 且为 4 的倍数，减 1 不下溢。
                                // 切片取 AW 位：K=260 的 65 块、K=16384 的 4096 块
                                // 都装得下，不再有「K/4 截到 8bit」的天花板。
                                chunks_minus1 <= desc_k[AW+1:2] - AW'(1);
                                chunk_cnt   <= '0;
                                w_chunk_ptr <= desc_w_w;
                                x_chunk_ptr <= desc_in_w;
                            end
                        end
                        J_GEN: begin
                            if (fsm_push) begin
                                case (gen_step)
                                    PH_ZERO: begin
                                        // 组首：逐行 VXOR 清零，行号满则进块循环。
                                        if ({1'b0, g_row} == rows_in_grp - 3'd1) begin
                                            g_row       <= 2'd0;
                                            gen_step    <= PH_LOADX;
                                        end else begin
                                            g_row <= g_row + 2'd1;
                                        end
                                    end
                                    PH_LOADX: gen_step <= PH_ROWLOAD;
                                    PH_ROWLOAD: gen_step <= PH_MAC;
                                    PH_MAC: begin
                                        if ({1'b0, g_row} != rows_in_grp - 3'd1) begin
                                            // 同一块换下一行：权重指针 += K（当前块
                                            // 偏移已含在内），x 指针不动。
                                            g_row       <= g_row + 2'd1;
                                            w_row_ptr   <= w_row_ptr + desc_k[AW-1:0];
                                            w_chunk_ptr <= w_chunk_ptr + desc_k[AW-1:0];
                                            gen_step    <= PH_ROWLOAD;
                                        end else if (chunk_cnt == chunks_minus1) begin
                                            // 末块末行：进组尾归约。
                                            g_row    <= 2'd0;
                                            gen_step <= PH_RED;
                                        end else begin
                                            // 下一块：回到组首行，两个指针都按块号
                                            // 重算（<<2 代替乘法器，AW 宽度自然截断）。
                                            g_row       <= 2'd0;
                                            chunk_cnt   <= chunk_cnt + AW'(1);
                                            w_chunk_ptr <= w_grp_ptr +
                                                           ((chunk_cnt + AW'(1)) << 2);
                                            x_chunk_ptr <= desc_in_w +
                                                           ((chunk_cnt + AW'(1)) << 2);
                                            gen_step    <= PH_LOADX;
                                        end
                                    end
                                    PH_RED: begin
                                        if ({1'b0, g_row} != rows_in_grp - 3'd1) begin
                                            g_row <= g_row + 2'd1;
                                        end else if (desc_r - 32'(row_cnt) <= 32'd4) begin
                                            // 末组：排空后写 done。
                                            jstate <= J_FLAG;
                                        end else begin
                                            // 下一组：行号 +4，组基址 += 4*K（K<<2）。
                                            row_cnt   <= row_cnt + AW'(4);
                                            w_grp_ptr <= w_grp_ptr + AW'(desc_k << 2);
                                            w_row_ptr <= w_grp_ptr + AW'(desc_k << 2);
                                            g_row     <= 2'd0;
                                            chunk_cnt <= '0;
                                            w_chunk_ptr <= w_grp_ptr + AW'(desc_k << 2);
                                            x_chunk_ptr <= desc_in_w;
                                            gen_step  <= PH_ZERO;
                                        end
                                    end
                                    default: jstate <= J_FLAG;
                                endcase
                            end
                        end
                        J_FLAG: begin
                            if ((q_count == 3'd0) && (rob_count == 3'd0)) begin
                                job_active <= 1'b0;
                                jstate     <= J_IDLE;
                            end
                        end
                        default: ;  // J_IDLE 保持；非法状态不产生副作用
                    endcase
                end

                // 后端 FSM：IDLE 启动 lane 0（结果在 work_next 里，沿上锁存）；
                // RUN 推进 lane；lane 3 完成的沿回 IDLE。压 ROB 与弹队列在上述
                // next 阵列里已于同一沿完成，这里只负责状态与 work 累积。
                if (bstate == B_IDLE) begin
                    // 宽装载在启动沿即完成：work_next 已由 ROB 压入带走，
                    // 不必锁存，也不进 RUN。
                    if (be_start && !be_wide_load) begin
                        work     <= work_next;
                        lane_cnt <= 2'd1;
                        bstate   <= B_RUN;
                    end
                end else begin
                    work <= work_next;
                    if (lane_cnt == 2'd3) begin
                        bstate   <= B_IDLE;
                        lane_cnt <= 2'd0;
                    end else begin
                        lane_cnt <= lane_cnt + 2'd1;
                    end
                end
                end
            end
        end
    endgenerate

endmodule
