#!/bin/sh
# Container start: bring the model up now, so the first question does not pay for loading it.
# The container then just stays up to be exec'd into. No port is opened; the model service
# listens on a unix socket only.
mkdir -p /app/index /app/output 2>/dev/null
python3 /app/m4/daemon.py >> /app/index/daemon.log 2>&1 &
exec sleep infinity
