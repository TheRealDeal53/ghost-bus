"""Learned residual forecaster (TensorFlow/Keras -> ONNX).

Target: actual_arrival - kalman_eta for each (trip, stop, t0) sample produced by
evaluate.py. Features (predict.Predictor.features): scheduled horizon, current
lateness and its trend, speed, time of day, lateness uncertainty, camera
incidents ahead, distance to stop. Split by time (train on earlier snapshots,
test on later ones) so there is no leakage between neighbouring samples of the
same trip. The trained model is exported to ONNX and served with onnxruntime.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from . import DATA

MODEL_DIR = DATA / "models"
CLIP_S = 600.0


def load_samples(prefix: str):
    df = pd.read_pickle(prefix + ".pkl")
    X = np.load(prefix + "_X.npy")
    base = (df.ours - df.model_s).to_numpy()  # Kalman ETA without any model correction
    y = (df.actual.to_numpy() - base).clip(-CLIP_S, CLIP_S).astype(np.float32)
    return df, X, y, base


def build_model(n_features: int):
    import tensorflow as tf

    inp = tf.keras.Input((n_features,), name="features")
    x = tf.keras.layers.Dense(64, activation="relu")(inp)
    x = tf.keras.layers.Dropout(0.1)(x)
    x = tf.keras.layers.Dense(64, activation="relu")(x)
    out = tf.keras.layers.Dense(1, name="correction_s")(x)
    m = tf.keras.Model(inp, out)
    m.compile(optimizer=tf.keras.optimizers.Adam(1e-3), loss=tf.keras.losses.Huber(delta=60.0), metrics=["mae"])
    return m


def train(prefix: str, out_dir: Path = MODEL_DIR, train_frac: float = 0.7, epochs: int = 40) -> dict:
    import tensorflow as tf

    tf.random.set_seed(0)
    df, X, y, base = load_samples(prefix)
    # Time-of-day effects can't be learned from less than a couple of days of data:
    # with a short archive, train and test cover different hours and the model
    # extrapolates. Mask those features (columns 4, 5) until the archive is long enough.
    span_days = float(df.t0.max() - df.t0.min()) / 86400
    feature_mask = np.ones(X.shape[1], np.float32)
    if span_days < 2:
        feature_mask[[4, 5]] = 0.0
    X = X * feature_mask
    cut = df.t0.quantile(train_frac)
    tr, te = (df.t0 <= cut).to_numpy(), (df.t0 > cut).to_numpy()
    # Features are pre-scaled to ~unit range, so floor the spread at 0.1: a feature
    # that is (nearly) constant in the training window (time of day early in an
    # archive, incidents before camera warm-up) must not be blown up at test time.
    mu, sd = X[tr].mean(0), np.maximum(X[tr].std(0), 0.1)
    norm = lambda a: np.clip((a - mu) / sd, -5, 5).astype(np.float32)
    m = build_model(X.shape[1])
    cb = [tf.keras.callbacks.EarlyStopping(patience=5, restore_best_weights=True)]
    m.fit(norm(X[tr]), y[tr], validation_split=0.15, epochs=epochs, batch_size=512, verbose=0, callbacks=cb)
    pred = CLIP_S * np.tanh(m.predict(norm(X[te]), verbose=0).reshape(-1) / CLIP_S)
    act = df.actual.to_numpy()[te]
    err = lambda e: float(np.abs(e).mean())
    res = {
        "archive_days": round(span_days, 3), "masked_features": [int(i) for i in np.nonzero(feature_mask == 0)[0]],
        "train_samples": int(tr.sum()), "test_samples": int(te.sum()),
        "test_mae_official_s": err(df.official.to_numpy()[te] - act),
        "test_mae_kalman_s": err(base[te] - act),
        "test_mae_kalman_plus_model_s": err(base[te] + pred - act),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    # Fold normalisation into the exported graph so the ONNX model takes raw features.
    inp = tf.keras.Input((X.shape[1],), name="features")
    ops = tf.keras.ops
    mu32, sd32 = mu.astype(np.float32), sd.astype(np.float32)
    z = tf.keras.layers.Lambda(lambda x: ops.clip((x * feature_mask - mu32) / sd32, -5.0, 5.0), name="normalise")(inp)
    out = tf.keras.layers.Lambda(lambda y: CLIP_S * ops.tanh(y / CLIP_S), name="bound")(m(z))  # bounded correction
    full = tf.keras.Model(inp, out)
    full.save(out_dir / "residual.keras")
    try:
        import tf2onnx

        spec = (tf.TensorSpec((None, X.shape[1]), tf.float32, name="features"),)
        tf2onnx.convert.from_keras(full, input_signature=spec, opset=17, output_path=str(out_dir / "residual.onnx"))
        res["onnx"] = str((out_dir / "residual.onnx").relative_to(DATA))
    except Exception as e:  # the Keras model still works without ONNX
        res["onnx_error"] = repr(e)[:200]
    (out_dir / "residual_metrics.json").write_text(json.dumps(res, indent=1))
    return res


def load_residual(path: str | Path):
    """Callable(features[n, k]) -> correction seconds; ONNX via onnxruntime if possible."""
    path = Path(path)
    if path.suffix == ".onnx":
        import onnxruntime as ort

        sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        name = sess.get_inputs()[0].name
        return lambda X: np.clip(sess.run(None, {name: np.asarray(X, np.float32)})[0].reshape(-1), -CLIP_S, CLIP_S)
    import tensorflow as tf

    m = tf.keras.models.load_model(path, safe_mode=False)  # our own Lambda layers
    return lambda X: np.clip(m(np.asarray(X, np.float32), training=False).numpy().reshape(-1), -CLIP_S, CLIP_S)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--samples", default=str(DATA / "eval" / "samples"))
    ap.add_argument("--epochs", type=int, default=40)
    a = ap.parse_args(argv)
    print(json.dumps(train(a.samples, epochs=a.epochs), indent=1))


if __name__ == "__main__":
    main()
