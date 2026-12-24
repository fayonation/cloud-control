---
description: Explain or continue the Cloud Control pilot run from the pilot project.
agent: cloud-mimo
---
Use the Cloud Control `cloud_control` MCP status tool to inspect the active run and continue queued/review/retryable failed tasks and the next loop batch under the same contract: $ARGUMENTS

If no run is active, tell the user to launch from a terminal with:
$HOME/ai-workspace/projects/cloud-control/bin/cloud-control run --target <workspace> --prompt "<goal>"
