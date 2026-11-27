// ============================================================================
// core_top — M1 五级流水线 RV32I 子集核（M1a 全停顿 / M1b forwarding）
//
// 原理：把 M0 单周期的一条指令拆成五个流水级（stage），相邻指令在不同级
// 重叠执行。同一时刻最多五条指令在飞：
//
//   IF   →   ID   →   EX   →  MEM   →   WB
//   取指     译码     执行     访存     写回
//
// 级间用 pipeline register 把上一级的结果锁存给下一级；它们也是教学观测点，
// 波形里每一拍都能指出每条指令在哪一级。指令 i 在第 i 拍进入 IF，无停顿无
// 冲刷时第 i+4 拍在 WB 写回。
//
// 正确性策略由 FORWARD 参数切换：
//   FORWARD=0（M1a）「全停顿」：ID 级发现当前指令要读的寄存器还被前面某条
//     指令攥着（RAW hazard），就冻结 PC 与 IF/ID，并向 EX 注入一个 bubble，
//     直到生产者写回并离开流水线。代价是周期数多，但换来「正确性靠停顿
//     保证」这条底线。
//   FORWARD=1（M1b）「forwarding」：EX 入口加 EX/MEM→EX 与 MEM/WB→EX 两条
//     forwarding 路径，覆盖 ALU 操作数、分支比较与 store data；ID 读再加一条
//     MEM/WB→ID 旁路（因为本设计不允许寄存器堆半拍 tricks）。数据停顿只剩
//     load-use 一格：LW 在 EX 时数据未出，消费者停一拍，之后由 MEM/WB→EX
//     接住。
//
// ponytail: 单个模块、按流水级分段组织，不预拆 hazard unit / ALU 子模块。
// 五级在一个文件里从上到下读完，正好对应波形里的五栏；拆模块属于为未来投机
// 抽象。升级路径：某一级膨胀到影响可读性（最可能是 EX 或 hazard 检测）时再拆。
//
// ponytail: 顶层数组名（regs/imem/dmem）直接暴露给 cocotb 层次化引用，与 M0
// 相同的已知天花板。升级路径：需要稳定观测接口时加 observation wrapper，
// 而不是往核里加 debug 端口。
//
// ponytail: 分支与 JAL 在 EX 级决议，taken 时冲刷 IF/ID 与 ID/EX，固定 2 拍
// 惩罚（目标指令比理想顺序流晚 2 拍进 EX）。这是刻意简化：EX 决议组合路径
// 短、逻辑直白。升级路径是 ID 级提前决议或分支预测，M1 不做。
// ============================================================================
module core_top #(
    // M1a/M1b 开关：0 = 全停顿，1 = forwarding。Makefile 的 m1b 档用
    // -GFORWARD=1 编译；同一文件、同一测试缝，两档 diff 就是对比材料。
    // 用 int 而不是 bit：Verilator 的 -G 把 1 当 32 位常量，赋给 1 位
    // parameter 会报 WIDTHTRUNC 并中止构建；int 与命令行取值同宽，无警告。
    parameter int FORWARD = 0
) (
    input  logic clk,
    input  logic rst
);

    // ---- 架构状态（与 M0 同名同宽，测试缝不变）----------------------------
    // 32×32bit 寄存器堆。x0 不设特殊存储：复位清零后，所有写回都带
    // `rd != 0` 守卫，因此 regs[0] 永远是 0，读侧不需要额外 mux。
    logic [31:0] regs [0:31];

    // 指令 ROM：256 字，字寻址。pc 是字节地址，所以用 pc[9:2] 取字索引
    // （低 2 位是字节内偏移，只支持字对齐，直接忽略）。
    logic [31:0] imem [0:255];

    // 数据 RAM：256 字，字寻址；LW/SW 读写它，与 imem 完全独立。
    logic [31:0] dmem [0:255];

    // 程序计数器：字节地址，含义与 M0 观测一致——它是 IF 级本拍取指的地址。
    logic [31:0] pc;

    // 参数开关收成 1 位使能，供下面所有条件使用（参数本身是 int，见上）。
    logic forward_en;
    assign forward_en = (FORWARD != 0);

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
    // 操作数在 ID 级读一次就锁住：M1a 靠全停顿保证读到最新值；M1b 允许锁到
    // 旧值，由 EX 入口的 forwarding 或 ID 的 MEM/WB 旁路纠正。EX 级不直接读寄存器堆，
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
        logic        is_jal;
        logic        alu_use_imm; // ALU 的 B 口选 imm 而不是 rs2_v
        logic [2:0]  alu_op;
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

    // ---- IF 级：取指 + PC 更新 --------------------------------------------
    // 指令 ROM 组合读：本拍 pc 指向哪条，if_instr 就是哪条。pc 的更新
    // （+4 / 保持 / 跳转目标）统一放在时序块的末尾按优先级决定。
    logic [31:0] if_instr;
    assign if_instr = imem[pc[9:2]];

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
    localparam logic [2:0] ALU_ADD = 3'd0;
    localparam logic [2:0] ALU_SUB = 3'd1;
    localparam logic [2:0] ALU_AND = 3'd2;
    localparam logic [2:0] ALU_OR  = 3'd3;
    localparam logic [2:0] ALU_XOR = 3'd4;
    localparam logic [2:0] ALU_SLT = 3'd5;
    localparam logic [2:0] ALU_LUI = 3'd6;  // 结果 = 立即数
    localparam logic [2:0] ALU_JAL = 3'd7;  // 结果 = 自身 pc + 4（链接值）

    // 译码输出（全部在 ID 级组合产生，下一拍随 ID/EX 锁存）。
    logic [31:0] id_imm;
    logic [4:0]  id_rd;
    logic        id_wb_en;
    logic        id_mem_read;
    logic        id_mem_write;
    logic        id_is_beq;
    logic        id_is_bne;
    logic        id_is_jal;
    logic        id_alu_use_imm;
    logic [2:0]  id_alu_op;
    // 本指令是否真的把 rs1/rs2 当源寄存器用。这组信号只给 hazard 检测用：
    // LUI/JAL 的 [19:15]/[24:20] 字段是 rd 不是 rs，若不加区分就会误停顿。
    logic        id_uses_rs1;
    logic        id_uses_rs2;

    always_comb begin
        id_rd         = if_id.instr[11:7];
        id_imm        = 32'd0;
        id_wb_en      = 1'b0;
        id_mem_read   = 1'b0;
        id_mem_write  = 1'b0;
        id_is_beq     = 1'b0;
        id_is_bne     = 1'b0;
        id_is_jal     = 1'b0;
        id_alu_use_imm = 1'b0;
        id_alu_op     = ALU_ADD;
        id_uses_rs1   = 1'b0;
        id_uses_rs2   = 1'b0;

        case (if_id.instr[6:0])
            // ADDI（I-type）：rd = rs1 + imm。
            7'b0010011: begin
                if (if_id.instr[14:12] == 3'b000) begin
                    id_wb_en       = 1'b1;
                    id_uses_rs1    = 1'b1;
                    id_alu_use_imm = 1'b1;
                    id_imm         = id_imm_i;
                    id_alu_op      = ALU_ADD;
                end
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

            // 未定义的 opcode：当作不写回的空操作顺序流过。M0 的单周期版
            // 用「pc 原地不动」表示非法指令；流水线里要复刻这一点会引入
            // 额外的取指冻结逻辑，而 13 条指令子集之外本来就不在测试范围。
            default: ;
        endcase
    end

    // ---- ID 级读寄存器堆 + M1b 的 MEM/WB→ID 旁路 --------------------------
    // 寄存器堆组合读：用 IF/ID 里指令的 rs1/rs2 字段直接索引。写回发生在
    // WB 级的时钟沿（非阻塞），所以本拍读到的仍是「写回前」的旧值。
    //
    // M1b 的 MEM/WB→ID 旁路：为什么两条 EX forwarding 路径还不够？
    // 生产者比消费者早 3 个取指槽时，消费者在 ID 那一拍生产者在 MEM/WB；
    // 下一拍消费者进 EX，生产者已经写回并离开流水线，EX 入口两条路径都
    // 接不到它。一个容易忽略的细节：常说「WB 生效沿之后寄存器堆已是新值，
    // ID 组合读天然最新」，但那只对距离 ≥4 成立——距离 3 的 ID 读发生在
    // 写回沿之前。教科书用「寄存器堆写前半拍、读后半拍」补这一拍，本设计
    // 刻意不做半拍 tricks（02 票契约），所以在 ID 读这一处显式旁路：命中
    // MEM/WB 的 wb_data 就直接送进 ID/EX 锁存器。它补的是 ID 读的同沿
    // 可见性，不是第三条 EX forwarding 路径；若命中更年轻的 EX/MEM 生产者，
    // 下一拍 EX 入口的 mux 会覆盖这里的值。
    //
    // ponytail: 用显式 MEM/WB→ID 旁路换掉寄存器堆「写前半拍/读后半拍」
    // tricks。天花板是 ID 读多一级组合 mux；升级路径：若将来允许寄存器堆
    // 写穿透，或把操作数读挪到 EX，这条旁路可以删掉。
    //
    // wb_hit 是 ID 旁路、EX 两条 forwarding 路径与 M1a 全停顿共用的谓词：
    // valid && wb_en && rd!=0 && rd==src。写一次，多处比较只换输入。
    function automatic logic wb_hit(input logic valid, input logic wb_en,
                                    input logic [4:0] rd, input logic [4:0] src);
        wb_hit = valid && wb_en && (rd != 5'd0) && (rd == src);
    endfunction

    logic [31:0] id_rs1_v, id_rs2_v;
    logic        id_wb_bypass_rs1, id_wb_bypass_rs2;

    // 旁路只对「本指令真的读这个源」生效：LUI/JAL 的 [19:15]/[24:20]
    // 字段不是源，不参与，和 hazard 检测的口径一致。
    assign id_wb_bypass_rs1 = forward_en && id_uses_rs1 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd,
                                     if_id.instr[19:15]);
    assign id_wb_bypass_rs2 = forward_en && id_uses_rs2 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd,
                                     if_id.instr[24:20]);

    always_comb begin
        id_rs1_v = id_wb_bypass_rs1 ? mem_wb.wb_data : regs[if_id.instr[19:15]];
        id_rs2_v = id_wb_bypass_rs2 ? mem_wb.wb_data : regs[if_id.instr[24:20]];
    end

    // ---- hazard 检测：M1a 全停顿 / M1b 只剩 load-use ----------------------
    // 两类检测共用一条原则：只比较「本条指令实际用到的源」
    // （id_uses_rs1/rs2），rd==0 的写不参与（x0 恒零，避免无谓气泡）。
    //
    // M1a（FORWARD=0）全停顿：生产者还在 EX/MEM/WB 任一级就命中。这三级
    // 里的指令都还没写回，ID 组合读到的都是旧值；命中就冻结 PC 与 IF/ID
    // （波形里指令停在 ID），并向 EX 注入 bubble，直到生产者离开 WB 的
    // 下一拍再放行。
    //
    // M1b（FORWARD=1）窄检测：EX/MEM 与 MEM/WB 的生产者由 EX 入口的
    // forwarding 接住，距离 3 的生产者由上面的 MEM/WB→ID 旁路接住；唯一
    // 接不住的是 load-use——LW 的数据在 EX 级还没出（EX/MEM 里只有地址），
    // 消费者必须停一拍，等 LW 进 MEM/WB 后由 MEM/WB→EX 路径接住（数据在
    // wb_data）。注意这里是「替换」全停顿而不是叠加：否则 forwarding 就白加了。
    //
    // ponytail: M1a 全停顿是正确性底线；M1b 把停顿压到 load-use 一格。
    // 再往前是寄存器堆半拍 tricks、load 提前一拍（MEM 组合旁路）或分支预测，
    // M1 不做。
    logic id_stall, id_full_stall, id_load_use;
    logic ex_hazard, mem_hazard, wb_hazard;

    // 同一个冒险谓词套三段（EX / MEM / WB 的生产者）：wb_hit 判「会写回、
    // rd≠0 且命中」，外面再乘上本条指令是否真的用这个源。三段只换输入。
    function automatic logic raw_hazard(input logic valid, input logic wb_en,
                                        input logic [4:0] rd);
        raw_hazard = (id_uses_rs1 &&
                      wb_hit(valid, wb_en, rd, if_id.instr[19:15])) ||
                     (id_uses_rs2 &&
                      wb_hit(valid, wb_en, rd, if_id.instr[24:20]));
    endfunction

    assign ex_hazard  = raw_hazard(id_ex.valid,  id_ex.wb_en,  id_ex.rd);
    assign mem_hazard = raw_hazard(ex_mem.valid, ex_mem.wb_en, ex_mem.rd);
    assign wb_hazard  = raw_hazard(mem_wb.valid, mem_wb.wb_en, mem_wb.rd);

    assign id_full_stall = if_id.valid && (ex_hazard || mem_hazard || wb_hazard);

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

    assign id_stall = forward_en ? id_load_use : id_full_stall;

    // ---- EX 级：forwarding 选路 + ALU + 分支 / JAL 决议 + 访存地址计算 ----
    // M1b 的两条 forwarding 路径都在 EX 入口：ALU、分支比较、访存地址与 store data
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
    logic        ex_taken;
    logic        ex_fwd_rs1_exmem, ex_fwd_rs1_memwb;
    logic        ex_fwd_rs2_exmem, ex_fwd_rs2_memwb;

    // uses 门和 hazard 检测同口径：LUI/JAL 的伪源字段不参与选路。
    assign ex_fwd_rs1_exmem = forward_en && id_ex.uses_rs1 &&
                              wb_hit(ex_mem.valid, ex_mem.wb_en, ex_mem.rd, id_ex.rs1);
    assign ex_fwd_rs1_memwb = forward_en && id_ex.uses_rs1 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd, id_ex.rs1);
    assign ex_fwd_rs2_exmem = forward_en && id_ex.uses_rs2 &&
                              wb_hit(ex_mem.valid, ex_mem.wb_en, ex_mem.rd, id_ex.rs2);
    assign ex_fwd_rs2_memwb = forward_en && id_ex.uses_rs2 &&
                              wb_hit(mem_wb.valid, mem_wb.wb_en, mem_wb.rd, id_ex.rs2);

    always_comb begin
        // 每口独立的 newest-first 三选一 mux。FORWARD=0 时选择信号恒 0，
        // 直通 ID 锁存值，行为与 02 票的 M1a 完全一致。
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
            default: ex_result = 32'd0;
        endcase
    end

    // 分支目标 = 分支指令自身 pc + imm_b（不是 pc+4+imm），与 M0 语义一致。
    assign ex_target = id_ex.pc + id_ex.imm;

    // taken = JAL 无条件，或 BEQ/BNE 比较成立。比较用的是 forwarding 后的操作数：
    // 「先 forwarding、再比较」，分支操作数依赖前一条指令时 taken 判定不会用旧值。
    assign ex_taken = id_ex.valid &&
                      (id_ex.is_jal ||
                       (id_ex.is_beq && (ex_rs1_v == ex_rs2_v)) ||
                       (id_ex.is_bne && (ex_rs1_v != ex_rs2_v)));

    // ---- MEM 级：dmem 读写 ------------------------------------------------
    // 读是组合的：地址来自 EX/MEM 的 alu_result，字对齐直接取 [9:2]。
    // 写是时序的：SW 在 MEM 级的时钟沿写 dmem。
    logic [31:0] mem_rdata, mem_wb_data;
    assign mem_rdata   = dmem[ex_mem.alu_result[9:2]];
    // WB 数据选择：LW 取 dmem 读出值，其余（ALU/JAL/LUI）取 ALU 结果。
    assign mem_wb_data = ex_mem.mem_read ? mem_rdata : ex_mem.alu_result;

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
                dmem[ex_mem.alu_result[9:2]] <= ex_mem.store_data;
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
            //   - 正常：把 ID 的译码结果与操作数锁进 ID/EX。
            if (ex_taken || id_stall) begin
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
                id_ex.is_jal      <= id_is_jal;
                id_ex.alu_use_imm <= id_alu_use_imm;
                id_ex.alu_op      <= id_alu_op;
            end

            // IF/ID 与 PC：
            //   - flush：清掉已取到的错误路径指令，pc 改跳目标地址；
            //   - stall：PC 与 IF/ID 一起保持（IF 会反复重取同一条）；
            //   - 正常：把本拍取的指令锁进 IF/ID，pc 前进一条。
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

endmodule
