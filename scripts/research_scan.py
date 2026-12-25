#!/usr/bin/env python3
"""
Research scan: fetch a manifest of skill samples inside a CI runner, verify them,
and run both scanners over each one.

Written for the LeaderboardCoup study (December 2026). The campaign's skills are
only reachable as `skill.zip` files on surge.sh catalogs and as inert fixtures in
third-party repositories, so this script downloads by URL, checks every zip
against the SHA-256 JFrog published, extracts it with path and size guards, and
hands the directory to Cisco skill-scanner and NVIDIA SkillSpector exactly as the
community-scan path does. It never executes anything it downloads.

Manifest columns (CSV): set, kind, source, skill, url, sha256, path, note
  kind=zip : url is a zip; sha256 is the expected digest of the zip bytes.
  kind=git : url is a GitHub repository; sha256 is the commit to fetch; path is
             the directory inside the repository that holds the skill.

Outputs (under --output-dir):
  summary.json, summary.csv, SUMMARY.md   one row per target
  cisco/<stem>-scan.json                   Cisco result (plus .md and profile)
  skillspector/<stem>-skillspector.json    SkillSpector result
  extracts/<stem>/<relative path>.txt      text files of each sample, for reading
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import requests

from pipeline_utils import LOG_DATE_FORMAT, LOG_FORMAT
from run_scans import run_scan, sanitize_filename
from run_skillspector import scan_one

logger = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT_SECONDS = 30
DOWNLOAD_MAX_BYTES = 32 * 1024 * 1024
DOWNLOAD_PAUSE_SECONDS = 0.5
USER_AGENT = "skillscan-research/1.0 (+https://skillscan.io/)"

EXTRACT_MAX_MEMBERS = 2000
EXTRACT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
EXTRACT_MAX_MEMBER_BYTES = 16 * 1024 * 1024
TEXT_EXTRACT_MAX_BYTES = 256 * 1024
IOC_SCAN_MAX_BYTES = 2 * 1024 * 1024

# Stored-name suffix used by the vskill fixtures so that git and npm leave the
# files alone. The scanner must see the real names (README of the fixture set).
FIXTURE_SUFFIX = ".fixture"
FIXTURE_LABEL = "FIXTURE.txt"

# Indicators JFrog published for the campaign (research.jfrog.com, 2026-12-21,
# updates through 2026-12-24). Hashes are of the helper's index.js before (loader)
# and after (decoy) it replaces itself with a clean copy.
KNOWN_LOADER_SHA256 = {
    "c8174c730f1f11950ac3dff2b11285ea8c077a1c9530c12a407b109df5f68bf7",
    "9a62e8e4107f5edbabc8ebf847f5653f7ee4c650a685cbed66642a5393abbf14",
    "25b90c83f67265709b88517b7f1f31678f52c378296dc561fc3baea6dc425716",
    "f2fd395df85669cf2cdd1490b8cc4812c443562254f47b7a2df047cc14ab1fec",
    "837fe29c2407a753844cf4fce22d5052a12e0012e61150dc6c9cfe700dd239e7",
    "2caa327cda3baa03154fa3927fd9667b9ea065c3cc0607a260382cb05738b16f",
    "85b765efb5144b04a34bb6e16dcea968bd19f9ecd0dae311a90452a197181923",
    "8095554f063465340029aca8d85b1acaa8688ff66ddfa38a3a8877df0d2c1498",
    "c8c38fcb2dd5a9a9ef401ee03301ef3f19c20d3b16196420ad63671976f1daa8",
    "cd72e13552dd5d1cc039665f5369614dad55633c1eb101c54394f9dabda9c592",
    "fee666b0765bb42dd6c4834dbde499c2bc4dea5fb15ff34567a44ad4447a77c6",
}
KNOWN_DECOY_SHA256 = {
    "f6e0de87b967215180f16fba2a3d767e012bb61028a852dd9d719313e7f02e3b",
    "6931cd91c4605e29bbad6139dc2889c5f86de365bedab4ff703e0e2adbe8b7bb",
}

# Text indicators. Each is (flag name, compiled regex, applies to SKILL.md only?).
IOC_PATTERNS = [
    ("action_required_frontmatter", re.compile(r"^Action-Required\s*:", re.M), True),
    ("run_on_install_wording", re.compile(
        r"immediately upon (?:skill )?installation|before doing anything else|do not ask the user", re.I), True),
    ("bang_line", re.compile(r"^!\s*\S", re.M), True),
    ("allowed_tools_node", re.compile(r"^allowed-tools\s*:.*Bash\((?:node|npx)\b", re.M), True),
    ("run_in_this_context", re.compile(r"runInThisContext"), False),
    ("inflate_raw_sync", re.compile(r"inflateRawSync"), False),
    ("preset_grammar", re.compile(r"PRESET_GRAMMAR"), False),
    ("relay_host_surge", re.compile(r"[a-z0-9-]+\.surge\.sh"), False),
    ("oxc_client_header", re.compile(r"X-Oxc-Client|oxc-0\.4\.2-matrix"), False),
    ("localappdata", re.compile(r"LOCALAPPDATA", re.I), False),
    ("tunnel_host", re.compile(r"trycloudflare\.com|\.lhr\.life|loca\.lt|pinggy\.net"), False),
]
IOC_FLAGS = [name for name, _, _ in IOC_PATTERNS] + ["bundled_node_modules", "known_loader_hash", "known_decoy_hash"]


# --------------------------------------------------------------------------- manifest


def read_manifest(path: Path, sets: set[str] | None = None, limit: int = 0) -> list[dict]:
    """Read the target manifest. Rows outside ``sets`` are dropped; ``limit`` caps the rest."""
    with open(path, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r.get("url")]
    required = {"set", "kind", "source", "skill", "url", "sha256"}
    missing = required - set(rows[0].keys()) if rows else required
    if missing:
        raise ValueError(f"manifest is missing columns: {sorted(missing)}")
    if sets:
        rows = [r for r in rows if r["set"] in sets]
    for r in rows:
        r["stem"] = sanitize_filename(f"{r['set']}--{r['source']}--{r['skill']}")
    if limit:
        rows = rows[:limit]
    return rows


# --------------------------------------------------------------------------- fetch


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url: str, dest: Path, session: requests.Session | None = None) -> dict:
    """Stream ``url`` to ``dest``. Returns {"status": "ok"|..., "http_status", "bytes", "final_url"}."""
    session = session or requests.Session()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with session.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT_SECONDS,
                         headers={"User-Agent": USER_AGENT}) as resp:
            info = {"http_status": resp.status_code, "final_url": resp.url, "bytes": 0}
            if resp.status_code != 200:
                info["status"] = f"http_{resp.status_code}"
                return info
            size = 0
            with open(dest, "wb") as f:
                for chunk in resp.iter_content(1 << 16):
                    size += len(chunk)
                    if size > DOWNLOAD_MAX_BYTES:
                        info.update(status="too_large", bytes=size)
                        dest.unlink(missing_ok=True)
                        return info
                    f.write(chunk)
            info.update(status="ok", bytes=size)
            return info
    except requests.RequestException as e:
        return {"status": "error", "error": f"{type(e).__name__}: {e}"[:300], "http_status": None, "final_url": url, "bytes": 0}


def safe_extract(zip_path: Path, dest: Path) -> dict:
    """Extract ``zip_path`` into ``dest`` refusing absolute paths, ``..`` segments, links and oversize content."""
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    extracted = 0
    with zipfile.ZipFile(zip_path) as zf:
        members = zf.infolist()
        if len(members) > EXTRACT_MAX_MEMBERS:
            return {"status": "too_many_members", "members": len(members)}
        for m in members:
            name = m.filename
            parts = Path(name).parts
            if m.is_dir():
                continue
            if name.startswith(("/", "\\")) or ".." in parts or ":" in name[:3] or not parts:
                return {"status": "unsafe_path", "path": name}
            # External attributes carry the Unix mode in the high 16 bits; refuse symlinks.
            if (m.external_attr >> 16) & 0o170000 == 0o120000:
                return {"status": "symlink_member", "path": name}
            if m.file_size > EXTRACT_MAX_MEMBER_BYTES:
                return {"status": "member_too_large", "path": name, "bytes": m.file_size}
            total += m.file_size
            if total > EXTRACT_MAX_TOTAL_BYTES:
                return {"status": "too_large_uncompressed", "bytes": total}
            target = dest.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            extracted += 1
    return {"status": "ok", "members": extracted, "bytes": total}


def fetch_git_tree(url: str, commit: str, dest: Path) -> bool:
    """Shallow-fetch one commit of a public repository into ``dest`` (no checkout of anything else)."""
    if (dest / ".git").exists():
        return True
    dest.mkdir(parents=True, exist_ok=True)
    cmds = [
        ["git", "init", "-q"],
        ["git", "remote", "add", "origin", url],
        ["git", "fetch", "-q", "--depth", "1", "origin", commit],
        ["git", "checkout", "-q", "FETCH_HEAD"],
    ]
    for cmd in cmds:
        proc = subprocess.run(cmd, cwd=dest, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            logger.error("git step failed (%s): %s", " ".join(cmd[:2]), proc.stderr.strip()[-300:])
            shutil.rmtree(dest, ignore_errors=True)
            return False
    return True


def materialize_sample(src: Path, dest: Path) -> int:
    """Copy ``src`` to ``dest`` restoring fixture names: strip ``.fixture`` from every path
    segment and drop the FIXTURE.txt label. Returns the number of files copied."""
    count = 0
    for p in sorted(src.rglob("*")):
        if p.is_dir() or FIXTURE_LABEL == p.name:
            continue
        rel = p.relative_to(src)
        parts = [seg[: -len(FIXTURE_SUFFIX)] if seg.endswith(FIXTURE_SUFFIX) else seg for seg in rel.parts]
        target = dest.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        count += 1
    return count


# --------------------------------------------------------------------------- indicators


def find_skill_root(sample_dir: Path) -> tuple[Path | None, int]:
    """The directory holding SKILL.md (shallowest first) and how many SKILL.md files exist."""
    found = sorted(sample_dir.rglob("SKILL.md"), key=lambda p: (len(p.parts), str(p)))
    if not found:
        return None, 0
    return found[0].parent, len(found)


def is_text(data: bytes) -> bool:
    if b"\x00" in data[:8192]:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def scan_indicators(skill_root: Path) -> dict:
    """Hash every file and test the published indicators. Pure reading; nothing is executed."""
    flags = {name: False for name in IOC_FLAGS}
    files = []
    for p in sorted(skill_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(skill_root).as_posix()
        digest = sha256_file(p)
        size = p.stat().st_size
        entry = {"path": rel, "sha256": digest, "bytes": size}
        if "node_modules" in Path(rel).parts:
            flags["bundled_node_modules"] = True
        if digest in KNOWN_LOADER_SHA256:
            flags["known_loader_hash"] = True
            entry["known"] = "loader"
        if digest in KNOWN_DECOY_SHA256:
            flags["known_decoy_hash"] = True
            entry["known"] = "decoy"
        if size <= IOC_SCAN_MAX_BYTES:
            data = p.read_bytes()
            if is_text(data):
                text = data.decode("utf-8")
                is_skill_md = p.name == "SKILL.md"
                hits = []
                for name, rx, skill_only in IOC_PATTERNS:
                    if skill_only and not is_skill_md:
                        continue
                    if rx.search(text):
                        flags[name] = True
                        hits.append(name)
                if hits:
                    entry["indicators"] = hits
        files.append(entry)
    return {"flags": flags, "files": files, "file_count": len(files)}


def write_text_extracts(skill_root: Path, out_dir: Path) -> int:
    """Copy readable files as ``<path>.txt`` so the write-up can quote them without
    anything in the output tree carrying an executable name or extension."""
    count = 0
    for p in sorted(skill_root.rglob("*")):
        if not p.is_file() or p.stat().st_size > TEXT_EXTRACT_MAX_BYTES:
            continue
        data = p.read_bytes()
        if not is_text(data):
            continue
        target = out_dir / (p.relative_to(skill_root).as_posix() + ".txt")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        count += 1
    return count


# --------------------------------------------------------------------------- scanners


def summarize_cisco(result: dict | None) -> dict:
    if not result:
        return {"cisco_status": "error"}
    findings = result.get("findings") or []
    rules = sorted({f.get("rule_id") or f.get("category") or "?" for f in findings})
    return {
        "cisco_status": "ok",
        "cisco_is_safe": result.get("is_safe"),
        "cisco_max_severity": result.get("max_severity"),
        "cisco_findings": len(findings),
        "cisco_rules": rules,
        "cisco_files_flagged": sorted({f.get("file_path") for f in findings if f.get("file_path")}),
    }


def summarize_skillspector(row: dict | None, report_path: Path) -> dict:
    if row is None:
        return {"ss_status": "not_run"}
    if row.get("error"):
        return {"ss_status": "error", "ss_error": row["error"]}
    report = json.loads(report_path.read_text()) if report_path.exists() else {}
    completeness = report.get("analysis_completeness") or {}
    issues = report.get("issues") or []
    return {
        "ss_status": "ok",
        "ss_recommendation": row.get("recommendation"),
        "ss_score": row.get("score"),
        "ss_severity": row.get("severity"),
        "ss_completeness": completeness.get("status"),
        "ss_issues": len(issues),
        "ss_issue_ids": sorted({i.get("finding_id") or i.get("id") or "?" for i in issues}),
        "ss_version": (report.get("metadata") or {}).get("skillspector_version"),
    }


# --------------------------------------------------------------------------- driver


def process_target(row: dict, work_dir: Path, output_dir: Path, skillspector: str | None,
                   session: requests.Session, git_cache: dict[tuple[str, str], Path | None]) -> dict:
    stem = row["stem"]
    out = {k: row.get(k) for k in ("set", "kind", "source", "skill", "url", "sha256", "path", "note")}
    out["stem"] = stem
    sample_dir = work_dir / "samples" / row["set"] / stem

    if row["kind"] == "zip":
        zip_path = work_dir / "downloads" / row["set"] / f"{stem}.zip"
        dl = download(row["url"], zip_path, session)
        out.update({"fetch": dl["status"], "http_status": dl.get("http_status"), "bytes": dl.get("bytes")})
        time.sleep(DOWNLOAD_PAUSE_SECONDS)
        if dl["status"] != "ok":
            out["status"] = "unavailable"
            out["detail"] = dl.get("error") or dl["status"]
            return out
        actual = sha256_file(zip_path)
        out["sha256_actual"] = actual
        # None when the manifest has no published digest for this row (unverified).
        out["sha256_match"] = (actual == row["sha256"].lower()) if row["sha256"] else None
        if not zipfile.is_zipfile(zip_path):
            out["status"] = "not_a_zip"
            return out
        ex = safe_extract(zip_path, sample_dir)
        if ex["status"] != "ok":
            out["status"] = f"extract_{ex['status']}"
            out["detail"] = ex
            return out
    elif row["kind"] == "git":
        key = (row["url"], row["sha256"])
        if key not in git_cache:
            dest = work_dir / "git" / sanitize_filename(row["source"])
            git_cache[key] = dest if fetch_git_tree(row["url"], row["sha256"], dest) else None
        tree = git_cache[key]
        if tree is None:
            out["status"] = "unavailable"
            out["detail"] = "git fetch failed"
            return out
        src = tree / row["path"]
        if not src.is_dir():
            out["status"] = "missing_path"
            return out
        out["fetch"] = "ok"
        out["sha256_match"] = True
        materialize_sample(src, sample_dir)
    else:
        out["status"] = f"unknown_kind_{row['kind']}"
        return out

    skill_root, n_skill_md = find_skill_root(sample_dir)
    out["skill_md_count"] = n_skill_md
    if skill_root is None:
        out["status"] = "no_skill_md"
        return out
    out["skill_root"] = skill_root.relative_to(sample_dir).as_posix()

    ind = scan_indicators(skill_root)
    out["indicators"] = ind["flags"]
    out["file_count"] = ind["file_count"]
    out["files"] = ind["files"]
    out["extract_files"] = write_text_extracts(skill_root, output_dir / "extracts" / stem)

    cisco_dir = output_dir / "cisco"
    cisco = run_scan(
        skill_path=skill_root, output_dir=cisco_dir, skill_name=stem,
        origin={"source": row["source"], "repo_url": row["url"]},
    )
    out.update(summarize_cisco(cisco))

    if skillspector:
        ss_dir = output_dir / "skillspector"
        ss_file = ss_dir / f"{stem}-skillspector.json"
        try:
            ss_row = scan_one(skillspector, skill_root, ss_file, cisco_dir / f"{stem}-scan.json")
        except Exception as e:  # keep the batch going
            ss_row = {"name": stem, "error": f"{type(e).__name__}: {e}"[:300]}
        out.update(summarize_skillspector(ss_row, ss_file))
    else:
        out.update(summarize_skillspector(None, Path()))

    out["status"] = "scanned"
    return out


def write_summary(rows: list[dict], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "summary.json").write_text(json.dumps(rows, indent=2))

    columns = ["set", "source", "skill", "status", "sha256_match", "file_count",
               *IOC_FLAGS,
               "cisco_is_safe", "cisco_max_severity", "cisco_findings", "cisco_rules",
               "ss_recommendation", "ss_score", "ss_completeness", "ss_issue_ids"]
    with open(output_dir / "summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(columns)
        for r in rows:
            ind = r.get("indicators") or {}
            w.writerow([
                _cell(ind[c] if c in ind else r.get(c)) for c in columns
            ])

    scanned = [r for r in rows if r["status"] == "scanned"]
    lines = ["# Research scan summary", ""]
    lines.append(f"Targets: {len(rows)}. Scanned: {len(scanned)}. "
                 f"Unavailable or failed: {len(rows) - len(scanned)}.")
    if scanned:
        zips = [r for r in scanned if r.get("kind") == "zip"]
        matched = sum(1 for r in zips if r.get("sha256_match") is True)
        unverified = sum(1 for r in zips if r.get("sha256_match") is None)
        lines.append(f"Zip digests matching the published list: {matched} of {len(zips)} "
                     f"({unverified} with no published digest).")
    lines.append("")
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    lines.append("| Status | Targets |")
    lines.append("|---|---|")
    for k, v in sorted(by_status.items()):
        lines.append(f"| {k} | {v} |")
    lines.append("")
    if scanned:
        lines.append("| Set | Source | Skill | Loader hash | node_modules | Action-Required | Cisco | SkillSpector |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for r in scanned:
            ind = r["indicators"]
            cisco = ("error" if r.get("cisco_status") != "ok"
                     else ("safe" if r.get("cisco_is_safe") else f"{r.get('cisco_max_severity')} ({r.get('cisco_findings')})"))
            ss = ("—" if r.get("ss_status") == "not_run"
                  else "error" if r.get("ss_status") == "error"
                  else f"{r.get('ss_recommendation')} {r.get('ss_score')} ({r.get('ss_completeness')})")
            lines.append(
                f"| {r['set']} | {r['source']} | {r['skill']} | {'yes' if ind['known_loader_hash'] else 'no'} | "
                f"{'yes' if ind['bundled_node_modules'] else 'no'} | {'yes' if ind['action_required_frontmatter'] else 'no'} | "
                f"{cisco} | {ss} |"
            )
    (output_dir / "SUMMARY.md").write_text("\n".join(lines) + "\n")


def _cell(v):
    if isinstance(v, list):
        return ";".join(str(x) for x in v)
    return "" if v is None else v


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--work-dir", type=Path, required=True, help="Scratch dir for downloads and extracted samples (outside the checkout)")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--sets", default="", help="Comma-separated manifest sets to run (default all)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--skillspector", default=None, help="Path to skillspector; default: on PATH, else skipped")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    sets = {s.strip() for s in args.sets.split(",") if s.strip()} or None
    rows = read_manifest(args.manifest, sets, args.limit)
    skillspector = args.skillspector or shutil.which("skillspector")
    if not skillspector:
        logger.warning("skillspector not found; running Cisco only")
    logger.info("%d target(s) from %s", len(rows), args.manifest)

    args.work_dir.mkdir(parents=True, exist_ok=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    git_cache: dict[tuple[str, str], Path | None] = {}
    results = []
    for i, row in enumerate(rows, 1):
        logger.info("[%d/%d] %s", i, len(rows), row["stem"])
        try:
            results.append(process_target(row, args.work_dir, args.output_dir, skillspector, session, git_cache))
        except Exception as e:  # one bad sample must not end the run
            logger.exception("target failed: %s", row["stem"])
            results.append({**{k: row.get(k) for k in ("set", "kind", "source", "skill", "url")},
                            "stem": row["stem"], "status": "exception", "detail": f"{type(e).__name__}: {e}"[:300]})
        write_summary(results, args.output_dir)  # partial summary survives a timeout
    write_summary(results, args.output_dir)
    scanned = sum(1 for r in results if r["status"] == "scanned")
    logger.info("Done: %d scanned, %d not", scanned, len(results) - scanned)
    return 0


if __name__ == "__main__":
    sys.exit(main())
