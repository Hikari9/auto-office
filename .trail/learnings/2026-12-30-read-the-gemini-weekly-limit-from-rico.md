---
title: "Read the Gemini weekly limit from agy's own usage command, not from Google's quota endpoints"
author: Rico
date: 2026-12-30
branch: fix/1850-agy-weekly-window
id: l-94316469
scope: repo
status: active
src: agent
touches:
  - scripts/agy-usage.py
---

## Decided
The Gemini limit is read from agy's own usage command, which reports a weekly and a 5-hour window per model group. The probe reports the lower one. Google's account summary no longer lists Gemini, and the per-model numbers followed only the 5-hour window (97% while the weekly limit was at 91%, 30 December 2026).

## Tried and ruled out
- Reading the weekly number from Google's endpoints: neither reported it for Gemini.
- Giving the probe its own deadline when agy does not answer. Office uses its last good reading only when it stops a probe for taking too long. A probe that gives up by itself reports unknown and loses that reading.

## Watch out
Google's endpoints stalled for 10 to 40 seconds that day. An older learning says agy has no usage command; that was true for 1.5.9, not for 1.6.6.

In the code: `agy usage --json`, `scripts/agy-usage.py` (`read_sources`, `ENDPOINT_WAIT_S`), `candidates._stale_fallback`.
