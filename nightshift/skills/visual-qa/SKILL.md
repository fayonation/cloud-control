---
name: visual-qa
description: Screenshot, judge and fix UI against the approved design brief.
---
# Visual QA

- Capture desktop 1440x900, tablet 768x1024 and mobile 390x844 with deterministic
  fonts, data, time and animation handling.
- Check navigation, forms, loading/empty/error/success states, keyboard and focus,
  accessible names, contrast and axe-core results.
- Detect overflow, clipped text, broken images and overlaps with DOM assertions
  and screenshot diffs against approved baselines. Never blindly update snapshots.
- Send pixels to a verified local vision model in a separate review context with
  the design brief; ask for severity and region; retest after fixes.
- If no vision model works, mark `visual_review_pending`. Screenshots alone are
  not visual acceptance.