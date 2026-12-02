"""Seattle DOT public traffic cameras: catalog, corridor selection, privacy-safe
capture (faces and plates blurred before anything touches disk)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import requests

from . import DATA

CATALOG_URL = "https://web.seattle.gov/Travelers/api/Map/Data?zoomId=13&type=2"
IMAGE_BASE = "https://www.seattle.gov/trafficcams/images/"
UA = {"User-Agent": "ghost-bus/1.0 (transit research)"}
CAM_DIR = DATA / "cameras"


def fetch_catalog() -> list[dict]:
    d = requests.get(CATALOG_URL, headers=UA, timeout=30).json()
    cams = []
    for f in d["Features"]:
        lat, lon = f["PointCoordinate"]
        for c in f["Cameras"]:
            if c.get("Type") != "sdot":
                continue
            cams.append({"id": c["Id"], "desc": c["Description"], "url": IMAGE_BASE + c["ImageUrl"], "lat": lat, "lon": lon})
    return cams


def corridor_cameras(gtfs, cams: list[dict], radius_m: float = 35.0) -> list[dict]:
    """Attach the set of routes whose shapes pass within radius_m of each camera."""
    from scipy.spatial import cKDTree

    from .geo import to_xy

    shape_route = gtfs.trips.drop_duplicates("shape_id").set_index("shape_id").route_id.to_dict()
    pts, rids = [], []
    for sid, (lat, lon) in gtfs.shape_pts.items():
        xy = to_xy(lat, lon)
        # densify long segments so the radius query doesn't miss them
        seg = np.diff(xy, axis=0)
        n = np.maximum(1, (np.sqrt((seg**2).sum(1)) // 10).astype(int))
        dense = np.concatenate([xy[i] + seg[i] * np.linspace(0, 1, k, endpoint=False)[:, None] for i, k in enumerate(n)] + [xy[-1:]])
        pts.append(dense)
        rids += [shape_route.get(sid, "")] * len(dense)
    tree = cKDTree(np.concatenate(pts))
    rids = np.array(rids)
    out = []
    for c in cams:
        idx = tree.query_ball_point(to_xy(c["lat"], c["lon"]), radius_m)
        routes = sorted(set(rids[idx]) - {""})
        if routes:
            out.append({**c, "routes": routes})
    out.sort(key=lambda c: -len(c["routes"]))
    return out


# ------------------------------------------------------------------ privacy
_cascades = None


def _load_cascades():
    global _cascades
    if _cascades is None:
        import cv2

        base = cv2.data.haarcascades
        _cascades = [cv2.CascadeClassifier(base + n) for n in (
            "haarcascade_frontalface_default.xml", "haarcascade_profileface.xml", "haarcascade_russian_plate_number.xml")]
    return _cascades


def blur_regions(img: np.ndarray, boxes) -> np.ndarray:
    import cv2

    h, w = img.shape[:2]
    for (x, y, bw, bh) in boxes:
        x0, y0 = max(0, int(x) - 4), max(0, int(y) - 4)
        x1, y1 = min(w, int(x + bw) + 4), min(h, int(y + bh) + 4)
        if x1 > x0 and y1 > y0:
            roi = img[y0:y1, x0:x1]
            k = max(7, (min(x1 - x0, y1 - y0) // 2) | 1)
            img[y0:y1, x0:x1] = cv2.GaussianBlur(roi, (k, k), 0)
    return img


def anonymize(img: np.ndarray, extra_boxes=()) -> tuple[np.ndarray, int]:
    """Blur faces and licence plates (Haar cascades) plus any extra boxes
    (e.g. detected people). Returns (image, number of regions blurred)."""
    import cv2

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    boxes = list(extra_boxes)
    for c in _load_cascades():
        found = c.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(12, 12))
        boxes += [tuple(b) for b in found]
    return blur_regions(img, boxes), len(boxes)


def fetch_image(url: str) -> np.ndarray | None:
    import cv2

    r = requests.get(url, headers=UA, timeout=20)
    if r.status_code != 200 or not r.content:
        return None
    img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    return img


def capture(cams: list[dict], out: Path, quality: int = 80) -> int:
    """Fetch each camera once, anonymise in memory, write the blurred JPEG."""
    import cv2

    t = int(time.time())
    day = out / time.strftime("%Y%m%d", time.localtime(t))
    day.mkdir(parents=True, exist_ok=True)
    n = 0
    for c in cams:
        try:
            img = fetch_image(c["url"])
            if img is None:
                continue
            img, _ = anonymize(img)
            cv2.imwrite(str(day / f"{c['id']}_{t}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, quality])
            n += 1
        except Exception as e:  # keep capturing other cameras
            print(f"[cameras] {c['id']}: {e}", file=sys.stderr, flush=True)
    return n


def spread(cams: list[dict], k: int, min_sep_m: float = 300.0) -> list[dict]:
    """Greedy pick of the busiest corridor cameras, at least min_sep_m apart."""
    from .geo import haversine_m

    out: list[dict] = []
    for c in cams:
        if all(haversine_m(c["lat"], c["lon"], o["lat"], o["lon"]) >= min_sep_m for o in out):
            out.append(c)
        if len(out) == k:
            break
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Select corridor cameras and archive anonymised snapshots")
    ap.add_argument("cmd", choices=["select", "archive"])
    ap.add_argument("--max-cameras", type=int, default=60)
    ap.add_argument("--interval", type=float, default=120.0)
    a = ap.parse_args()
    CAM_DIR.mkdir(parents=True, exist_ok=True)
    sel_path = CAM_DIR / "corridor_cameras.json"
    if a.cmd == "select" or not sel_path.exists():
        from .gtfs_static import GTFS

        cams = corridor_cameras(GTFS(), fetch_catalog())
        sel_path.write_text(json.dumps(cams, indent=1))
        print(f"{len(cams)} SDOT cameras within 35 m of a bus route; top: {[(c['desc'], len(c['routes'])) for c in cams[:5]]}")
        if a.cmd == "select":
            return
    cams = spread(json.loads(sel_path.read_text()), a.max_cameras)
    while True:
        t0 = time.time()
        n = capture(cams, CAM_DIR / "snapshots")
        print(f"[cameras] {time.strftime('%H:%M:%S')} captured {n}/{len(cams)}", flush=True)
        time.sleep(max(0.0, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
