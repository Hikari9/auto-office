---
title: "To learn why a preferred route lost, read the plan-time audit, not the relaunch record"
author: Rico
date: 2026-12-30
branch: fix/1851-true-route-reason
id: l-b4d46423
scope: repo
status: active
src: agent
---

## Decided
A relaunch keeps the ranking that first chose its route, and a preferred route that was not checked again is recorded as that. Before, every route except the chosen one was recorded as missing from the catalog, so it looked as if Gemini and Codex were never registered.

The default list for large and medium tasks funds four routes, because two older Sonnet routes always sit directly behind Sonnet.

## Tried and ruled out
Reading the dispatch record to learn why a route lost. A relaunch checks one route only. The plan-time audit holds every score and refusal.

## Watch out
Gemini Helium stops being used after each agy update until someone runs its probe again, because the receipt belongs to one agy version. Between 25 and 27 December 2026 this removed it from every medium task.

In the code: `executor_slates.route_summary`, `dispatch.qualify_recorded_route`, `adaptive.py` (`limit`), table `route_audit` with `phase='plan'`, `office doctor --probe-route agy/gemini-helium@high`.
