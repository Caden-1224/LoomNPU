# reject_custom.S —— 拒绝夹具：自定义编码不必是 VSTART。
#
# VSTART 是 (funct3=100, rd=x0, opcode=0x0B)；这里把 funct3 改成 101，其余不动。
# elf2img.py 的放行判据是「精确字模式」而不是「只要不是 <unknown> 就放行」，
# 所以这份映像必须在载入前被拒——否则 RTL 会把这条错编码当 NOP 走，结果悄悄错。
# 地址选在 .text.start，与被放行的那条 VSTART 只差一个字段：判据的边界。
    .section .text.start, "ax"
    .globl  _entry
_entry:
    .word   0x0005500B          # custom-0、funct3=101、rd=x0：不是 VSTART
    j       _entry
