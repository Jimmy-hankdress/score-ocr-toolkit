# -*- coding: utf-8 -*-
"""小型 CNN 簡譜數字分類器（NumPy 訓練，ONNX 匯出）。
框架選擇理由：PyTorch CPU 來源下載失敗（網路），改以 NumPy 手寫
im2col 卷積訓練，零付費、授權無虞（NumPy BSD）；推論以 onnxruntime
（MIT）執行，與產品既有相依一致。架構：Conv16-Pool-Conv32-Pool-FC96-FC9。
類別：0-7 數字 + 8=reject（非簡譜數字字形）。
資料：合成字型渲染（開源字型）+ 基準集真實字形；驗證以頁為單位切分，
IMG_5701 整頁留作驗證（不進訓練），避免同頁洩漏。
"""
import json, time
from pathlib import Path
import numpy as np

HERE = Path(__file__).resolve().parent
rng = np.random.default_rng(42)

syn = np.load(HERE / "synthetic.npz"); Xs, Ys = syn["X"], syn["Y"]
real = np.load(HERE / "real_glyphs.npz"); Xr, Yr, Pr = real["X"], real["Y"], real["P"]
VAL_PAGE = "IMG_5701.JPG"
val_mask = Pr == VAL_PAGE
Xr_tr, Yr_tr = Xr[~val_mask], Yr[~val_mask]
Xr_va, Yr_va = Xr[val_mask], Yr[val_mask]
# 合成驗證切分 10%
nva = int(len(Ys) * 0.1)
Xs_va, Ys_va = Xs[:nva], Ys[:nva]
Xs_tr, Ys_tr = Xs[nva:], Ys[nva:]
# 真實字形增廣（平移/雜訊）+ 過採樣
def augment(Xr_):
    outs = []
    for v in Xr_:
        w = v.copy()
        dy, dx = rng.integers(-2, 3), rng.integers(-2, 3)
        w = np.roll(np.roll(w, dy, 0), dx, 1)
        if dy > 0: w[:dy] = 0
        if dy < 0: w[dy:] = 0
        if dx > 0: w[:, :dx] = 0
        if dx < 0: w[:, dx:] = 0
        w = np.clip(w + rng.normal(0, 0.05, w.shape).astype(np.float32), 0, 1)
        outs.append(w)
    return np.stack(outs).astype(np.float32)
Xr_aug = np.concatenate([Xr_tr, augment(Xr_tr), augment(Xr_tr)])
Yr_aug = np.concatenate([Yr_tr]*3)
X = np.concatenate([Xs_tr] + [Xr_aug]*3)
Y = np.concatenate([Ys_tr] + [Yr_aug]*3)
print("train", X.shape, "real_tr", Xr_tr.shape, "real_val", Xr_va.shape)

# ---------------- 模型 ----------------
def init():
    p = {}
    p["W1"] = rng.normal(0, np.sqrt(2/9), (16, 1, 3, 3)).astype(np.float32); p["b1"] = np.zeros(16, np.float32)
    p["W2"] = rng.normal(0, np.sqrt(2/(16*9)), (32, 16, 3, 3)).astype(np.float32); p["b2"] = np.zeros(32, np.float32)
    p["W3"] = rng.normal(0, np.sqrt(2/1120), (1120, 96)).astype(np.float32); p["b3"] = np.zeros(96, np.float32)
    p["W4"] = rng.normal(0, np.sqrt(2/96), (96, 9)).astype(np.float32); p["b4"] = np.zeros(9, np.float32)
    return p

def im2col(x, kh, kw, pad=1):
    N, C, H, W = x.shape
    xp = np.pad(x, ((0,0),(0,0),(pad,pad),(pad,pad)))
    cols = np.empty((N, C, kh, kw, H, W), dtype=x.dtype)
    for i in range(kh):
        for j in range(kw):
            cols[:, :, i, j] = xp[:, :, i:i+H, j:j+W]
    return cols.transpose(0, 4, 5, 1, 2, 3).reshape(N*H*W, C*kh*kw)

def conv_fwd(x, W, b):
    N, C, H, Wd = x.shape; F = W.shape[0]
    cols = im2col(x, 3, 3)
    out = cols @ W.reshape(F, -1).T + b
    return out.reshape(N, H, Wd, F).transpose(0, 3, 1, 2), cols

def conv_bwd(dout, cols, W, xshape):
    N, C, H, Wd = xshape; F = W.shape[0]
    d = dout.transpose(0, 2, 3, 1).reshape(N*H*Wd, F)
    dW = (d.T @ cols).reshape(W.shape)
    db = d.sum(0)
    dcols = d @ W.reshape(F, -1)
    dcols = dcols.reshape(N, H, Wd, C, 3, 3).transpose(0, 3, 4, 5, 1, 2)
    dxp = np.zeros((N, C, H+2, Wd+2), dtype=np.float32)
    for i in range(3):
        for j in range(3):
            dxp[:, :, i:i+H, j:j+Wd] += dcols[:, :, i, j]
    return dxp[:, :, 1:-1, 1:-1], dW, db

def pool_fwd(x):
    N, C, H, W = x.shape
    xr = x.reshape(N, C, H//2, 2, W//2, 2)
    out = xr.max(axis=(3, 5))
    arg = xr.reshape(N, C, H//2, 2, W//2, 2).transpose(0,1,2,4,3,5).reshape(N,C,H//2,W//2,4).argmax(-1)
    return out, arg

def pool_bwd(dout, arg, xshape):
    N, C, H, W = xshape
    d = np.zeros((N, C, H//2, W//2, 4), dtype=np.float32)
    np.put_along_axis(d, arg[..., None], dout[..., None], axis=-1)
    return d.reshape(N, C, H//2, W//2, 2, 2).transpose(0,1,2,4,3,5).reshape(N, C, H, W)

def forward(p, x, train=False):
    c = {}
    a1, c["cols1"] = conv_fwd(x, p["W1"], p["b1"]); a1 = np.maximum(a1, 0); c["a1"] = a1
    s1, c["arg1"] = pool_fwd(a1)
    a2, c["cols2"] = conv_fwd(s1, p["W2"], p["b2"]); a2 = np.maximum(a2, 0); c["a2"] = a2; c["s1shape"] = s1.shape
    s2, c["arg2"] = pool_fwd(a2)
    f = s2.reshape(len(x), -1); c["s2shape"] = s2.shape
    h = np.maximum(f @ p["W3"] + p["b3"], 0)
    if train:
        drop = (rng.random(h.shape) > 0.25).astype(np.float32) / 0.75
        h = h * drop; c["drop"] = drop
    c["f"] = f; c["h"] = h
    logits = h @ p["W4"] + p["b4"]
    return logits, c

def backward(p, c, dlogits, xshape):
    g = {}
    g["W4"] = c["h"].T @ dlogits; g["b4"] = dlogits.sum(0)
    dh = dlogits @ p["W4"].T
    if "drop" in c: dh = dh * c["drop"]
    dh[c["h"] <= 0] = 0
    g["W3"] = c["f"].T @ dh; g["b3"] = dh.sum(0)
    ds2 = (dh @ p["W3"].T).reshape(c["s2shape"])
    da2 = pool_bwd(ds2, c["arg2"], c["a2"].shape); da2[c["a2"] <= 0] = 0
    ds1, g["W2"], g["b2"] = conv_bwd(da2, c["cols2"], p["W2"], c["s1shape"])
    da1 = pool_bwd(ds1, c["arg1"], c["a1"].shape); da1[c["a1"] <= 0] = 0
    _, g["W1"], g["b1"] = conv_bwd(da1, c["cols1"], p["W1"], xshape)
    return g

def accuracy(p, Xv, Yv):
    preds = []
    for i in range(0, len(Yv), 256):
        logits, _ = forward(p, Xv[i:i+256][:, None])
        preds.append(logits.argmax(1))
    pred = np.concatenate(preds)
    return float((pred == Yv).mean()), pred

p = init()
best = {"acc": 0.0, "epoch": 0, "p": None}
m = {k: np.zeros_like(v) for k, v in p.items()}; v_ = {k: np.zeros_like(v) for k, v in p.items()}
t0 = time.time(); step = 0
BS = 64
PHASES = [("syn", 10, 1e-3), ("mix", 8, 3e-4)]
EPOCHS = sum(n for _, n, _ in PHASES)
ep = -1
for phase, n_epochs, LR in PHASES:
  for _ in range(n_epochs):
    ep += 1
    if phase == "syn":
        idx = rng.permutation(len(Ys_tr)); Xsh, Ysh = Xs_tr[idx], Ys_tr[idx]
    else:
        idx = rng.permutation(len(Y)); Xsh, Ysh = X[idx], Y[idx]
        tot_loss, nb = 0.0, 0
        for i in range(0, len(Y), BS):
            xb = Xsh[i:i+BS][:, None]; yb = Ysh[i:i+BS]
            logits, c = forward(p, xb, train=True)
            z = logits - logits.max(1, keepdims=True)
            prob = np.exp(z); prob /= prob.sum(1, keepdims=True)
            loss = -np.log(prob[np.arange(len(yb)), yb] + 1e-9).mean()
            dlogits = prob.copy(); dlogits[np.arange(len(yb)), yb] -= 1; dlogits /= len(yb)
            g = backward(p, c, dlogits, xb.shape)
            step += 1
            for k in p:
                m[k] = 0.9*m[k] + 0.1*g[k]; v_[k] = 0.999*v_[k] + 0.001*g[k]**2
                mh = m[k]/(1-0.9**step); vh = v_[k]/(1-0.999**step)
                p[k] -= LR * mh/(np.sqrt(vh)+1e-8)
            tot_loss += loss; nb += 1
        acc_s, _ = accuracy(p, Xs_va, Ys_va)
        acc_r, pred_r = accuracy(p, Xr_va, Yr_va)
        digit_mask = Yr_va < 8
        real_digit_acc = float((pred_r[digit_mask] == Yr_va[digit_mask]).mean()) if digit_mask.any() else 0.0
        score = 0.5 * real_digit_acc + 0.5 * acc_s
        if score > best["acc"]:
            best["acc"] = score; best["epoch"] = ep+1
            best["p"] = {k: v.copy() for k, v in p.items()}
        print(f"[{phase}] epoch {ep+1} loss {tot_loss/nb:.4f} syn_val {acc_s:.3f} real_val({VAL_PAGE}) {acc_r:.3f} t={time.time()-t0:.0f}s", flush=True)

p = best["p"]
print("best epoch", best["epoch"], "score", best["acc"])
acc_s, _ = accuracy(p, Xs_va, Ys_va); acc_r, pred_r = accuracy(p, Xr_va, Yr_va)
conf = np.zeros((9, 9), int)
for t_, pr in zip(Yr_va, pred_r): conf[t_, pr] += 1
np.savez(HERE / "cnn_weights.npz", **p)
json.dump({"syn_val_acc": acc_s, "real_val_acc": acc_r, "val_page": VAL_PAGE, "best_epoch": best["epoch"],
           "confusion_real_val": conf.tolist(), "train_sec": time.time()-t0},
          open(HERE / "train_metrics.json", "w"), indent=1)
print("confusion (rows=true 0-8):\n", conf)
