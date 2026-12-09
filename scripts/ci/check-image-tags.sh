#!/usr/bin/env bash
# Checks that every image tag in deploy/helm/values/*.yaml exists in the registry (GHCR).
#
# Why: Argo CD deploys whatever tag Git says. A tag that was never pushed (a typo, a commit
# built only on a branch, a revert to a deleted image) becomes ImagePullFailure in the cluster.
# This check fails the pull request instead. Guide: docs/ci-cd.md ("Image tags exist").
#
# Run in CI by .github/workflows/image-tags.yaml. Locally (Git Bash, Docker Desktop running):
#     bash scripts/ci/check-image-tags.sh
# Our GHCR packages are public, so no login is needed.
#
# Exit code: 0 = every tag exists; 1 = at least one is missing or a file has no image.
#
# A brand-new service has no image until its first merge to main builds one. Its values file
# may then contain the line
#     # image-tags-check: skip until the first image is built
# and is skipped (with a notice). Remove the line in the pull request that deploys it.

set -euo pipefail

values_dir="${1:-deploy/helm/values}"
failed=0
checked=0

shopt -s nullglob
files=("$values_dir"/*.yaml)
if [ ${#files[@]} -eq 0 ]; then
  echo "::error::No values files found in $values_dir"
  exit 1
fi

for file in "${files[@]}"; do
  if grep -q "^# image-tags-check: skip" "$file"; then
    echo "::notice file=$file::Skipped: new service, its first image is built when this merges"
    echo "SKIPPED  $file (new service)"
    continue
  fi
  # The image block is always "image:" then "  repository: ..." and "  tag: ..." (2 spaces).
  repo=$(sed -n -E 's/^  repository:[[:space:]]*"?([^"[:space:]]+)"?.*/\1/p' "$file" | head -n 1)
  tag=$(sed -n -E 's/^  tag:[[:space:]]*"?([^"[:space:]]+)"?.*/\1/p' "$file" | head -n 1)

  if [ -z "$repo" ] || [ -z "$tag" ]; then
    echo "::error file=$file::No image repository/tag found (expected 'image:' with 'repository:' and 'tag:')"
    failed=1
    continue
  fi

  image="$repo:$tag"
  checked=$((checked + 1))
  # Retry: a registry hiccup should not fail the build, a missing tag always does.
  for attempt in 1 2 3; do
    if output=$(docker manifest inspect "$image" 2>&1 >/dev/null); then
      echo "OK       $image  ($file)"
      continue 2
    fi
    case "$output" in
      *"manifest unknown"*|*"not found"*|*denied*) break ;;   # really missing: no retry
    esac
    sleep $((attempt * 5))
  done
  echo "::error file=$file::Image $image does not exist in the registry ($output)"
  echo "MISSING  $image  ($file)"
  failed=1
done

echo "Checked $checked image tag(s)."
if [ "$failed" -ne 0 ]; then
  echo "Fix: use a tag that CI has pushed (sha-<7 characters> of a commit on main, or a release" \
       "version). List them: GitHub -> your profile -> Packages -> incidentlens-<service>."
fi
exit "$failed"
