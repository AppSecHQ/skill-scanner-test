# LeaderboardCoup sample manifest

Targets for `scripts/research_scan.py`, run by the Research scan workflow. The
samples are malicious and are fetched, verified and scanned only inside the
GitHub Actions runner. Do not download or scan them locally.

## Sets

`surge` (85 rows): skills from the surge.sh catalogs JFrog Security Research
listed in its LeaderboardCoup report. Each row's `sha256` is the digest JFrog
published for that `skill.zip`, so the scan proves it inspected the same bytes.
Selection: the 21 skills named in JFrog's report or in press coverage, plus the
two alphabetically-first skills of every host, 33 hosts in all.

Source list: https://research.jfrog.com/leaderboardcoup-skills-sh-campaign-windows-infostealer-campaign-skills.csv
(3,778 rows; SHA-256 `92a1388bf989743b7a282b5a1ef117684aa9a741a694a2450e6f02702390e35e`
as downloaded 2026-12-24). The matching GitHub list
(`leaderboardcoup-skills-sh-campaign-github-kit-skills.csv`, 6,247 rows, SHA-256
`811786ac25aa4a38f6969e5b161f80e3cf244d2351f1e95c2e507563e03ae289`) is not used:
all 488 repositories it names were gone from GitHub by 2026-12-24, and neither
Software Heritage nor the Wayback Machine holds a copy.

`fixtures` (14 rows): inert reconstructions of each campaign variant from
anton-abyzov/vskill (MIT), pinned to commit `5c3d4d7f2aa523d6077ce8e8757fc443a59b391b`.
Their only runnable effect is a `console.log` marker and every URL is
`example.invalid`. Three benign controls (`b01` to `b03`) and the clean first
commit (`f04/v1`) are included so a scanner that flags everything shows up as
such. The fixture set stores some names with a `.fixture` suffix; the script
restores the real names before scanning (see the set's README).

## First run (2026-12-25 00:20 UTC, run 51693009231)

All 85 surge.sh zips returned HTTP 451 (Unavailable For Legal Reasons) on all 33
hosts, so no campaign bytes were scanned. The 14 fixtures were fetched and
scanned; results are committed under `results/research/leaderboardcoup/`. The
surge.sh rows stay in the manifest so each run re-checks availability.

## Columns

`set, kind, source, skill, url, sha256, path, note`. For `kind=zip`, `sha256`
is the expected digest of the zip. For `kind=git`, `sha256` is the commit and
`path` the directory inside the repository.
