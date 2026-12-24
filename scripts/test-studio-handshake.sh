#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
engine="$HOME/ai-workspace/apps/visual-ai/ComfyUI"
fixture="$HOME/Desktop/plans/assets/reports/video-v03-native-20261207/lifecycle-p0/tests/test_stop_engine.py"
dest=/home/test/ai-workspace/apps/visual-ai/ComfyUI
exec bwrap --unshare-all --die-with-parent --ro-bind /usr /usr --ro-bind /lib /lib \
  --ro-bind /lib64 /lib64 --proc /proc --dev /dev --tmpfs /tmp --dir /tmp/opencode \
  --ro-bind "$fixture" /fixture/test_stop_engine.py \
  --ro-bind "$HOME/.local/bin/comfy_maestro_control.py" /home/test/.local/bin/comfy_maestro_control.py \
  --ro-bind "$engine/app/admission.py" "$dest/app/admission.py" \
  --ro-bind "$engine/app/shutdown_admission.py" "$dest/app/shutdown_admission.py" \
  --ro-bind "$engine/execution.py" "$dest/execution.py" \
  --ro-bind tests/test_comfy_seal.py /tests/test_comfy_seal.py \
  --ro-bind tests/test_comfy_parking.py /tests/test_comfy_parking.py \
  --chdir /tests --clearenv --setenv HOME /home/test --setenv PATH /usr/bin \
  -- /usr/bin/python3 -B -m unittest discover -v
