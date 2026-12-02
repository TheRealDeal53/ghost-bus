"""Traffic-camera incident detection.

Detector: torchvision Faster R-CNN (MobileNetV3-FPN, COCO weights) on the
anonymised snapshots. Per camera we track *stationary* vehicles across
snapshots: a detection continues a track only if it overlaps the previous box
(IoU >= 0.6) **and** looks like the same vehicle (HSV histogram correlation),
so different cars stopping in the same queue slot at a red light don't chain.

Incidents
  stalled_vehicle   same vehicle stationary >= 3 snapshots (>= 4 min) outside
                    learned parking zones (places where vehicles sit > 45 min)
  blocked_bus_lane  a stalled vehicle inside a configured bus-lane polygon
                    (config/bus_lanes.json, per camera)
  congestion        vehicle count far above the camera's own robust baseline
Evidence images are saved with people blurred as well (faces/plates were
blurred at capture).
"""
from __future__ import annotations

import argparse
import json
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import DATA, ROOT
from .cameras import CAM_DIR, blur_regions
from .store import Store

VEHICLE_CLASSES = {3: "car", 4: "motorcycle", 6: "bus", 8: "truck"}
PERSON = 1
MIN_SCORE = 0.55
STALL_MIN_HITS = 3
STALL_MIN_S = 240
PARKED_S = 45 * 60
TRACK_MISS_S = 300
GRID_W, GRID_H = 32, 18
WARMUP_SNAPSHOTS = 25      # ~50 min at 2-min capture: learn lanes/parking first
MIN_LANE_SCORE = 0.6
_SNAP = re.compile(r"(CMR-\d+)_(\d+)\.jpg$")


class Detector:
    def __init__(self, device: str | None = None):
        import torch
        import torchvision

        self.torch = torch
        if device is None:
            device = "mps" if torch.backends.mps.is_available() else "cpu"
        self.device = device
        w = torchvision.models.detection.FasterRCNN_MobileNet_V3_Large_FPN_Weights.DEFAULT
        self.model = torchvision.models.detection.fasterrcnn_mobilenet_v3_large_fpn(weights=w).eval().to(device)

    def __call__(self, img_bgr: np.ndarray) -> list[dict]:
        t = self.torch.from_numpy(img_bgr[:, :, ::-1].copy()).permute(2, 0, 1).float().div(255).to(self.device)
        with self.torch.no_grad():
            out = self.model([t])[0]
        res = []
        for box, lab, sc in zip(out["boxes"].cpu().numpy(), out["labels"].cpu().numpy(), out["scores"].cpu().numpy()):
            if sc < MIN_SCORE:
                continue
            lab = int(lab)
            if lab in VEHICLE_CLASSES or lab == PERSON:
                res.append({"box": box.astype(float), "cls": VEHICLE_CLASSES.get(lab, "person"), "score": float(sc)})
        return res


def iou(a, b) -> float:
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def appearance(img, box) -> np.ndarray:
    import cv2

    x0, y0, x1, y1 = (int(v) for v in box)
    crop = img[max(0, y0):max(y0 + 1, y1), max(0, x0):max(x0 + 1, x1)]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    h = cv2.calcHist([hsv], [0, 1], None, [16, 8], [0, 180, 0, 256])
    return cv2.normalize(h, h).flatten()


def same_vehicle(h1, h2) -> bool:
    import cv2

    return cv2.compareHist(h1.astype(np.float32), h2.astype(np.float32), cv2.HISTCMP_CORREL) > 0.75


def point_in_poly(x, y, poly) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % n]
        if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / (y1 - y0 + 1e-12) + x0:
            inside = not inside
    return inside


@dataclass
class Track:
    box: np.ndarray
    cls: str
    hist: np.ndarray
    first: int
    last: int
    hits: int = 1
    reported: int | None = None  # incident row id


@dataclass
class CameraState:
    tracks: list[Track] = field(default_factory=list)
    parked: list[np.ndarray] = field(default_factory=list)  # boxes of long-stationary vehicles
    counts: deque = field(default_factory=lambda: deque(maxlen=60))
    congestion_id: int | None = None
    snapshots: int = 0
    first_ts: int = 0
    # traffic-lane prior: where vehicles pass through vs. where they sit
    transient: np.ndarray = field(default_factory=lambda: np.zeros((GRID_H, GRID_W)))
    dwell: np.ndarray = field(default_factory=lambda: np.zeros((GRID_H, GRID_W)))

    def cell(self, box, shape) -> tuple[int, int]:
        h, w = shape[:2]
        cx, cy = (box[0] + box[2]) / 2, box[3]
        return min(GRID_H - 1, max(0, int(cy / h * GRID_H))), min(GRID_W - 1, max(0, int(cx / w * GRID_W)))

    def lane_score(self, box, shape) -> float:
        r, c = self.cell(box, shape)
        tr = self.transient[max(0, r - 1):r + 2, max(0, c - 1):c + 2].sum()
        dw = self.dwell[max(0, r - 1):r + 2, max(0, c - 1):c + 2].sum()
        return float(tr / (tr + dw + 1.0)) if tr >= 5 else 0.0


class IncidentDetector:
    def __init__(self, store: Store, cams: dict, detector: Detector | None = None, evidence_dir: Path | None = None):
        self.store = store
        self.cams = cams
        self.det = detector or Detector()
        self.state: dict[str, CameraState] = defaultdict(CameraState)
        self.evidence = evidence_dir or (CAM_DIR / "evidence")
        self.evidence.mkdir(parents=True, exist_ok=True)
        lanes = ROOT / "config" / "bus_lanes.json"
        self.bus_lanes = json.loads(lanes.read_text()) if lanes.exists() else {}

    def _insert(self, cam_id, kind, t, conf, details) -> int:
        c = self.cams.get(cam_id, {})
        with self.store.conn() as db:
            cur = db.execute(
                "INSERT INTO incidents (camera_id, kind, lat, lon, start_ts, end_ts, confidence, routes, details) VALUES (?,?,?,?,?,?,?,?,?)",
                (cam_id, kind, c.get("lat"), c.get("lon"), t, t, conf, ",".join(c.get("routes", [])), json.dumps(details)))
            return int(cur.lastrowid)

    def _extend(self, inc_id: int, t: int) -> None:
        with self.store.conn() as db:
            db.execute("UPDATE incidents SET end_ts=? WHERE id=?", (t, inc_id))

    def _save_evidence(self, img, dets, cam_id, t, box) -> str:
        import cv2

        img = blur_regions(img.copy(), [(d["box"][0], d["box"][1], d["box"][2] - d["box"][0], d["box"][3] - d["box"][1])
                                        for d in dets if d["cls"] == "person"])
        x0, y0, x1, y1 = (int(v) for v in box)
        cv2.rectangle(img, (x0, y0), (x1, y1), (0, 0, 255), 3)
        p = self.evidence / f"{cam_id}_{t}.jpg"
        cv2.imwrite(str(p), img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return str(p.relative_to(DATA))

    def process(self, cam_id: str, t: int, img: np.ndarray) -> list[str]:
        st = self.state[cam_id]
        if st.snapshots == 0:
            st.first_ts = t
        st.snapshots += 1
        dets = self.det(img)
        vehicles = [d for d in dets if d["cls"] != "person"]
        events = []
        # --- congestion: robust z-score of vehicle count vs this camera's history
        n = len(vehicles)
        if len(st.counts) >= 10:
            med = float(np.median(st.counts))
            mad = float(np.median(np.abs(np.array(st.counts) - med))) * 1.4826 + 1.0
            z = (n - med) / mad
            if z > 3.0 and n >= 8:
                if st.congestion_id is None:
                    st.congestion_id = self._insert(cam_id, "congestion", t, min(1.0, z / 6), {"count": n, "median": med})
                    events.append("congestion")
                else:
                    self._extend(st.congestion_id, t)
            else:
                st.congestion_id = None
        st.counts.append(n)
        # --- stationary-vehicle tracking
        hists = [appearance(img, d["box"]) for d in vehicles]
        used = set()
        for tr in st.tracks:
            best, bj = 0.0, -1
            for j, d in enumerate(vehicles):
                if j in used:
                    continue
                o = iou(tr.box, d["box"])
                if o > best:
                    best, bj = o, j
            if bj >= 0 and best >= 0.6 and same_vehicle(tr.hist, hists[bj]):
                used.add(bj)
                tr.last, tr.hits = t, tr.hits + 1
                tr.box = 0.5 * tr.box + 0.5 * vehicles[bj]["box"]
        for j, d in enumerate(vehicles):
            if j not in used:
                st.tracks.append(Track(d["box"], d["cls"], hists[j], t, t))
        # update the lane prior: one-off detections are traffic, repeat hits are dwell
        for tr in st.tracks:
            if tr.last == t:
                r, c = st.cell(tr.box, img.shape)
                if tr.hits == 1:
                    st.transient[r, c] += 1
                else:
                    st.dwell[r, c] += 1
        alive = []
        for tr in st.tracks:
            dur = tr.last - tr.first
            if t - tr.last > TRACK_MISS_S:
                continue  # vehicle left
            if dur >= PARKED_S:
                if not any(iou(tr.box, p) > 0.5 for p in st.parked):
                    st.parked.append(tr.box.copy())  # learned parking zone
                continue
            in_parking = any(iou(tr.box, p) > 0.5 for p in st.parked)
            warmed = st.snapshots >= WARMUP_SNAPSHOTS and tr.first > st.first_ts
            in_lane = st.lane_score(tr.box, img.shape) >= MIN_LANE_SCORE
            if (tr.last == t and tr.hits >= STALL_MIN_HITS and dur >= STALL_MIN_S and not in_parking
                    and warmed and in_lane):
                cx, cy = (tr.box[0] + tr.box[2]) / 2, tr.box[3]
                lane = any(point_in_poly(cx, cy, poly) for poly in self.bus_lanes.get(cam_id, []))
                kind = "blocked_bus_lane" if lane else "stalled_vehicle"
                if tr.reported is None:
                    ev = self._save_evidence(img, dets, cam_id, t, tr.box)
                    conf = min(1.0, 0.4 + 0.1 * tr.hits) * (1.0 if lane else 0.7)
                    tr.reported = self._insert(cam_id, kind, tr.first, conf,
                                               {"vehicle": tr.cls, "box": [round(float(v)) for v in tr.box], "evidence": ev,
                                                "lane_score": round(st.lane_score(tr.box, img.shape), 2)})
                    events.append(kind)
                else:
                    self._extend(tr.reported, t)
            alive.append(tr)
        st.tracks = alive
        return events


def snapshots_by_time(root: Path, since: int = 0) -> list[tuple[int, str, Path]]:
    out = []
    for p in root.glob("*/*.jpg"):
        m = _SNAP.search(p.name)
        if m and int(m.group(2)) > since:
            out.append((int(m.group(2)), m.group(1), p))
    return sorted(out)


def main(argv=None) -> None:
    import cv2

    ap = argparse.ArgumentParser(description="Detect incidents in archived camera snapshots")
    ap.add_argument("--follow", action="store_true", help="keep processing new snapshots")
    ap.add_argument("--reset", action="store_true", help="clear incidents and reprocess everything")
    a = ap.parse_args(argv)
    store = Store()
    cams = {c["id"]: c for c in json.loads((CAM_DIR / "corridor_cameras.json").read_text())}
    if a.reset:
        with store.conn() as c:
            c.execute("DELETE FROM incidents")
        store.set_meta("detect_last_ts", 0)
    det = IncidentDetector(store, cams)
    last = int(store.get_meta("detect_last_ts", 0) or 0)
    while True:
        snaps = snapshots_by_time(CAM_DIR / "snapshots", last)
        t0, n_ev = time.time(), 0
        for t, cam, p in snaps:
            img = cv2.imread(str(p))
            if img is None:
                continue
            ev = det.process(cam, t, img)
            n_ev += len(ev)
            for e in ev:
                print(f"{time.strftime('%H:%M', time.localtime(t))} {cam} {cams.get(cam, {}).get('desc', '')}: {e}", flush=True)
            last = t
        if snaps:
            store.set_meta("detect_last_ts", last)
            print(f"[detect] {len(snaps)} images in {time.time() - t0:.0f}s ({len(snaps) / max(1e-9, time.time() - t0):.1f} img/s), {n_ev} new incidents", flush=True)
        if not a.follow:
            break
        time.sleep(30)


if __name__ == "__main__":
    main()
