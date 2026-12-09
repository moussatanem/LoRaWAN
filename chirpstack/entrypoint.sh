#!/bin/sh
# Lit les secrets générés au démarrage puis lance ChirpStack.
# Les fichiers .toml utilisent ces variables ($POSTGRES_PASS, ...).
set -eu
export POSTGRES_PASS="$(cat /secrets/postgres)"
export API_SECRET="$(cat /secrets/api_secret)"
export MQTT_PASS="$(cat /secrets/mqtt)"
exec chirpstack -c /etc/chirpstack
