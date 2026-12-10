"""评估用：比较两张预览图的内部结构，输出边缘 F1。用 FreeCAD 自带的 Python 运行（带 numpy、Pillow、scipy）。

    /Applications/FreeCAD.app/Contents/Resources/bin/python scripts/eval_image_score.py <参考图> <模型预览图>

为什么需要它：参考图是涡扇这类"机匣包着内部结构"的模型时，外轮廓就是一个矩形，剪影 IoU 只能检查长径比，
看不出风扇叶片、轴、锥体有没有建对。这里改比两张图里的明暗边缘。

适用前提：两张图要出自同一个渲染器、同样的取景（按内容铺满画面、留 5% 边距、正交），
也就是参考图本身是 CAD 预览图。参考图是手绘线稿或照片时，边缘风格不同，这个分数没有意义，不要用。

边缘 F1 = 精确率和召回率的调和平均，两边各允许 TOLERANCE_PX 的位置偏差：
召回率 = 参考图的边缘里，模型图在容差内也有边缘的比例；精确率 = 模型图的边缘里，参考图在容差内也有边缘的比例。
只用于同一批试验里的相对比较，绝对值受网格剖分密度影响。
"""

from __future__ import annotations

import json
import sys

import numpy as np
from PIL import Image
from scipy import ndimage

TOLERANCE_PX = 6  # 640 px 的图上约 1%
EDGE_THRESHOLD = 15.0  # 灰度（0 到 255）上的阶跃高度；背景到模型约 60 以上，相邻面片之间的明暗差一般在 10 到 40


def edges(path: str) -> np.ndarray:
    gray = np.asarray(Image.open(path).convert("L"), dtype=float)
    # Sobel 对高度为 h 的阶跃输出 4h，除以 4 还原成灰度差
    magnitude = np.hypot(ndimage.sobel(gray, axis=1), ndimage.sobel(gray, axis=0)) / 4.0
    return magnitude > EDGE_THRESHOLD


def score(ref_path: str, model_path: str) -> dict[str, float]:
    ref, model = edges(ref_path), edges(model_path)
    if ref.shape != model.shape:
        raise ValueError(f"两张图尺寸不同：{ref.shape} 和 {model.shape}")
    if not ref.any() or not model.any():
        return {"edge_f1": 0.0, "precision": 0.0, "recall": 0.0}
    near_ref = ndimage.binary_dilation(ref, iterations=TOLERANCE_PX)
    near_model = ndimage.binary_dilation(model, iterations=TOLERANCE_PX)
    precision = float((model & near_ref).sum() / model.sum())
    recall = float((ref & near_model).sum() / ref.sum())
    f1 = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)
    return {"edge_f1": round(f1, 3), "precision": round(precision, 3), "recall": round(recall, 3)}


if __name__ == "__main__":
    print(json.dumps(score(sys.argv[1], sys.argv[2])))
