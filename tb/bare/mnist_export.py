"""票 06：真实 MNIST 训练 + 量化导出（numpy，不需要 torch）。

输入是 MNIST 原始 idx 文件目录，输出是三份可重复生成的产物：

    tb/hex/mnist_model.json    模型数组与尺度、来源校验值和环境记录
    tb/hex/mnist.dmem.hex      05 那套布局上的 dmem 数据段（参数 + 哨兵）
    tb/hex/mnist_samples.json  训练前登记的两张留出样本（本脚本只读它）

为什么用 numpy 而不是 PyTorch：这张 MLP 只有 784×16 + 16×10 个权重，numpy 的
BLAS 足够，少一个 200MB 依赖和一条版本绑定。训练、量化、导出全在这一个文件里，
回归只读导出产物，不重新训练（票面要求）。

量化契约（与 05 的目标程序逐字一致）：
    输入 0…127（像素截断除以 2，输入尺度 1）
    第一层 raw = Σ x·q1，b1 量化到 s1；ReLU 后算术右移 shift，饱和到 127
    隐藏激活尺度 = s1 · 2^shift；第二层 raw = Σ hid·q2，b2 量化到该尺度乘 s2
    第二层 logits = raw + b2，argmax 并列取最小类别号
权重是每层单尺度、零点 0 的对称 int8（范围 −127…127，不用 −128）。
"""

import argparse
import gzip
import hashlib
import json
import os
import struct
import sys
import time

import numpy as np

HIDDEN = 16
OUT = 10
PIXELS = 784
SHIFT_MAX = 31
# 像素截断除以 2：255 // 2 = 127，正好是 int8 正半轴上界。
PIXEL_SHIFT = 1


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_idx(path):
    """读 idx 文件（图像 0x803 / 标签 0x801），校验魔数与长度。"""
    with gzip.open(path) as f:
        magic, = struct.unpack(">I", f.read(4))
        if magic == 0x00000803:
            n, rows, cols = struct.unpack(">III", f.read(12))
            assert (rows, cols) == (28, 28), (rows, cols)
            return np.frombuffer(f.read(), dtype=np.uint8).reshape(n, rows * cols)
        assert magic == 0x00000801, f"{path}: 魔数 {magic:#x} 不是 idx"
        n, = struct.unpack(">I", f.read(4))
        return np.frombuffer(f.read(), dtype=np.uint8).reshape(n)


def train(x_tr, y_tr, seed, epochs, batch, lr):
    """784 → 16 → 10：ReLU + 交叉熵，Adam。确定性来自种子与固定批次顺序。"""
    rng = np.random.default_rng(seed)
    w1 = rng.normal(0, np.sqrt(2.0 / PIXELS), (HIDDEN, PIXELS)).astype(np.float32)
    b1 = np.zeros(HIDDEN, np.float32)
    w2 = rng.normal(0, np.sqrt(2.0 / HIDDEN), (OUT, HIDDEN)).astype(np.float32)
    b2 = np.zeros(OUT, np.float32)
    params = [w1, b1, w2, b2]
    m = [np.zeros_like(p) for p in params]
    v = [np.zeros_like(p) for p in params]
    beta1, beta2, eps = 0.9, 0.999, 1e-8
    step = 0
    for epoch in range(1, epochs + 1):
        order = rng.permutation(len(x_tr))
        loss_sum = 0.0
        for i in range(0, len(order), batch):
            idx = order[i:i + batch]
            xb = x_tr[idx].astype(np.float32) / 127.0
            yb = y_tr[idx]
            a1 = np.maximum(xb @ w1.T + b1, 0.0)
            z2 = a1 @ w2.T + b2
            z2 -= z2.max(axis=1, keepdims=True)
            p = np.exp(z2)
            p /= p.sum(axis=1, keepdims=True)
            loss_sum += -np.log(p[np.arange(len(idx)), yb] + 1e-12).sum()
            g = p.copy()
            g[np.arange(len(idx)), yb] -= 1.0
            g /= len(idx)
            g_w2 = g.T @ a1
            g_b2 = g.sum(axis=0)
            g_a1 = (g @ w2) * (a1 > 0)
            g_w1 = g_a1.T @ xb
            g_b1 = g_a1.sum(axis=0)
            step += 1
            for p_, g_, m_, v_ in zip(params, (g_w1, g_b1, g_w2, g_b2), m, v):
                m_ *= beta1
                m_ += (1 - beta1) * g_
                v_ *= beta2
                v_ += (1 - beta2) * g_ * g_
                mhat = m_ / (1 - beta1 ** step)
                vhat = v_ / (1 - beta2 ** step)
                p_ -= lr * mhat / (np.sqrt(vhat) + eps)
        print(f"epoch {epoch:2d}  loss {loss_sum / len(x_tr):.4f}  "
              f"({time.time() - T0:.0f}s)", flush=True)
    return w1, b1, w2, b2


def quantize(w, scale):
    """对称 per-tensor int8：零点 0，舍入到最近，裁到 ±127（避开 −128 的不对称）。"""
    q = np.clip(np.rint(w / scale), -127, 127).astype(np.int8)
    return q


def forward_int(x_int, q1, b1q, shift, q2, b2q):
    """整数参考实现：与 RTL 的目标程序同序、同截断方式。"""
    raw1 = (x_int.astype(np.int32) @ q1.T.astype(np.int32)).astype(np.int64)
    pre = raw1 + b1q
    act = np.maximum(pre, 0)
    hid = act >> shift
    hid = np.minimum(hid, 127)
    raw2 = (hid.astype(np.int32) @ q2.T.astype(np.int32)).astype(np.int64)
    logits = raw2 + b2q
    best = np.argmax(logits, axis=1)  # 并列取第一个 = 最小类别号
    return raw1, pre, hid, raw2, logits, best, hid


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, help="MNIST idx.gz 所在目录")
    ap.add_argument("--out-dir", default=os.path.join(os.path.dirname(__file__), "..", "hex"))
    ap.add_argument("--seed", type=int, default=20261208)
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--batch", type=int, default=128)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--base-dmem", default=None,
                    help="05 的 dmem 镜像（默认 <out-dir>/bare_mlp_s3s.dmem.hex）")
    args = ap.parse_args()
    global T0
    T0 = time.time()

    files = ("train-images-idx3-ubyte", "train-labels-idx1-ubyte",
             "t10k-images-idx3-ubyte", "t10k-labels-idx1-ubyte")
    paths = [os.path.join(args.data_dir, f + ".gz") for f in files]
    for p in paths:
        if not os.path.exists(p):
            sys.exit(f"缺数据集文件：{p}（不下载、不用手写权重代替）")
    hashes = {os.path.basename(p): md5(p) for p in paths}
    x_tr, y_tr, x_te, y_te = (read_idx(paths[0]), read_idx(paths[1]),
                              read_idx(paths[2]), read_idx(paths[3]))

    samples_path = os.path.join(args.out_dir, "mnist_samples.json")
    with open(samples_path, encoding="utf-8") as f:
        samples = json.load(f)
    assert len(samples["samples"]) >= 2 and len({s["label"] for s in samples["samples"]}) == 2
    for s in samples["samples"]:
        raw = x_te[s["index"]]
        assert hashlib.md5(raw.tobytes()).hexdigest() == s["pixels_u8_md5"], \
            f"样本 {s['index']} 与登记时的像素校验值不符"
        assert s["pixels_0to127"] == [int(v) >> PIXEL_SHIFT for v in raw]

    print(f"训练 {len(x_tr)} 张，测试 {len(x_te)} 张，种子 {args.seed}", flush=True)
    w1, b1, w2, b2 = train(x_tr, y_tr, args.seed, args.epochs, args.batch, args.lr)

    s1 = float(np.abs(w1).max() / 127.0)
    s2 = float(np.abs(w2).max() / 127.0)
    q1 = quantize(w1, s1)
    q2 = quantize(w2, s2)
    # 第一层 bias 的尺度 = 输入尺度(1) × 权重尺度 s1；第二层用隐藏激活尺度 × s2。
    b1q = np.rint(b1 / s1).astype(np.int64)
    x_tr_int = (x_tr >> PIXEL_SHIFT).astype(np.int32)
    x_te_int = (x_te >> PIXEL_SHIFT).astype(np.int32)

    # 右移量由训练集上的量化实际范围定：最大值 >> shift ≤ 127，只用训练数据校准。
    pre_max = int(np.maximum(x_tr_int @ q1.T.astype(np.int32) + b1q, 0).max())
    shift = 0
    while (pre_max >> shift) > 127 and shift < SHIFT_MAX:
        shift += 1
    assert (pre_max >> shift) <= 127 and shift < SHIFT_MAX, pre_max
    hs = s1 * (2.0 ** shift)
    b2q = np.rint(b2 / (hs * s2)).astype(np.int64)

    for name, arr in (("b1", b1q), ("b2", b2q)):
        assert np.abs(arr).max() < 2 ** 31, name
    raw1_tr, pre_tr, hid_tr, _, logits_tr, _, _ = forward_int(
        x_tr_int, q1, b1q, shift, q2, b2q)
    assert np.abs(raw1_tr + b1q).max() < 2 ** 31, "第一层加 bias 溢出 int32"
    assert np.abs(logits_tr).max() < 2 ** 31, "第二层加 bias 溢出 int32"

    def acc(x_int, y):
        return float(np.mean(forward_int(x_int, q1, b1q, shift, q2, b2q)[5] == y))

    def float_acc(x, y):
        a1 = np.maximum(x.astype(np.float32) / 127.0 @ w1.T + b1, 0.0)
        return float(np.mean(np.argmax(a1 @ w2.T + b2, axis=1) == y))

    host_int_acc = acc(x_te_int, y_te)
    host_float_acc = float_acc(x_te, y_te)
    print(f"宿主参考准确率：float {host_float_acc:.4f} / int8 量化 {host_int_acc:.4f}",
          flush=True)

    held = []
    for s in samples["samples"]:
        x = np.array([s["pixels_0to127"]], dtype=np.int32)
        raw1, pre, hid, raw2, logits, best, _ = forward_int(x, q1, b1q, shift, q2, b2q)
        held.append({
            "index": s["index"], "label": s["label"],
            "pixels_u8_md5": s["pixels_u8_md5"],
            "l1_raw": raw1[0].tolist(), "l1_biased": pre[0].tolist(),
            "hidden": hid[0].tolist(), "l2_raw": raw2[0].tolist(),
            "logits": logits[0].tolist(), "class": int(best[0]),
        })
        print(f"留出样本 {s['index']}（真值 {s['label']}）：预测 {int(best[0])}", flush=True)

    model = {
        "shape": {"in": PIXELS, "hidden": HIDDEN, "out": OUT},
        "layout": "见 tb/bare/mlp.ld：w1 字 1024..13567、b1 13568..13583、"
                  "shift 13584..13599、w2 13600..13759、b2 13760..13769",
        "pixel_rule": f"u8 >> {PIXEL_SHIFT} → 0…127；轴顺序 行优先 row*28+col",
        "weight_quant": "每层单尺度对称 int8，零点 0，rint 舍入，裁到 ±127",
        "bias_quant": "第一层尺度 s1；第二层尺度 s1·2^shift·s2；rint 到 int64 后核 int32",
        "input_scale": 1.0, "s1": s1, "s2": s2, "hidden_scale": hs, "shift": shift,
        "w1": q1.astype(int).tolist(), "b1": b1q.tolist(),
        "w2": q2.astype(int).tolist(), "b2": b2q.tolist(),
        "source": {"files": hashes,
                   "note": "MNIST idx 原始文件（canonical gz），只用了 train 与 t10k"},
        "train": {"seed": args.seed, "epochs": args.epochs, "batch": args.batch,
                  "lr": args.lr, "algorithm": "ReLU MLP + 交叉熵 + Adam",
                  "python": sys.version.split()[0], "numpy": np.__version__},
        "host_reference": {"float_acc_t10k": host_float_acc,
                           "int8_acc_t10k": host_int_acc,
                           "note": "宿主参考，只说明导出模型本身；不是 RTL 准确率"},
        "held_out": held,
    }
    model_path = os.path.join(args.out_dir, "mnist_model.json")
    with open(model_path, "w", encoding="utf-8") as f:
        json.dump(model, f)
    print(f"写 {model_path}", flush=True)

    base = args.base_dmem or os.path.join(args.out_dir, "bare_mlp_s3s.dmem.hex")
    with open(base, encoding="ascii") as f:
        words = [int(line.strip(), 16) for line in f if line.strip()]
    # 符号表跟着可执行文件命名：bare_mlp_s3s.json（不是 .dmem.json）
    sym_path = base.replace(".dmem.hex", ".json")
    with open(sym_path, encoding="utf-8") as f:
        meta = json.load(f)
    base_addr = 0x1_0000
    def word(name):
        return (meta["symbols"][name] - base_addr) // 4
    seg = {"mlp_w1": q1.astype(np.int32).ravel(), "mlp_b1": b1q.astype(np.int32),
           "mlp_shift": np.full(HIDDEN, shift, np.int32),
           "mlp_w2": q2.astype(np.int32).ravel(), "mlp_b2": b2q.astype(np.int32)}
    # 05 的夹具 b2 末两个字是 0，镜像只到最后一条非零字（13768）；真实模型
    # 的参数可能更长，按需补零把镜像延长到最后一个参数字。
    need = max(word(n) + len(a) for n, a in seg.items())
    words.extend([0] * (need - len(words)))
    for name, arr in seg.items():
        at = word(name)
        for i, v in enumerate(arr):
            words[at + i] = int(v) & 0xFFFF_FFFF
    # 输入区清空：镜像只带模型，图像由 cocotb 按样本铺进去（05 的夹具输入
    # 首项 7 / 末项 3 不能留在真实模型镜像里）。
    at = word("mlp_in")
    for i in range(PIXELS):
        words[at + i] = 0
    dmem_path = os.path.join(args.out_dir, "mnist.dmem.hex")
    with open(dmem_path, "w", encoding="ascii", newline="\n") as f:
        for w in words:
            f.write(f"{w:08x}\n")
    print(f"写 {dmem_path}（{len(words)} 字，md5 {md5(dmem_path)}）", flush=True)
    print(f"总耗时 {time.time() - T0:.0f}s", flush=True)


if __name__ == "__main__":
    T0 = time.time()
    main()
