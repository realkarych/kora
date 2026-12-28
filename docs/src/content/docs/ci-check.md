---
title: "What does the log prove?"
description: "Practice reviewing the agent’s choice and evidence on three sample jobs. Spot an invented quote and an unsupported diagnosis."
sidebar: { label: "Check the diagnosis", attrs: { data-lesson: "3" } }
hero:
  tagline: "Kora checks the shape of the answer. Can you tell if the agent chose the right next step? Try all three logs."
---

## Turn a review into a repeatable check

**Check the quote with code.** Look for `quote` as an exact substring of the original log. For the runner case, `Runner lost connection during tests` sounds plausible. The log actually says the connection dropped *before* the tests started.

**Check the reasoning with a reviewer.** The quote `No artifact to package` is real. It tells you nothing about a broken test. The next sentence points to an earlier build failure.

Save a disputed case along with its expected action. In the [recorded comparison](https://github.com/realkarych/kora/blob/master/examples/ci-decision/README.md#check-a-change-to-the-graph), both versions score 1 out of 3. One fixes the cart diagnosis and introduces a fabricated runner quote. Look at which cases changed before you release a new version.

[See the three decisions side by side](./improve.md) and why this check differs from comparing full JSON.

## Back to checkout

The failed assertion gives you a place to look. Repeat the same test with different order update times. If you see both a pass and the same `pending` failure on unchanged code, [compare two fixes](./ci-improve.md). Otherwise, stop and keep the evidence.

## Repeat the check offline

Example verified with Kora v0.1.3. [Download the v0.1.3 lesson files](https://github.com/realkarych/kora/archive/refs/tags/v0.1.3.zip). From the extracted root with the [development environment](https://github.com/realkarych/kora/blob/v0.1.3/design/verification.md#local-checks) prepared, use the recorded inputs. Compare the results for all three jobs. The total stays at one pass out of three.

```sh
uv run --offline --no-sync python -I -B examples/ci-decision/compare.py
```
