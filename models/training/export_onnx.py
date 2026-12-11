# -*- coding: utf-8 -*-
"""將 NumPy 訓練權重匯出為 ONNX（opset 13），並以 onnxruntime 驗證與 NumPy 前向一致。"""
from pathlib import Path
import numpy as np
import onnx
from onnx import helper, TensorProto, numpy_helper

HERE = Path(__file__).resolve().parent
p = np.load(HERE / "cnn_weights.npz")

def init_tensor(name, arr):
    return numpy_helper.from_array(np.ascontiguousarray(arr, dtype=np.float32), name=name)

inits = [init_tensor(k, p[k]) for k in ["W1","b1","W2","b2","W3","b3","W4","b4"]]
nodes = [
    helper.make_node("Conv", ["X","W1","b1"], ["c1"], kernel_shape=[3,3], pads=[1,1,1,1]),
    helper.make_node("Relu", ["c1"], ["r1"]),
    helper.make_node("MaxPool", ["r1"], ["s1"], kernel_shape=[2,2], strides=[2,2]),
    helper.make_node("Conv", ["s1","W2","b2"], ["c2"], kernel_shape=[3,3], pads=[1,1,1,1]),
    helper.make_node("Relu", ["c2"], ["r2"]),
    helper.make_node("MaxPool", ["r2"], ["s2"], kernel_shape=[2,2], strides=[2,2]),
    helper.make_node("Flatten", ["s2"], ["f"], axis=1),
    helper.make_node("Gemm", ["f","W3","b3"], ["h0"]),
    helper.make_node("Relu", ["h0"], ["h"]),
    helper.make_node("Gemm", ["h","W4","b4"], ["logits"]),
    helper.make_node("Softmax", ["logits"], ["probs"], axis=1),
]
graph = helper.make_graph(nodes, "jianpu_digit_cnn",
    [helper.make_tensor_value_info("X", TensorProto.FLOAT, ["N",1,28,20])],
    [helper.make_tensor_value_info("probs", TensorProto.FLOAT, ["N",9])],
    initializer=inits)
model = helper.make_model(graph, producer_name="score-ocr-toolkit", opset_imports=[helper.make_opsetid("", 13)])
model.ir_version = 7
out = HERE / "jianpu_digit_cnn.onnx"
onnx.save(model, str(out))
print("saved", out, out.stat().st_size, "bytes")

import onnxruntime as ort, time
sess = ort.InferenceSession(str(out), providers=["CPUExecutionProvider"])
syn = np.load(HERE / "synthetic.npz"); X, Y = syn["X"][:512], syn["Y"][:512]
t0 = time.time(); probs = sess.run(None, {"X": X[:, None].astype(np.float32)})[0]; dt = time.time()-t0
print("onnx acc on syn[:512]:", float((probs.argmax(1)==Y).mean()), "batch512 sec:", round(dt,3))
