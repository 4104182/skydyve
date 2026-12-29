---
name: Feature Request
about: Suggest a new capability, WM provider, adapter, or improvement
title: "[Feature]: "
labels: enhancement
---

## Problem / Motivation
What workflow or limitation does this solve?

## Proposed Solution
Describe the behavior, CLI/MCP API, or module you have in mind.

## Background-Safety Considerations
- Does this work without stealing focus, raising windows, moving the real pointer, or modifying the clipboard?
- If not, how should it behave under `zOrderPolicy: "background"` (e.g. `needsForeground`, opt-in `resumeWhenIdle`, or `handoff`)?

## Alternatives Considered
Any other approaches you thought about.
