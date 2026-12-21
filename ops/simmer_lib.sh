# Shared by the Simmer split scripts (docs/simmer_path_a_spec.md §12.5). Source it.

# EDGELANE_BACKEND_ROLE from an env file, parsed like compose's env-file reader:
# optional `export `, last assignment wins, trailing ` #comment`, surrounding quotes.
backend_role() {
  local f=${1:-deploy/.env}
  grep -E '^[[:space:]]*(export[[:space:]]+)?EDGELANE_BACKEND_ROLE[[:space:]]*=' "$f" 2>/dev/null | tail -1 \
    | sed -E -e 's/^[[:space:]]*(export[[:space:]]+)?EDGELANE_BACKEND_ROLE[[:space:]]*=//' \
             -e 's/[[:space:]]+#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
             -e "s/^[\"'](.*)[\"']\$/\\1/"
}

engine_running() { docker ps -q -f name='^facades-simmer-engine$' 2>/dev/null | grep -q .; }

# Container that owns Simmer's DuckDB file: the engine once split (backend role
# core — whether or not the engine is up right now), else the backend.
simmer_container() {
  if [ "$(backend_role "${1:-deploy/.env}")" = core ]; then echo facades-simmer-engine; else echo edgelane-backend; fi
}
