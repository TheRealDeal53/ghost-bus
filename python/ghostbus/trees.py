"""Run an exported XGBoost model with numpy alone, so the site needs neither XGBoost nor SciPy (42 MB to download at the least).

Same rule as XGBoost: go left when x < threshold, missing values follow the learned
default. Parity with XGBoost is asserted at export time and in the tests."""
from __future__ import annotations

import json

import numpy as np


def flatten(booster) -> dict:
    d = json.loads(bytes(booster.save_raw("json")))["learner"]
    base = d["learner_model_param"]["base_score"]
    trees = d["gradient_booster"]["model"]["trees"]
    n = [len(t["left_children"]) for t in trees]
    off = np.cumsum([0] + n[:-1])
    L = np.concatenate([np.where(np.array(t["left_children"]) < 0, -1, np.array(t["left_children"]) + o) for t, o in zip(trees, off)])
    R = np.concatenate([np.where(np.array(t["right_children"]) < 0, -1, np.array(t["right_children"]) + o) for t, o in zip(trees, off)])
    return {"left": L.astype(np.int32), "right": R.astype(np.int32), "root": off.astype(np.int32),
            "feat": np.concatenate([t["split_indices"] for t in trees]).astype(np.int16),
            "cond": np.concatenate([t["split_conditions"] for t in trees]).astype(np.float32),  # leaf value at leaves
            "dleft": np.concatenate([t["default_left"] for t in trees]).astype(bool),
            "base": np.float64(json.loads(base)[0] if base.startswith("[") else base)}


def predict(m: dict, X: np.ndarray) -> np.ndarray:
    X = np.asarray(X, np.float32)
    node = np.repeat(m["root"][None, :], len(X), axis=0)
    rows = np.arange(len(X))[:, None]
    while True:
        l = m["left"][node]
        live = l >= 0
        if not live.any():
            break
        x = X[rows, m["feat"][node]]
        go = np.where(np.isnan(x), m["dleft"][node], x < m["cond"][node])
        node = np.where(live, np.where(go, l, m["right"][node]), node)
    return m["base"] + m["cond"][node].sum(axis=1, dtype=np.float64)
