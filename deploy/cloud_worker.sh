#!/usr/bin/env bash
# Install a CAPS chunk worker on a fresh Ubuntu/Debian VM (x86_64 or arm64, e.g.
# Oracle Cloud Always Free Ampere, GCP e2-micro). Run as a sudo-capable user:
#
#   CAPS_TOKEN=<shared secret> COORDINATOR_IP=<your public IP> WORKER_ID=cloud-1 \
#     bash deploy/cloud_worker.sh
#
# Then, on the coordinator:
#   curl -X POST http://localhost:8000/api/workers/register \
#        -H 'content-type: application/json' -d '{"url":"http://<vm-ip>:8001"}'
#
# Security (mandatory, docs/CAPS_EVOLUTION_PLAN.md 5.3):
#   * ENABLE_CODE_EXEC=false -- /execute (arbitrary user code) is refused.
#   * /execute_chunk and /admin/fault require X-CAPS-Token (set CAPS_TOKEN on the
#     coordinator to the same value).
#   * The worker port is firewalled to COORDINATOR_IP only (ufw below; also open
#     it in the cloud provider's security list / VPC firewall for that IP only).
set -euo pipefail

: "${CAPS_TOKEN:?set CAPS_TOKEN to a long random shared secret}"
: "${COORDINATOR_IP:?set COORDINATOR_IP to the public IP the coordinator connects from}"
WORKER_ID="${WORKER_ID:-cloud-$(hostname -s)}"
WORKER_PORT="${WORKER_PORT:-8001}"
REPO_URL="${REPO_URL:-https://github.com/its-ME-007/DAALAB.git}"
INSTALL_DIR="${INSTALL_DIR:-/opt/caps}"

sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip git ufw

if [ ! -d "$INSTALL_DIR/.git" ]; then
  sudo git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi
sudo chown -R "$USER" "$INSTALL_DIR"
python3 -m venv "$INSTALL_DIR/.venv"
"$INSTALL_DIR/.venv/bin/pip" install --upgrade pip
"$INSTALL_DIR/.venv/bin/pip" install -r "$INSTALL_DIR/requirements-worker.txt"

sudo tee /etc/systemd/system/caps-worker.service >/dev/null <<EOF
[Unit]
Description=CAPS chunk worker
After=network-online.target

[Service]
WorkingDirectory=$INSTALL_DIR
Environment=WORKER_ID=$WORKER_ID
Environment=WORKER_PORT=$WORKER_PORT
Environment=WORKER_HOST=0.0.0.0
Environment=ENABLE_CODE_EXEC=false
Environment=ENABLE_RESOURCE_MONITORING=false
Environment=CAPS_DISABLE_GPU=1
Environment=CAPS_TOKEN=$CAPS_TOKEN
ExecStart=$INSTALL_DIR/.venv/bin/python -m worker.worker_server
Restart=on-failure
User=$USER

[Install]
WantedBy=multi-user.target
EOF

sudo ufw allow OpenSSH
sudo ufw allow from "$COORDINATOR_IP" to any port "$WORKER_PORT" proto tcp
sudo ufw --force enable

sudo systemctl daemon-reload
sudo systemctl enable --now caps-worker
sleep 8
curl -fsS "http://127.0.0.1:$WORKER_PORT/status" && echo
echo "Worker $WORKER_ID is up on port $WORKER_PORT (reachable from $COORDINATOR_IP only)."
