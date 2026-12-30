# Known limitations

* **Seven days of buses, all in December**, one agency, no snow or major events. Arrival times were tested on one full day (Dec 29), alerts on two. Live scoring runs
  every 3 hours and needs 14–30 days before its numbers mean much.
* **The missing-bus model has had no clean test yet.** Dec 28 and 29 were looked at while it was being designed, so its figures come from judging each of the seven days with a model made from
  the other six. It was frozen on Dec 29 at 11:31 pm; days after that are its test.
* **Missing buses are rare:** 127 in 22,442 trips, in 60 chains. 86 % right could be anywhere from 76 to 93 %.
* **GPS cannot prove a bus did not come.** Lines that rarely report are never judged, and a silent bus that was assigned counts as a GPS fault. The page asks riders whether their bus came, which would settle it, but there
  are no reports yet.
* **How full a bus is** is shown only when the agency says it is filling up. "Empty" is sent for buses that are not, so it is never shown.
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
* **The AI helper was tested on questions made from our own patterns.** The facts in them are real, the wording is ours; real riders will ask in ways it has not seen. Its tools were improved after that test, so the version online has no score of its own yet.
* **AWS is written and tried, not switched on.** The setup ran against a stand-in for AWS and inside Amazon's Lambda containers, never in a real account. CloudFront's rules, the spending alarm and the
  permissions are only checked for form ([what was tried](DEPLOY.md#e-aws)).
* Not built: Superset dashboard, Flink/Airflow, Kubernetes.
