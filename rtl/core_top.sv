// ============================================================================
// core_top — M0 单周期 RV32I 子集核
//
// 原理：单周期（single-cycle）组织把一条指令的 fetch → decode → execute →
// writeback 全部塞进同一个时钟上升沿内完成，因此每条指令恰好占一个周期，
// CPI = 1。代价是时钟周期必须长到容纳最慢的一条指令（关键路径 = 取指 +
// 译码 + ALU + 写回），没有流水线重叠；这正是 M0 要建立的心智模型，也是
// M1 五级流水线的对比基线。
//
// 存储：Harvard 式——指令 ROM（imem）与数据 RAM（dmem）是两个独立数组，
// 取指与访存各自访问一个，单周期内互不打架，波形上也一眼能分清。
//
// ponytail: M0 刻意只做一个模块，不拆 ALU / 译码器 / 寄存器堆子模块。
// 单周期核全部行为在一个 always_ff 里读完最省心；拆模块属于为未来投机
// 抽象。升级路径：M1 流水线化时按流水级拆模块，测试缝仍是 core_top 顶层。
//
// ponytail: 顶层数组名（regs/imem/dmem）直接暴露给 cocotb 层次化引用，
// 是 testbench 与实现耦合的已知天花板。升级路径：需要稳定观测接口时加
// observation wrapper，而不是往核里加 debug 端口。
// ============================================================================
module core_top (
    input  logic clk,
    input  logic rst
);

    // ---- 架构状态 ---------------------------------------------------------
    // 32×32bit 寄存器堆。x0 不设特殊存储：复位清零后，所有写回都带
    // `rd != 0` 守卫，因此 regs[0] 永远是 0，读侧不需要额外 mux。
    logic [31:0] regs [0:31];

    // 指令 ROM：256 字，字寻址。pc 是字节地址，所以用 pc[9:2] 取字索引
    // （低 2 位是字节内偏移，M0 只支持字对齐，直接忽略）。
    logic [31:0] imem [0:255];

    // 数据 RAM：256 字，字寻址；LW/SW 读写它，与 imem 完全独立。
    logic [31:0] dmem [0:255];

    // 程序计数器：字节地址。
    logic [31:0] pc;

    // 取指：组合读指令 ROM。pc[9:2] 覆盖 256 字（1KB 字节空间）。
    logic [31:0] instr;
    assign instr = imem[pc[9:2]];

    // ---- 单周期执行 -------------------------------------------------------
    // 一个 always_ff 完成取指→译码→执行→写回。块内先用阻塞赋值算好
    // 「下一拍要写什么」（wb_*）和「下一拍 pc 去哪」（next_pc），最后统一
    // 非阻塞更新寄存器堆与 pc——这样每条指令的读写都发生在同一个时钟沿，
    // 语义上就是「本周期读旧值、下周期见新值」。
    always_ff @(posedge clk) begin
        logic [31:0] rs1_v, rs2_v;
        logic [31:0] imm_i, imm_s, imm_b, imm_j;
        logic [31:0] addr;
        logic [31:0] wb_data, next_pc;
        logic [4:0]  wb_rd;
        logic        wb_en;

        if (rst) begin
            // 同步高电平复位：PC 归零、寄存器堆全清零，保证每个测试从
            // 已知状态出发（imem 由 testbench 在复位释放前载入；dmem 由
            // 程序自己的 SW 初始化，不参与复位）。
            pc <= 32'd0;
            for (int i = 0; i < 32; i++) begin
                regs[i] <= 32'd0;
            end
        end else begin
            // 读寄存器堆（组合读，单周期内即取即用）。
            rs1_v = regs[instr[19:15]];
            rs2_v = regs[instr[24:20]];

            // 立即数拼接：位序严格照 RV32I 手册，不自己推导。
            // I-type：imm[11:0] 就是 instr[31:20]，符号扩展到 32 位。
            imm_i = {{20{instr[31]}}, instr[31:20]};
            // S-type：SW 没有 rd 字段，立即数被拆成 [31:25] 与 [11:7] 两段，
            // 拼接时低位段在高位段之后补回——这是 RV32I 为保住 rs1/rs2
            // 字段位置做的重排。位序照手册抄，不自己推。
            imm_s = {{20{instr[31]}}, instr[31:25], instr[11:7]};
            // B-type：分支偏移被拆成 imm[12|10:5] 与 imm[4:1|11] 两组，
            // 因为 [11:8] 要让位给 funct3、[7] 要让位给 imm[11]；最低位
            // 恒 0（指令 4 字节对齐）。这里的拼接位序照手册原样抄。
            imm_b = {{19{instr[31]}}, instr[31], instr[7], instr[30:25],
                     instr[11:8], 1'b0};
            // J-type：imm[20|10:1|11|19:12] 分散在指令高位，按手册重排。
            imm_j = {{11{instr[31]}}, instr[31], instr[19:12],
                     instr[20], instr[30:21], 1'b0};

            // 默认：不写回、顺序执行下一条。
            wb_en   = 1'b0;
            wb_rd   = 5'd0;
            wb_data = 32'd0;
            next_pc = pc + 32'd4;

            case (instr[6:0])
                // ADDI（I-type）：opcode 0010011，funct3 000。
                // rd = rs1 + sign_extend(imm[11:0])。
                7'b0010011: begin
                    if (instr[14:12] == 3'b000) begin
                        wb_en   = 1'b1;
                        wb_rd   = instr[11:7];
                        wb_data = rs1_v + imm_i;
                    end
                end

                // R-type：opcode 0110011，funct7/funct3 共同区分运算。
                // 为什么用 funct7：ADD 与 SUB 的 funct3 都是 000，只能靠
                // funct7 的 bit30（0=ADD，1=SUB）区分——这是 RISC-V 把
                // 减法塞进同一 opcode 空间的省编码设计。
                7'b0110011: begin
                    wb_en = 1'b1;
                    wb_rd = instr[11:7];
                    case ({instr[31:25], instr[14:12]})
                        {7'b0000000, 3'b000}: wb_data = rs1_v + rs2_v;   // ADD
                        {7'b0100000, 3'b000}: wb_data = rs1_v - rs2_v;   // SUB
                        {7'b0000000, 3'b111}: wb_data = rs1_v & rs2_v;   // AND
                        {7'b0000000, 3'b110}: wb_data = rs1_v | rs2_v;   // OR
                        {7'b0000000, 3'b100}: wb_data = rs1_v ^ rs2_v;   // XOR
                        // SLT 必须用 $signed：RV32I 的 SLT 是有符号比较，
                        // 无符号比较是另一条 SLTU（不在 M0 清单）。若按
                        // 无符号比，-1 会被当成 0xFFFFFFFF 大于 1，语义就错。
                        {7'b0000000, 3'b010}: wb_data = ($signed(rs1_v) < $signed(rs2_v)) ? 32'd1 : 32'd0;
                        default: wb_en = 1'b0;  // 未支持的 funct 组合：不写回

                    endcase
                end

                // LUI（U-type）：opcode 0110111。
                // 高 20 位立即数搬到 rd[31:12]，低 12 位补零。经典用法是
                // LUI + ADDI 拼任意 32bit 常数（ADDI 负责低 12 位并符号扩展）。
                7'b0110111: begin
                    wb_en   = 1'b1;
                    wb_rd   = instr[11:7];
                    wb_data = {instr[31:12], 12'b0};
                end

                // LW（I-type）：opcode 0000011，funct3 010（字加载）。
                // 字节地址转字索引：地址低 2 位是字节内偏移，字对齐访问时
                // 直接丢掉 [1:0]，用 [9:2] 索引 256 字 dmem。
                //
                // ponytail: 字对齐天花板——只支持 32bit 字访存，地址低 2 位
                // 忽略，非对齐 / 字节 / 半字（LB/LBU/LH/LHU/SB/SH）一律不做，
                // 非对齐也不 trap。升级路径：按 funct3 区分访问宽度 + 字节使能，
                // 软件栈需要字节访存时再加。
                7'b0000011: begin
                    if (instr[14:12] == 3'b010) begin
                        addr    = rs1_v + imm_i;
                        wb_en   = 1'b1;
                        wb_rd   = instr[11:7];
                        wb_data = dmem[addr[9:2]];
                    end
                end

                // SW（S-type）：opcode 0100011，funct3 010（字存储）。
                // 只写 dmem、不写寄存器堆——S-type 根本没有 rd 字段。
                // 和 imem 分开的 dmem 就是 Harvard 结构：同一个周期里取指
                // 读 imem、访存读写 dmem，互不抢占端口。
                7'b0100011: begin
                    if (instr[14:12] == 3'b010) begin
                        addr = rs1_v + imm_s;
                        dmem[addr[9:2]] <= rs2_v;
                    end
                end

                // BEQ / BNE（B-type）：opcode 1100011，funct3 区分。
                // 关键语义：分支目标 = 当前 pc + imm，不是 pc+4+imm；
                // 不跳转时保持默认的 pc+4。分支不写寄存器（没有 rd 字段）。
                // 单周期内比较与 pc 选择都在同一个时钟沿完成，因此 M0 没有
                // 分支延迟槽、也没有分支惩罚——M1 流水线才需要处理这些。
                7'b1100011: begin
                    case (instr[14:12])
                        3'b000: if (rs1_v == rs2_v) next_pc = pc + imm_b;  // BEQ
                        3'b001: if (rs1_v != rs2_v) next_pc = pc + imm_b;  // BNE
                        default: ; // 其他分支不在 M0 清单，按顺序执行
                    endcase
                end

                // JAL（J-type）：opcode 1101111。
                // 链接值 = 当前 pc + 4（返回地址）写 rd；pc = pc + imm。
                // rd=x0 时链接值被 x0 写守卫丢弃，就是「原地自环」的用法。
                7'b1101111: begin
                    wb_en   = 1'b1;
                    wb_rd   = instr[11:7];
                    wb_data = pc + 32'd4;
                    next_pc = pc + imm_j;
                end

                // ponytail: M0 不实现非法指令陷阱（trap），测试只喂合法程序。
                // 未定义的 opcode 原地自环，波形里 pc 卡住即可定位；已列
                // opcode 的未支持 funct3/funct7 不写回、按默认 pc+4 顺序执行。
                // 升级路径：软件栈需要异常时再加 illegal-instruction exception
                // 与 mtvec/mepc。
                default: next_pc = pc;
            endcase

            // 统一写回：rd == 0 的写入被丢弃（x0 硬连线零）。
            if (wb_en && (wb_rd != 5'd0)) begin
                regs[wb_rd] <= wb_data;
            end
            pc <= next_pc;
        end
    end

endmodule
