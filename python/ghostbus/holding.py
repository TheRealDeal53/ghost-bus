"""Bus-bunching simulation and a learned holding policy (JAX).

Simulator: M buses on a loop route of N stops (time-stepped, dt = 5 s).
Riders arrive at each stop as a Poisson process; dwell = dead time + boarding
time per rider. Link travel times are lognormal. A bus that falls behind finds
more riders waiting, dwells longer and falls further behind; its follower finds
fewer and catches up: the bunching instability. Everything is vectorised and
jit-compiled; episodes are vmapped.

Control: at every stop the departing bus may be held for h in [0, H_MAX].
  none      - never hold
  headway   - classic rule: hold until the forward headway reaches 0.8 x target
  learned   - small MLP policy on (forward headway, backward headway, load)
              trained with evolution strategies (gradient-free RL, Salimans et
              al. 2017) to minimise rider wait time with a holding penalty

Route geometry/headway can be calibrated from a real King County route (GTFS).
Rider demand is an assumption (boarding counts are not published).
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from functools import partial

import jax
import jax.flatten_util
import jax.numpy as jnp
import numpy as np

from . import DATA


@dataclass(frozen=True)
class SimConfig:
    n_stops: int = 30
    n_buses: int = 8
    headway_s: float = 600.0          # scheduled headway
    link_s: float = 75.0              # mean travel time between stops
    link_cv: float = 0.25             # travel-time variability
    riders_per_hour: float = 30.0     # per stop
    board_s: float = 3.5              # seconds per boarding rider
    dead_s: float = 12.0              # door open/close
    hold_max_s: float = 120.0
    dt: float = 5.0
    hours: float = 3.0
    warmup_h: float = 0.75
    hold_penalty: float = 0.4         # reward weight on mean seconds held per stop

    @property
    def steps(self) -> int:
        return int(self.hours * 3600 / self.dt)


def policy_none(params, feat):
    return jnp.zeros(feat.shape[:-1])


def policy_headway(params, feat, cfg: SimConfig):
    fwd = (feat[..., 0] + 1.0) * cfg.headway_s
    return jnp.clip(0.8 * cfg.headway_s - fwd, 0.0, cfg.hold_max_s)


def init_mlp(key, sizes=(3, 16, 1)):
    params = []
    for a, b in zip(sizes[:-1], sizes[1:]):
        key, k = jax.random.split(key)
        params.append((jax.random.normal(k, (a, b)) * 0.3, jnp.zeros(b)))
    return params


def policy_mlp(params, feat, cfg: SimConfig):
    x = feat
    for i, (w, b) in enumerate(params):
        x = x @ w + b
        if i < len(params) - 1:
            x = jnp.tanh(x)
    return cfg.hold_max_s * jax.nn.sigmoid(x[..., 0] - 2.0)  # starts near "rarely hold"


def simulate(cfg: SimConfig, policy, params, key):
    """One episode. Returns dict of metrics (computed after warm-up)."""
    N, M, H = cfg.n_stops, cfg.n_buses, cfg.headway_s
    lam = cfg.riders_per_hour / 3600.0
    warm = cfg.warmup_h * 3600.0
    sig = jnp.sqrt(jnp.log(1 + cfg.link_cv**2))
    mu = jnp.log(cfg.link_s) - sig**2 / 2
    cycle = N * cfg.link_s
    k0, k1, key = jax.random.split(key, 3)
    # buses start evenly spaced in time around the loop, travelling
    pos0 = jnp.arange(M) * (N / M) + jax.random.uniform(k0, (M,), maxval=0.3)
    st = dict(
        pos=pos0, mode=jnp.zeros(M, jnp.int32), timer=jnp.zeros(M),
        link=jnp.exp(mu + sig * jax.random.normal(k1, (M,))), stop=jnp.zeros(M, jnp.int32),
        wait=jnp.full(N, lam * H), last_dep=jnp.full(N, -H), load=jnp.zeros(M),
        hsum=0.0, hsq=0.0, hn=0.0, bunched=0.0, held=0.0, holds=0.0, key=key,
    )

    def step(st, t):
        key, kp, kl = jax.random.split(st["key"], 3)
        wait = st["wait"] + jax.random.poisson(kp, lam * cfg.dt, (N,)).astype(jnp.float32)
        # --- travelling buses advance; detect arrival at the next stop
        travelling = st["mode"] == 0
        new_pos = jnp.where(travelling, st["pos"] + cfg.dt / st["link"], st["pos"])
        arrived = travelling & (jnp.floor(new_pos) > jnp.floor(st["pos"]))
        stop_idx = jnp.where(arrived, jnp.floor(new_pos).astype(jnp.int32) % N, st["stop"])
        new_pos = jnp.where(arrived, jnp.floor(new_pos), new_pos) % N
        boarders = jnp.where(arrived, wait[stop_idx], 0.0)
        # headway features for the holding decision
        fwd = t - st["last_dep"][stop_idx]
        gap = (new_pos[None, :] - new_pos[:, None]) % N  # gap[i,j]: how far j is ahead of i
        gap = jnp.where(jnp.eye(M, dtype=bool), N, gap)
        bwd_links = jnp.min(gap.T, axis=1)  # distance to the follower
        bwd = bwd_links * cfg.link_s
        feat = jnp.stack([fwd / H - 1.0, bwd / H - 1.0, boarders / (lam * H) - 1.0], axis=-1)
        hold = jnp.where(arrived, policy(params, feat), 0.0)
        dwell = cfg.dead_s + cfg.board_s * boarders
        wait = wait.at[stop_idx].set(jnp.where(arrived, 0.0, wait[stop_idx]))
        mode = jnp.where(arrived, 1, st["mode"])
        timer = jnp.where(arrived, dwell + hold, st["timer"] - jnp.where(st["mode"] == 1, cfg.dt, 0.0))
        # --- dwelling buses whose timer expired depart
        departs = (st["mode"] == 1) & (timer <= 0)
        h = t - st["last_dep"][stop_idx]
        counted = departs & (t > warm)
        last_dep = st["last_dep"].at[stop_idx].set(jnp.where(departs, t, st["last_dep"][stop_idx]))
        mode = jnp.where(departs, 0, mode)
        link = jnp.where(departs, jnp.exp(mu + sig * jax.random.normal(kl, (M,))), st["link"])
        new_pos = jnp.where(departs, new_pos + 1e-3, new_pos)
        measured = arrived & (t > warm)
        st = dict(
            pos=new_pos, mode=mode, timer=timer, link=link, stop=stop_idx, wait=wait, last_dep=last_dep,
            load=st["load"],
            hsum=st["hsum"] + jnp.sum(jnp.where(counted, h, 0.0)),
            hsq=st["hsq"] + jnp.sum(jnp.where(counted, h * h, 0.0)),
            hn=st["hn"] + jnp.sum(counted),
            bunched=st["bunched"] + jnp.sum(counted & (h < 0.5 * H)),
            held=st["held"] + jnp.sum(jnp.where(measured, hold, 0.0)),
            holds=st["holds"] + jnp.sum(measured),
            key=key,
        )
        return st, None

    ts = jnp.arange(cfg.steps) * cfg.dt
    st, _ = jax.lax.scan(step, st, ts)
    mean_h = st["hsum"] / jnp.maximum(st["hn"], 1)
    var_h = st["hsq"] / jnp.maximum(st["hn"], 1) - mean_h**2
    avg_wait = st["hsq"] / jnp.maximum(2 * st["hsum"], 1)  # E[h^2] / (2 E[h])
    hold_per_stop = st["held"] / jnp.maximum(st["holds"], 1)
    return dict(
        avg_wait_s=avg_wait, headway_cv=jnp.sqrt(jnp.maximum(var_h, 0)) / mean_h, mean_headway_s=mean_h,
        bunched_frac=st["bunched"] / jnp.maximum(st["hn"], 1), hold_per_stop_s=hold_per_stop,
        reward=-(avg_wait + cfg.hold_penalty * hold_per_stop),
    )


def evaluate(cfg, policy, params, seeds) -> dict:
    run = jax.jit(jax.vmap(lambda k: simulate(cfg, policy, params, k)))
    out = run(jax.vmap(jax.random.PRNGKey)(jnp.asarray(seeds)))
    return {k: float(jnp.mean(v)) for k, v in out.items()}


def train_es(cfg: SimConfig, iters=120, pop=48, episodes=4, sigma=0.08, lr=0.03, seed=0, log=print):
    """OpenAI-style evolution strategies with antithetic sampling, rank-normalised returns,
    common random numbers across the population, and Adam (optax)."""
    import optax

    key = jax.random.PRNGKey(seed)
    params = init_mlp(key)
    flat, unravel = jax.flatten_util.ravel_pytree(params)
    opt = optax.adam(lr)
    opt_state = opt.init(flat)
    pol = partial(policy_mlp, cfg=cfg)

    @jax.jit
    def fitness(flat_params, keys):
        return jax.vmap(lambda k: simulate(cfg, pol, unravel(flat_params), k)["reward"])(keys).mean()

    batch_fit = jax.jit(jax.vmap(fitness, in_axes=(0, None)))
    history = []
    for it in range(iters):
        key, kn, ke = jax.random.split(key, 3)
        eps = jax.random.normal(kn, (pop // 2, flat.size))
        eps = jnp.concatenate([eps, -eps])
        keys = jax.random.split(ke, episodes)  # common random numbers
        f = batch_fit(flat + sigma * eps, keys)
        ranks = jnp.argsort(jnp.argsort(f)).astype(jnp.float32)
        w = ranks / (pop - 1) - 0.5
        grad = -(w @ eps) / (pop * sigma)  # optax minimises
        upd, opt_state = opt.update(grad, opt_state, flat)
        flat = optax.apply_updates(flat, upd)
        if it % 10 == 0 or it == iters - 1:
            cur = float(fitness(flat, keys))
            history.append((it, cur))
            log(f"  ES iter {it:3d}  reward {cur:8.1f}  (pop mean {float(f.mean()):8.1f})")
    return unravel(flat), history


def calibrate_from_gtfs(route_name: str) -> dict:
    """Stops, link time and peak headway for one direction of a real route."""
    from .gtfs_static import GTFS

    g = GTFS()
    ids = [r for r, n in g.route_name.items() if str(n).lower() == route_name.lower()]
    t = g.trips[g.trips.route_id.isin(ids) & (g.trips.direction_id == "0")]
    t = t[t.index.isin(g.trip_rows.keys())]
    starts = np.sort([g.trip_start[i] for i in t.index])
    peak = starts[(starts >= 7 * 3600) & (starts <= 9 * 3600)]
    headway = float(np.median(np.diff(np.unique(peak)))) if len(peak) > 2 else 900.0
    lens = [(g.trip_rows[i][1] - g.trip_rows[i][0], g.trip_end[i] - g.trip_start[i]) for i in t.index[:50]]
    n_stops, runtime = (int(np.median([a for a, _ in lens])), float(np.median([b for _, b in lens])))
    cycle = 2 * runtime  # out and back
    return {"route": route_name, "n_stops": 2 * n_stops, "link_s": cycle / (2 * n_stops), "headway_s": headway,
            "n_buses": max(3, int(round(cycle / headway)))}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--route", default=None, help="calibrate geometry/headway from this KCM route (e.g. 7)")
    ap.add_argument("--iters", type=int, default=120)
    ap.add_argument("--eval-episodes", type=int, default=200)
    a = ap.parse_args(argv)
    kw = {}
    if a.route:
        cal = calibrate_from_gtfs(a.route)
        print("calibration:", cal)
        kw = {k: v for k, v in cal.items() if k != "route"}
    cfg = SimConfig(**kw)
    test_seeds = np.arange(10_000, 10_000 + a.eval_episodes)  # disjoint from training keys
    res = {"config": asdict(cfg)}
    res["none"] = evaluate(cfg, policy_none, None, test_seeds)
    res["headway_rule"] = evaluate(cfg, partial(policy_headway, cfg=cfg), None, test_seeds)
    print("no holding   :", res["none"])
    print("headway rule :", res["headway_rule"])
    params, hist = train_es(cfg, iters=a.iters)
    res["learned"] = evaluate(cfg, partial(policy_mlp, cfg=cfg), params, test_seeds)
    print("learned (ES) :", res["learned"])
    b0, b1 = res["none"]["bunched_frac"], res["learned"]["bunched_frac"]
    res["bunching_reduction_vs_none_pct"] = round(100 * (1 - b1 / b0), 1) if b0 > 0 else None
    res["wait_reduction_vs_none_pct"] = round(100 * (1 - res["learned"]["avg_wait_s"] / res["none"]["avg_wait_s"]), 1)
    res["training_curve"] = hist
    out = DATA / "models"
    out.mkdir(parents=True, exist_ok=True)
    (out / "holding_results.json").write_text(json.dumps(res, indent=1, default=float))
    np.save(out / "holding_policy.npy", np.asarray(jax.flatten_util.ravel_pytree(params)[0]))
    print(json.dumps({k: res[k] for k in ("bunching_reduction_vs_none_pct", "wait_reduction_vs_none_pct")}))


if __name__ == "__main__":
    import jax.flatten_util  # noqa: F401

    main()
