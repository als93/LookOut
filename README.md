# LookOut

LookOut is a map-based viewer for public outdoor cameras: weather, wildfire, volcano, river and scenic views from
public agencies and other camera operators.

Open the site at the GitHub Pages address of this repository.

## What is in this repository

| File | What it is |
|---|---|
| `index.html` | The whole viewer: one page, no build step and no server. |
| `credits.html` | The camera operators and services the viewer shows, with their credits. |
| `tools/public_release.py` | The release check that runs before every deploy. |
| `PUBLIC_MANIFEST.json` | The exact files of this release and their checksums. |

The pictures belong to the camera operators listed in `credits.html`. They load straight from each operator in your
browser. This repository does not copy or store them.

Images are not bundled with this repository; eligible, approved historical frames may be hosted separately on Internet Archive.

## How releases are made

This repository is generated. Changes are made upstream and exported here with an explicit list of approved files and
camera sources. Every deploy runs the public-release check first, and the deploy stops if any file differs from the
manifest or contains credentials or personal information.

## Archive monitoring

The public viewer monitors a cleared, public archive index. It cannot renew private approvals or publish archive data.
Archive and publication operations remain owner-managed and are documented outside this public release.
