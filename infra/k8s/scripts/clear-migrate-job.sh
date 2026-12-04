#!/usr/bin/env bash
# Remove a rendered db-migrate Job from an overlay: the counterpart of
# render-migrate-job.sh. Used by .github/workflows/clear-migrate-job.yaml once the
# Job has sat on main for a day, so Flux prunes the finished Job.
#
# Usage: clear-migrate-job.sh <staging|prod> [k8s-dir]

set -euo pipefail

ENV="${1:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="${2:-$(cd "$SCRIPT_DIR/.." && pwd)}"

die() { echo "Error: $1" >&2; exit 1; }

case "$ENV" in
  staging|prod) ;;
  *) die "environment must be 'staging' or 'prod', got '$ENV'" ;;
esac

overlay="$K8S_DIR/overlays/$ENV"
job_file="$overlay/db-migrate-job.yaml"
kustomization="$overlay/kustomization.yaml"
[ -f "$kustomization" ] || die "$kustomization not found"

line_re='^[[:space:]]*- db-migrate-job\.yaml[[:space:]]*(#.*)?$'
listed=false
grep -Eq "$line_re" "$kustomization" && listed=true

if [ ! -e "$job_file" ] && [ "$listed" = false ]; then
  echo "No migration Job in $overlay; nothing to clear."
  exit 0
fi

name=""
if [ -e "$job_file" ]; then
  name=$(sed -n 's/^  name: \(db-migrate-[0-9][0-9]*\)$/\1/p' "$job_file" | head -n 1)
  rm -f "$job_file"
fi

# Not `kustomize edit remove resource`: it rewrites the file and drops the staging
# overlay's `# {"$imagepolicy": ...}` markers. Matches both overlays' indents.
if [ "$listed" = true ]; then
  sed -i -E "/$line_re/d" "$kustomization"
  if grep -Eq "$line_re" "$kustomization"; then
    die "could not remove db-migrate-job.yaml from $kustomization resources"
  fi
fi

echo "Cleared ${name:-the migration Job} from $overlay"
