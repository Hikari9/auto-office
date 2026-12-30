---
title: Reviews that follow the newest model ignore what the user disabled when picking it
author: Rico
date: 2026-12-30
branch: office/21bfc986/T1
cost: { minutes: 1, tokens: 4790 }
id: l-623e1ac7
scope: repo
status: active
src: agent
touches:
  - src/office/route_policy.py
  - catalog/role-policy.yaml
  - config/config.default.yaml
---

## Decided
A reviewer family rule and the shipped floor pass pick "the newest generation" from the shipped catalog rows plus the routes the user's overlay adds, not from the effective catalog rows. The overlay marks a disabled row as not dispatchable, and the newest-generation selection prefers dispatchable rows, so using the effective rows would hand the rule to the older generation when the user disables the newest one.

Luna reviewer rules name the series, not one version, so every Luna generation (5.6 too) is denied at the two highest efforts for code and plan review. That removes those routes from the unseeded reviewer fallback list, which is accepted.

The shipped pass lifts a role's benchmark minimum whatever its value, so tests that probe the floor by raising the minimum must drop the pass list first.

## Tried and ruled out
Treating user-disabled rows as dispatchable inside the effective rows: a row the shipped catalog already held back then becomes dispatchable when the user disables it, which moves the pick onto it.

## Watch out
In the code: route_policy.newest_model, route_policy.newest_generation_pass, floor key newest_generation_passes in config/config.default.yaml, catalog/role-policy.yaml codex@0/openai/gpt-luna.
