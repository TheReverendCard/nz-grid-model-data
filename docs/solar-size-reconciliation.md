# Reconciling EA national solar totals and size estimates

December 2026 change: the direct EMI Solar (all) export timed out even
though the EA published refreshed regional and street snapshots and the monthly
Solar (without battery) and Solar (with battery) reports. A timeout is not
evidence that the direct export was retired.

- Prefer the direct Solar (all) month-end report. If it lags, a validated
  same-release pair of component reports can supply a **derived** normalized
  month, checked against the EA regional national snapshot. Preserve the raw
  files and record the inputs and method in
  `national_solar_all_monthly_provenance.json`. If the direct report catches up,
  use it and retain the reconciliation record. Do not estimate monthly new
  installations by subtracting the stock totals.
- National size bands use **one All row per SA2 and street**, never All plus
  residential and business together. Those populations overlap. Location and
  market segment summaries remain separate. Band assignment uses the street
  group's average kW, not individual system sizes. Suppressed counts and
  missing kW are distributed subject to the national total; an irreconcilable
  snapshot fails rather than silently changing totals.
- A street export is a rolling snapshot, not an independently dated historical
  month-end measurement. The first four size-split months were recalculated
  from the snapshots pinned below. Earlier periods remain modelled and
  are re-anchored to the corrected July estimate. Previous published charts are
  available in Git history; the currently published charts use one size method.
  The old October under-25 kW estimate was 813.16 MW. The like-for-like
  corrected October and November estimates are 748.41 MW and 774.39 MW:
  an increase of about 26 MW, not a fall of 39 MW across methods.

## Historical replay

Each revision contains `data/distributed_generation/solar_installations_by_street.csv`,
the month-end total in `data/distributed_generation/model/national_solar_all_monthly.csv`,
and each source's recorded hash in `data/metadata/distributed_generation_sources.json`.

| Model month | Pinned revision | EA street timestamp (UTC) |
|---|---|---|
| 2026-07-31 | `f8771fbb398d4f73feaa03d69c80a1a2f91d664c` | 6 Sep 2026 20:07:04 |
| 2026-08-31 | `bffa7f506729f11cefe4fb9d148a1046ff971227` | 12 Oct 2026 19:08:34 |
| 2026-09-30 | `fa64ee0ffb350d89ab817bd520ba80fc246e1d08` | 12 Nov 2026 19:07:46 |
| 2026-10-31 | `dbc36a73c8cdf94f27c65205f2141f376c297da3` | 13 Dec 2026 19:07:43 |

For each pin, extract the two CSVs, read the street SHA-256 from its metadata,
and run:

```sh
python build_solar_size_buckets.py --history-only --history /tmp/replayed.csv \
  --street /tmp/pinned.street.csv --monthly /tmp/pinned.monthly.csv \
  --expected-street-sha256 "$street_sha" --expected-month "$month"
```

The generated history records the street hash per month. To build the live
charts, normalize the current source files, rebuild the current buckets and
adoption scenarios, apply the larger-system growth guardrail, and run
`python build_solar_size_split_charts.py --force`. Both plots and their source
CSV record the same model month; they identify when national totals are derived.

Both charts annotate the newest month’s average capacity and battery share
for **new national solar registrations of all sizes**. The average is the
EA monthly new-installation figure (weighted by registrations when derived
from the two component reports). Battery share is same-month new registrations
with batteries divided by all same-month new solar registrations. The street
snapshot shows existing capacity and connections, not the size or battery
status of that month’s new under-25 kW cohort. Do not use residential,
existing-fleet averages, or month-over-month stock changes as substitutes.
