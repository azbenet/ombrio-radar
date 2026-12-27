#!/bin/bash
# Keeps the tiles of the frames that the last deployments served.
#
# The frame list moves on by 5 minutes at every run, so its frames alternate between :00 and :05 times.
# A phone (or the CDN, which keeps index.json for 10 minutes) can still hold the previous list; without
# its tiles the map would look dry, since a missing tile means "no rain".
#
# usage: keep_previous.sh <site folder> <owner/repo>     (needs gh with a token that can read artifacts)
set -euo pipefail
site=$1 repo=$2
KEEP_MIN=165   # two hours of frames + the age that a list still in use can have
tmp=$(mktemp -d)
# the newest one: the API does not list them in order
id=$(gh api "repos/$repo/actions/artifacts?name=github-pages&per_page=100" \
  --jq '[.artifacts[] | select(.expired == false and .workflow_run.head_branch == "main")] | max_by(.created_at) | .id // empty')
[ -n "$id" ] || { echo "no previous site"; exit 0; }
gh api "repos/$repo/actions/artifacts/$id/zip" > "$tmp/site.zip"
unzip -q "$tmp/site.zip" -d "$tmp"
mkdir "$tmp/site"
tar -xf "$tmp/artifact.tar" -C "$tmp/site" ./t
oldest=$(date -u -d "$KEEP_MIN minutes ago" +%Y%m%dT%H%M)
kept=0
for d in "$tmp/site/t"/*/; do
  f=$(basename "$d")
  [[ $f =~ ^[0-9]{8}T[0-9]{4}$ ]] || continue
  # a frame of the new list is never touched
  if [[ ! $f < $oldest && ! -e $site/t/$f ]]; then mv "$d" "$site/t/$f"; kept=$((kept + 1)); fi
done
echo "kept $kept earlier frames; $(ls "$site/t" | wc -l) frames, $(du -sh "$site/t" | cut -f1) in all"
