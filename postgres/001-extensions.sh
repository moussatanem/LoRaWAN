#!/bin/sh
# Extensions nécessaires à ChirpStack (exécuté une seule fois, à la création de la base)
set -e
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
    create extension if not exists pg_trgm;
    create extension if not exists hstore;
EOSQL
