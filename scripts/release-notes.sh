#!/usr/bin/env bash
#
# Release notes of one version of SAM, from version.json, as Markdown:
#
#   scripts/release-notes.sh 0.7.0
#
# The release workflow and a release made by hand print the same text.
set -euo pipefail

version="$1"
cd "$(dirname "$0")/.."

jq -e --arg v "$version" '.releaseNotes[$v]' version.json >/dev/null \
    || { echo "version.json has no release notes for $version" >&2; exit 1; }

jq -r --arg v "$version" '
    .releaseNotes[$v] as $notes
    | ([$notes.headline, ""] + ($notes.highlights | map("- " + .)) | join("\n"))
' version.json
