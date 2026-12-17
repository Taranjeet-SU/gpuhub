#!/bin/bash
# Prepare the JupyterLab runtime for one session environment, on /home (never the root disk).
#
#   bash deploy/setup-env.sh pytorch vllm/vllm-omni:v0.32.0rc1
#
# Creates  runtime/<env>/venv        - JupyterLab server (venv on top of the image's Python, sees torch)
#          runtime/<env>/kernel-site - ipykernel + deps, added to each user's kernel via a .pth file
# Both are mounted read-only into session containers at /opt/gpuhub.
set -euo pipefail
ENV_NAME="${1:?env name}"; IMAGE="${2:?docker image}"
BASE="${GPUHUB_BASE:-$(cd "$(dirname "$0")/.." && pwd)}"
RT="$BASE/runtime/$ENV_NAME"
mkdir -p "$RT"
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp --tmpfs /tmp:rw,exec,size=4g \
  -v "$RT:/opt/gpuhub" --entrypoint bash "$IMAGE" -c '
    set -e
    python3 -m venv --system-site-packages --without-pip /opt/gpuhub/venv
    # install with the venv own interpreter (pip comes from the image via system site-packages) so files
    # land in the standard venv layout, not the Debian "local" layout
    /opt/gpuhub/venv/bin/python -m pip install --quiet --no-cache-dir "jupyterlab>=4.2,<5" ipywidgets
    python3 -m pip install --quiet --no-cache-dir --target /opt/gpuhub/kernel-site ipykernel
    PYTHONPATH= /opt/gpuhub/venv/bin/python -c "import jupyterlab, torch; print(\"jupyterlab\", jupyterlab.__version__, \"torch\", torch.__version__)"
    PYTHONPATH=/opt/gpuhub/kernel-site python3 -c "import ipykernel; print(\"ipykernel\", ipykernel.__version__)"
  '
echo "Runtime for '$ENV_NAME' ready in $RT"
