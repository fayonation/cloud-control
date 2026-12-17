# Preflight evidence — 2026-12-15

Probes were read-only. They ran inside the DSH sandbox, which is itself a user
namespace with no capabilities; host-level isolation checks must be repeated in a
normal terminal.

## Host and resources

| Fact | Value |
|---|---|
| OS | Ubuntu 26.04.1 LTS, kernel shared |
| Python | 3.14.4 (stdlib only) |
| Node | 22.22.1 |
| Git | 2.53.0 |
| CPUs | 20 |
| RAM | 62 GiB total, 19 GiB available at probe time |
| Swap | 15 GiB total, 11 GiB used — overnight runs must not add swap pressure |
| Disk | 987 GiB free on / |
| cgroup v2 | controllers: cpuset cpu io memory hugetlb pids rdma misc dmem |
| cgroup writable | no (read-only mount) — limits must be enforced by the backend |

## Isolation primitives

| Primitive | Status |
|---|---|
| podman, docker, crun, runc | missing |
| qemu-system-x86_64, virsh, VBoxManage | missing |
| bubblewrap | 0.11.1 installed |
| unshare (user ns only) | works inside DSH sandbox |
| unshare -m -p -n | blocked inside DSH sandbox |
| /etc/subuid ranges | present (100000:65536) — rootless Podman possible later |

Verdict: `unverified` (exit 3). No backend canary has passed, so no run starts.

## Inference

| Model | Endpoint | Measured |
|---|---|---|
| DeepSeek V4.1 Flash — Fast (DSpark) | http://127.0.0.1:18078/v1, id `bifrost` | 34.4 tok/s (512 tokens / 14.88 s) |
| Qwen4 35B A3B Heretic v2 UD-Q4_K_XL | http://127.0.0.1:18080/v1 (not served via Bifrost) | 198.1 tok/s (owner registry) |

Plan assumptions: DeepSeek ~38, Qwen4 ~150. Both were re-measured or re-read
after the owner's system change; the plan numbers are kept as `assumed_tok_s`.

## Relay (live, 2026-12-15)

| Request | Result |
|---|---|
| GET /v1/models | 200, id `bifrost` |
| POST /v1/chat/completions (max_tokens 8) | 200, key injected host-side |
| GET /v1/admin/config | 403, path not allowed |

## Harnesses and browser

| Item | Status |
|---|---|
| OpenCode | 2.4.2, isolated HOME works; host log dir is read-only in the DSH sandbox |
| Pi | 1.10.0, isolated `PI_CODING_AGENT_DIR` works |
| Playwright cache | missing |
| Playwright python | missing |
| Local vision model | unverified |

## Host config fingerprints (read-only, before any run)

| File | sha256 (first 12) |
|---|---|
| .config/opencode/opencode.json | dcec9c7af48a |
| .pi/agent/models.json | ed34f930c77f |
| .config/local-models/models.json | 4b81fa311045 |
| .local/share/bifrost-local/config.json | d912c0eaa1f9 |

These hashes are the baseline for "original configuration unchanged" in reports.