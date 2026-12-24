# Lina-01 / Beldi Wellness MIX — single private pilot

Read this before dispatch. From the Cloud Control repo run `python3 -B scripts/lina_preflight.py`.
It inventories local prerequisites; exit zero means the inventory ran. It never grants
permission. Read `~/Desktop/plans/plan.md` (Start here, Lina v2, Serial session gate)
and the local-media skill. The canonical Kiro specs are
`~/Desktop/plans/.kiro/specs/content-studio/` and
`~/Desktop/plans/.kiro/specs/lina-integration/`.
Use a new private job ID; no resuming stopped production or overwriting previous cuts.

## Integration pass completed 2026-12-21 (before any new render)

- **Trusted Cloud Control media issuance + selection** verified with synthetic recording
  fakes: `cloud-control media-contract`, `media-pin`, `select-media` and
  `cloud-control run --media-contracts-file` (the controller CLI was `hybrid`
  until the 2026-12-24 rename) bind canonical contract digests and
  SHA-256 input pins, validate/pin complete independent receipts (4 criteria +
  blind/grounded/playback proofs), and select one exact completed artifact after
  fresh whole-chain verification. Cloud planner MCP cannot issue/select. Cloud
  Control suite (then `hybrid`) **142 OK (3 skipped)**; evidence
  `~/Desktop/plans/assets/reports/lina-integration-20261221/`.
- **Installed `~/.agents/scripts/media` reconciled minimally**: 10 lab-verified
  files (`ai-request`, `ai-film`, `studio_phases.py`, `script_check.py`,
  `studio_finish.py`, plus new `campaign.py`, `direction_contract.py`,
  `shot_contract.py`, `timeline.py`, `retention_edit.py`); 17 installed files
  untouched; originals backed up under the evidence report; exact staged copy
  passed **201 Studio tests**; preflight drift is `[]`.
- **Assembler contract tightened** in `studio-lina-3h/tools/assemble.py`:
  8–10 distinct shots (7–9 unique clips + one endcard), single 72-frame endcard
  exactly frames 408–480, no pre-endcard product segment, exact cue/VO pairing,
  all 72 CTA mask rows (`label/hand/face/platform`), one persistent
  `beldiwellness.com` across 408–480. **22 tools tests OK** (7 new manifest
  tests + 15 existing render/delivery tests). Old v2/template manifests fail
  validation before encoding.
- **Preflight now records** product-reference comparison, open-jar evidence
  inventory and motion-source frame counts; still read-only diagnostics only.

## Still owner-gated before a live pilot

1. **Authorized generation route/rights.** `ai-video --list` still reports
   `production_default: null`; H3 is private evaluation only with explicit
   permission. Do not substitute a model, reuse frozen/rejected clips or treat
   generic text planning/per-shot stages as owner approval of a final MP4.
2. **Trusted reservation/delivery authority.** `render_clip.py` requires
   supervisor-owned `STUDIO_RENDER_KEY_HEX`; `deliver_to_desktop.py` requires
   root-owned `/etc/studio-lina-current.json`. Both are absent in this process.
   Tests prove fail-closed behavior, but do not fabricate the key or pin.
3. **Authentic product reference/open-jar evidence.** Workspace
   `refs/product-mix.webp` (`b1fe7ab8…0bac`) matches the website v2 closing
   front and differs from the shared older front (`6300d623…e8f8`). Both are
   closed fronts; no authentic open-jar/contents evidence exists in refs.
   Generated open-jar plates are interpretations, not authenticated product
   evidence. Do not guess packaging or swap references.
4. **Continuous motion source.** All 10 Lina render clips are **107 frames**
   (4.458 s); the continuous application proof at frames 192–360 needs **168
   frames** (7 s). No source covers it; obtain a verified longer source or
   eligible supplied footage, or redesign/hold.
5. **Per-capability qualification.** Q0 is fixture-level only (7 controls × 3
   reps on four arms; shape/order/no-image). Full vision/temporal, taste
   (owner labels) and audio qualification is unmeasured; technical validation,
   fake receipts or fixture controls never count as creative acceptance.
6. **Pilot.** No fresh private pilot was run in this pass and no new output
   path under `~/Desktop/Visual AI Outputs/Studio/` exists. Previous v2 cuts
   remain immutable rejected evidence.

## Proposed cut: “The last little box” (silent picture first)

Night, one lamp, one wooden vanity. A small handwritten bedtime checklist with
three pictograms motivates the action. Keep the same camera axis, sleeves, and
jar throughout. No captions over the physical proof.

| Frames [start,end) | Picture |
|---|---|
| 0–36 | Lina checks the second box; the last, beside a jar sketch, is empty. |
| 36–72 | She starts to fold the list, pauses at the blank box. |
| 72–108 | Her glance connects the sketch to the single closed MIX jar. |
| 108–144 | She puts the pencil down beside the list, freeing her right hand. |
| 144–192 | Jar supported on wood; left hand steadies it, right sets lid to the right. |
| 192–360 | Locked continuous close angle: empty right index, visible pickup, tiny separated trace, cheek contact, blend, withdrawal; clear skin and empty finger both visible. |
| 360–408 | She retrieves the pencil and checks the last box. Jar stays open, lid in place. |
| 408–480 | One authentic front pack treatment, one settled `beldiwellness.com`. |

Proposed English VO: “One last thing.” / “Beldi Wellness MIX.” / “Beldi Wellness dot com.”
Fit measured local Kokoro `af_sarah` 0.95 stems before finalizing. Quiet natural
room and pencil sounds, no music. No added claims. Reject if a blind viewer cannot
read the choice and payoff. Do not imply the jar was closed between shots.

## Acceptance

Use the approved proof source first. Record observed native frames and source
PTS, preserve the full action and both seams. Reject extra hands, missing contact,
residue, changed pack or props. Never repair missing performance by trimming.
The old example manifest fails the current assembler. Require measured cue pairs,
post-crop label/hand/face/platform masks, one persistent domain and a new output
path. Check all 72 CTA frames at native and phone size. Budget RAM for decoded
clips: the current assembler retains all source frames. Use the managed job scope.
Decode the exact H.264/AAC MP4 (1080×1920, 480 frames at 24 fps, 20.000 s);
review muted, then listen at 1×. Both rejected v2 films pass the technical validator.
Run blind and informed independent checks on the final hash. Return private
review URL, job ID, exact file path under `~/Desktop/Visual AI Outputs/Studio/`
and any outstanding verdict. Owner disposition stays pending until received.
