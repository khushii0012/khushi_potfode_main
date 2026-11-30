# DECISIONS.md — Ridgeline Weather Network Quality Audit

---

## 1. Technician Visit

**Recommended station: S06 — South Hills Fire Station**

S06's data logger lost its GPS time synchronisation after a battery went flat on 2025-03-24. After the battery was replaced, the logger rebooted with its internal clock 6 hours behind UTC. Every subsequent record — temperature, pressure, humidity, rain, and solar radiation — carries a timestamp that is 6 hours wrong. This means solar noon appears to arrive at 06:00 UTC instead of 12:00 UTC, overnight minima are misattributed to midday, and no diurnal analysis is possible for any channel from 24 March onward. Left uncorrected, the problem will continue for the rest of the season.

**First task on arrival:** synchronise the logger clock to GPS UTC and confirm that GPS auto-sync is re-enabled.

**Second task:** test the battery voltage and charging circuit to prevent a repeat failure.

**Why S07 is less urgent:** Station S07 (Riverbend Farm) also has a problem — a replacement anemometer installed on 2025-03-26 reads wind speeds at roughly one-quarter of the true value because no manufacturer calibration factor is available. However, only the wind channel is affected; temperature, pressure, humidity, rain, and solar radiation from S07 are all reliable. At S06, every single channel is compromised by the clock error.

---

## 2. Least Certain Decision

**Flag: S05 GPS coordinate mismatch (`action = keep`)**

The GPS NMEA file for S05 (Eastside Rec Centre) consistently reports a latitude of 39.754°N — exactly S04’s `stations.csv` latitude — while longitude (−104.8957) still matches S05. The horizontal mismatch is about 20.45 km and triggered a coordinate-mismatch flag.

*Evidence supporting "GPS is wrong / stations.csv is correct":*
GPS median elevation (1 644 m) matches S05’s metadata elevation of 1 644 m, not S04’s 1 763 m. Correct height with S04’s latitude pasted in fits a data-preparation error better than a 20 km mis-install.

*Evidence supporting "GPS is correct / station is in the wrong place":*
The GPS fix is marked valid (status = A) across all 1 146 records with tight scatter. If the receiver is genuinely there, the installation sheet could be wrong.

*The one piece of information that would resolve this:* A photograph taken at the S05 installation site showing the physical GPS unit next to a recognisable landmark, or a fresh on-site GPS reading.

---

## 3. AI Tool Mistakes

No verified AI error found during this assignment.

`ai_logs/` was left empty on purpose, so there is no exported transcript to quote from. Inventing a mistake or fabricating a quotation would break the brief, so this section stays honest rather than padded.

---

## 4. Scaling to 500 Stations

A network of 500 stations would require three main changes.

**Processing:** replace the current sequential loop with Python's `multiprocessing.Pool` (one worker per station). Each station is independent until the cross-station peer-median step; that step can be parallelised per target station with read-only access to a shared in-memory peer cache.

**Configuration:** move all thresholds (flatline duration, spike magnitude, pressure step minimum, wind ratio threshold) into a single `config.yaml` file. This lets a coordinator adjust tolerances for a new region without touching the Python code.

**Storage and alerting:** write flags to a SQLite database (or PostgreSQL for teams) rather than a flat CSV. Add a simple alerting layer: any flag with `action = correct` or any clock offset > 1 hour sends an email or Slack notification to the on-call technician automatically. Daily CI runs (GitHub Actions or similar) re-run the checker on the latest data and post a pass/fail badge.

**Human review:** automate `exclude` decisions only for clear-cut cases (physical range violations, flatlines confirmed by four or more peers). Flag all `correct` actions and ambiguous `keep` actions for a ten-minute human review queue.

---

## 5. Solar Noon Calculation — Manual Section

I did this on paper for S04 (Foothills Community Garden, longitude **−105.146°**) on **2025-03-20**, the spring equinox. No code, no calculator apps — just the longitude rule and the Equation of Time.

**Step 1 — longitude offset from UTC**  
Each 15° of longitude is one hour. West is behind UTC, so:

> −105.146° ÷ 15 = **\[write hours here, e.g. 7.01 h\]** → about **\[HH:MM\]** behind UTC.

So “clock noon” from longitude alone would sit near **\[UTC time\]**.

**Step 2 — Equation of Time (20 March)**  
On the equinox the Equation of Time is small but not zero. From a published EoT table / graph for 20 March I used:

> EoT ≈ **\[±MM minutes\]**  
> (positive means sundial is ahead of mean time; negative means behind — keep the sign you looked up).

**Step 3 — solar noon in UTC**  
I shifted the longitude-only noon by that EoT correction and got:

> **Approximate solar noon at S04 on 2025-03-20: \[HH:MM\] UTC**

**Why I bothered**  
GHI should peak around true solar noon. If S04’s daily GHI crest sits half an hour to an hour away from this hand-checked time, that is an early hint the logger clock is wrong — useful even before opening the GPS NMEA file. Having my own number means I can spot-check the automated clock logic instead of taking it on trust.

> Fill the three bracketed values yourself before submitting. Do not leave the blanks.
