# -*- coding: utf-8 -*-
"""技能-部件分配：多标签分类模型（article §5.4「数据驱动」过渡路径）。

定位：
  · 这是一个**建议层**（advisory），与 `classify_item`（判定层）并行。模型给每个桶
    一个独立概率（one-vs-rest 逻辑回归 → 天然多标签：一件玻璃门可同属 glass+hardware）。
  · **不自动接管判定**。判定权仍在 dispatch 的规则引擎；模型只提供概率、建议标签与
    「该不该信」的信号（置信/弃权），由调用方决定是否采纳（漏成本 > UI 多一行）。
  · **数据量守卫**：`train()` 在标注不足（< MIN_TRAIN_ROWS 或某标签正样本太少）时返回
    None，调用方据此回退规则引擎——绝不会「没数据也硬给一个模型答案」。

为什么自己实现而不引 sklearn：
  环境没有 sklearn，且本项目不希望为一个小模型引入重依赖。用 numpy + scipy
  (L-BFGS) 做 one-vs-rest 逻辑回归，几百到几千行标注秒级训练，足够。

特征（与规则引擎同源信号，保证可解释）：
  · 名称/材质 字符 n-gram（中文无需分词）、spec 去数字后的 n-gram；
  · spec 形态多热（复用 dispatch._SPEC_RULES 命中哪个桶）；
  · 材质类别多热（复用 _MATERIAL_RULES 判金属牌号 + 关键词判木/玻/石/布）；
  · make_type / 有无工序；几何薄厚（复用 evidence.geometry_hint）。

标签：多热向量，标签空间 = dispatch._KIND_ORDER（含 other）。

线程安全：模型对象训练后只读，predict 无共享可变状态。
"""

import json
import math

import numpy as np

# scipy 只在**训练**（_fit_ovr 的 L-BFGS-B）里用得到，只有 train() 会走到。
# 服务器侧的接口只调 save_labels/load_labels（纯 JSONL 落盘），顶层裸导入会让
# 「复核弹窗保存标签」因为目标机没装 scipy 直接 ImportError → 放进 _fit_ovr 里导。

from business_logic.biz_skill_dispatch import (
    _KIND_ORDER, _MATERIAL_RULES, _SPEC_RULES, _field,
)
from business_logic.biz_skill_evidence import geometry_hint

# 标签空间（件级桶，含 other）= dispatch 声明顺序
LABELS = list(_KIND_ORDER)

# ---- 数据量守卫（宁可不推，也不误推）----
MIN_TRAIN_ROWS = 30      # 少于这么多标注行不训练
MIN_POSITIVE = 2         # 每个标签至少要有这么多正样本，否则该标签不学（会全预测负）
MAX_FEATURES = 4000      # 词表上限，防过拟合/内存
NGRAM = (2, 3)           # 字符 n-gram（中文友好）
L2 = 1.0                 # L2 正则

_MAT_CLASSES = ("metal", "wood", "glass", "stone", "fabric", "other")


def _norm_text(item):
    """取一行里的名称/材质/spec 文本。"""
    name = _field(item, "name", "名称")
    mat = _field(item, "material", "material_name", "材质", "材料")
    spec = _field(item, "spec", "spec_note", "规格", "尺寸")
    return name, mat, spec


def _char_ngrams(text, ngram=NGRAM):
    s = "".join(ch for ch in str(text) if not ch.isspace())
    out = []
    for n in range(ngram[0], ngram[1] + 1):
        for i in range(len(s) - n + 1):
            out.append(s[i:i + n])
    return out


def _spec_tokens(spec):
    """spec 只取非数字片段（尺寸数字靠规则/几何特征，不让模型死记尺寸）。"""
    s = "".join(ch for ch in str(spec) if not ch.isdigit() and not ch.isspace())
    return _char_ngrams(s)


def _spec_kind_flags(spec):
    """spec 形态多热：命中 dispatch._SPEC_RULES 的哪些桶（复用同一事实来源）。"""
    flags = set()
    if spec:
        for kind, rx in _SPEC_RULES:
            if rx.search(spec):
                flags.add(kind)
    return flags


def _mat_class(mat, name):
    """材质类别（木/玻/石/布/金属/其它）。金属用 _MATERIAL_RULES 判牌号。"""
    blob = (mat or "") + " " + (name or "")
    if mat:
        for kind, rx in _MATERIAL_RULES:
            if rx.match(str(mat).strip()):
                if kind == "metal":
                    return "metal"
    for w, cls in (("玻璃", "glass"), ("钢化", "glass"), ("岩板", "stone"),
                   ("石英石", "stone"), ("大理石", "stone"), ("花岗岩", "stone"),
                   ("海绵", "fabric"), ("皮革", "fabric"), ("真皮", "fabric"),
                   ("面料", "fabric"), ("软包", "fabric"), ("绒布", "fabric"),
                   ("刨花板", "wood"), ("颗粒板", "wood"), ("多层板", "wood"),
                   ("密度板", "wood"), ("实木", "wood"), ("中纤板", "wood"),
                   ("胶合板", "wood"), ("亚克力", "wood")):
        if w in blob:
            return cls
    if mat and str(mat).strip():
        return "other"
    return "other"


class Vectorizer:
    """字符 n-gram 词表（按文档频次取 top-K）+ 稠密特征拼接。"""

    def __init__(self, max_features=MAX_FEATURES):
        self.max_features = max_features
        self.vocab = {}        # token -> index
        self.n_dense = 0

    def _raw_tokens(self, item):
        name, mat, spec = _norm_text(item)
        toks = _char_ngrams(name) + _char_ngrams(mat) + _spec_tokens(spec)
        return toks

    def fit(self, items):
        df = {}
        for it in items:
            for t in set(self._raw_tokens(it)):
                df[t] = df.get(t, 0) + 1
        keep = sorted(df.items(), key=lambda kv: (-kv[1], kv[0]))[: self.max_features]
        self.vocab = {t: i for i, (t, _) in enumerate(keep)}
        self.n_dense = len(self.vocab) + len(_MAT_CLASSES) + len(LABELS) + 4
        return self

    def transform(self, item):
        name, mat, spec = _norm_text(item)
        D = self.n_dense
        x = np.zeros(D, dtype=np.float64)
        # ① n-gram
        cnt = {}
        for t in self._raw_tokens(item):
            idx = self.vocab.get(t)
            if idx is not None:
                cnt[idx] = cnt.get(idx, 0) + 1
        for idx, c in cnt.items():
            x[idx] = 1.0 + math.log(c)     # 次线性 tf
        base = len(self.vocab)
        # ② 材质类别 one-hot
        mc = _mat_class(mat, name)
        if mc in _MAT_CLASSES:
            x[base + _MAT_CLASSES.index(mc)] = 1.0
        base += len(_MAT_CLASSES)
        # ③ spec 形态多热
        for kind in _spec_kind_flags(spec):
            if kind in LABELS:
                x[base + LABELS.index(kind)] = 1.0
        base += len(LABELS)
        # ④ make_type / 工序
        if _field(item, "make_type", "自制/外购") == "外购":
            x[base] = 1.0
        if _field(item, "processes", "procs", "工序"):
            x[base + 1] = 1.0
        # ⑤ 几何薄厚
        g = geometry_hint(item)
        th = g["thickness"]
        if th is not None:
            if th <= 3.0:
                x[base + 2] = 1.0        # thin
            elif th >= 15.0:
                x[base + 3] = 1.0        # board
        return x


def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def _fit_ovr(X, y, l2=L2):
    """单个标签的 one-vs-rest 逻辑回归（L-BFGS + L2 + 类别平衡权重）。"""
    from scipy.optimize import minimize     # 仅训练需要；见模块头的说明
    N, D = X.shape
    A = np.hstack([X, np.ones((N, 1))])       # 末列为 bias
    pos = float(y.sum())
    neg = float(N - pos)
    # 类别平衡：正样本给更高样本权重，避免稀有标签被淹没
    w_pos = (N / (2.0 * pos)) if pos > 0 else 1.0
    w_neg = (N / (2.0 * neg)) if neg > 0 else 1.0
    sw = np.where(y > 0, w_pos, w_neg)
    sw_sum = sw.sum()

    def nll(w):
        p = _sigmoid(A @ w)
        eps = 1e-12
        loss = -np.sum(sw * (y * np.log(p + eps) + (1 - y) * np.log(1 - p + eps))) / sw_sum
        reg = 0.5 * l2 * float(np.sum(w[:-1] ** 2))
        return loss + reg

    def grad(w):
        p = _sigmoid(A @ w)
        g = A.T @ (sw * (p - y)) / sw_sum
        g[:-1] += l2 * w[:-1]
        return g

    res = minimize(nll, np.zeros(D + 1), jac=grad, method="L-BFGS-B",
                   options={"maxiter": 200})
    return res.x


class MultiLabelModel:
    """训练后的多标签模型（每个标签独立 sigmoid → 支持一件多标签）。"""

    def __init__(self, labels, vectorizer, weights, trained):
        self.labels = labels
        self.vectorizer = vectorizer
        self.W = weights              # dict[label] -> np.array(D+1)
        self.trained = trained        # set[label] 真正学到的标签

    @property
    def usable(self):
        return bool(self.trained)

    def predict_proba(self, item):
        """→ {label: prob}（只含训练过的标签）。"""
        x = self.vectorizer.transform(item)
        A = np.hstack([x, [1.0]])
        out = {}
        for lab in self.labels:
            if lab in self.trained:
                out[lab] = float(_sigmoid(A @ self.W[lab]))
        return out

    def predict(self, item, thresh=0.5):
        """→ 标签列表（每个标签独立过阈，天然多标签）。"""
        return [lab for lab, p in self.predict_proba(item).items() if p >= thresh]

    def top1(self, item):
        """→ (标签, 概率)，无有效标签返回 (None, 0.0)。"""
        pr = self.predict_proba(item)
        if not pr:
            return (None, 0.0)
        lab = max(pr, key=pr.get)
        return (lab, pr[lab])


def _multi_hot(label_sets, labels):
    N = len(label_sets)
    L = len(labels)
    Y = np.zeros((N, L), dtype=np.float64)
    for i, ls in enumerate(label_sets):
        for lab in (ls or []):
            if lab in labels:
                Y[i, labels.index(lab)] = 1.0
    return Y


def train(items, label_sets, min_rows=MIN_TRAIN_ROWS, min_pos=MIN_POSITIVE):
    """训练多标签模型。返回 MultiLabelModel；数据不足/无有效标签返回 None。

    items: [row dict, ...]；label_sets: 与之等长的 [ [标签,...], ... ]（多标签）。
    """
    items = [it for it in (items or []) if isinstance(it, dict)]
    if len(items) != len(label_sets or []):
        return None
    if len(items) < min_rows:
        return None                      # 数据量守卫：宁可不训
    vec = Vectorizer().fit(items)
    X = np.vstack([vec.transform(it) for it in items])
    Y = _multi_hot(label_sets, LABELS)
    weights, trained = {}, set()
    for li, lab in enumerate(LABELS):
        y = Y[:, li]
        pos = float(y.sum())
        if pos < min_pos or pos >= len(y):     # 正样本太少 / 全正 → 该标签学不了
            continue
        weights[lab] = _fit_ovr(X, y)
        trained.add(lab)
    if not trained:
        return None                      # 一个标签都没学到 → 无意义模型
    return MultiLabelModel(LABELS, vec, weights, trained)


def evaluate(model, items, label_sets, thresh=0.5):
    """评估：每标签 P/R/F1 + micro/macro F1。返回指标字典。"""
    per = {lab: {"tp": 0, "fp": 0, "fn": 0} for lab in LABELS}
    tp = fp = fn = 0
    for it, gold in zip(items, label_sets):
        gold_set = set(g for g in (gold or []) if g in LABELS)
        pred_set = set(model.predict(it, thresh))
        for lab in LABELS:
            g, p = lab in gold_set, lab in pred_set
            if p and g:
                per[lab]["tp"] += 1
            elif p and not g:
                per[lab]["fp"] += 1
            elif g and not p:
                per[lab]["fn"] += 1
        tp += len(pred_set & gold_set)
        fp += len(pred_set - gold_set)
        fn += len(gold_set - pred_set)

    def _prf(c):
        # ★ 2026-11-23（审查修复）口径来源：多标签逐标签 P = tp/(tp+fp)、
        #   R = tp/(tp+fn)、F1 = 2PR/(P+R)（与本函数下面 micro_ 那两行同一口径）。
        #   原实现写的是 `c["tp"] / c["tp"] + c["fp"]`：除法先算 tp/tp，再加 fp ——
        #     · tp>0 → precision = 1+fp（会出现 2.0、3.0 这种「概率」，F1/macro_f1 全跟着错）；
        #     · tp=0 且 fp>0 或 fn>0 → 0/0 → ZeroDivisionError（守卫只判了 tp+fp≠0，
        #       而「某标签有真实标注却一次没预测中」恰好是 tp=0、fn>0 的常见情形）。
        #   micro_f1 原本写法正确 → 同一份报告里 micro 与 per_label/macro 互相矛盾。
        _tp, _fp, _fn = c["tp"], c["fp"], c["fn"]
        pr = _tp / (_tp + _fp) if (_tp + _fp) else 0.0
        rc = _tp / (_tp + _fn) if (_tp + _fn) else 0.0
        f1 = 2 * pr * rc / (pr + rc) if (pr + rc) else 0.0
        return pr, rc, f1

    out = {"per_label": {}, "micro_f1": 0.0, "macro_f1": 0.0, "n": len(items)}
    f1s = []
    for lab in LABELS:
        pr, rc, f1 = _prf(per[lab])
        out["per_label"][lab] = {"precision": round(pr, 3), "recall": round(rc, 3),
                                 "f1": round(f1, 3), "support": per[lab]["tp"] + per[lab]["fn"]}
        if per[lab]["tp"] + per[lab]["fn"] > 0:
            f1s.append(f1)
    micro_p = tp / (tp + fp) if (tp + fp) else 0.0
    micro_r = tp / (tp + fn) if (tp + fn) else 0.0
    out["micro_f1"] = round(2 * micro_p * micro_r / (micro_p + micro_r), 3) if (micro_p + micro_r) else 0.0
    out["macro_f1"] = round(sum(f1s) / len(f1s), 3) if f1s else 0.0
    return out


# ============ 标注数据 I/O（主动学习闭环）============

def load_labels(path):
    """读标注 JSONL → (items, label_sets)。

    每行：{"name","spec","material","make_type","labels":["panel",...]}。
    也容忍只有 "suggested"（规则伪标签，用于 bootstrap 冷启动阶段）。
    """
    items, labels = [], []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:                        # noqa: BLE001
                continue
            labs = d.get("labels")
            if not labs:
                sug = d.get("suggested")
                labs = [sug] if sug else []
            labs = [str(x) for x in labs if str(x) in LABELS]
            items.append({"name": d.get("name", ""), "spec": d.get("spec", ""),
                          "material": d.get("material", ""),
                          "make_type": d.get("make_type", "")})
            labels.append(labs)
    return items, labels


def save_labels(path, records):
    """写标注 JSONL（records: [{item, labels}] 或 review_candidates 行）。"""
    with open(path, "a", encoding="utf-8") as f:
        for r in records or []:
            it = r.get("item") if isinstance(r, dict) and "item" in r else r
            labs = r.get("labels") if isinstance(r, dict) else None
            if not labs:
                labs = [r.get("suggested")] if isinstance(r, dict) and r.get("suggested") else []
            labs = [str(x) for x in (labs or []) if str(x) in LABELS]
            name, mat, spec = _norm_text(it)
            f.write(json.dumps({"name": name, "spec": spec, "material": mat,
                                "make_type": _field(it, "make_type", "自制/外购"),
                                "labels": labs}, ensure_ascii=False) + "\n")
