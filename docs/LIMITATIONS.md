# Known limitations

* **One full test day** for routes and alerts, and most of a second one for arrivals. One agency, no snow or major events. Live scoring is scheduled for
  every 3 hours; GitHub has started it by itself since Dec 27, 2026, but less often than that. It needs 14–30 days before its numbers mean much.
* **Ghost precision rests on 53 flagged trips** (26 on the two held-out days), and a bus with a dead GPS unit counts as a ghost.
* **Alerts need the push services of Apple, Google or Mozilla**, and on iPhone the site must first be added to the Home Screen. The alert job
  may start up to 15 min late on the free plan, so it is scheduled 35 min before the bus.
* **The one-container version has no phone alerts** (they use Vercel's scheduler), and the Render button has not been tried on Render itself.
* **No real riders have been measured yet.** Alert accuracy comes from imaginary commuters.
* **Archive coverage.** About 14 hours of feed on Dec 1–2 (with gaps while the laptop slept) plus
  Dec 14 onward. Ghost trips are reported over fully observed trips only, not as a per-day rate.
* **Benchmark scale** comes from time-shifting real traces, so ids repeat across copies; timings were
  taken on a laptop in use, not a dedicated server; the A/A check above bounds the noise.
* **Camera incidents** so far are all congestion, and none occurred on the held-out day, so the
  incident-specific accuracy claim from the earlier short evaluation has been withdrawn.
* **AVX2** kernels are compiled and tested only where x86 hardware is available; measured numbers are NEON.
* **Holding policy** runs in simulation only; rider demand is assumed.
* Not built: AWS (S3/Athena/Glue), Superset dashboard, Flink/Airflow, Kubernetes.
