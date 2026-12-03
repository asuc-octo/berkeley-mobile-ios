#!/usr/bin/env python3
"""
Render the GitHub tracking-issue body (or a short run comment) for a
scheduled map_sync run. Used by .github/workflows/map-sync.yml.

  python3 ci_summary.py body    runs/  --run-url URL --run-id ID > body.md
  python3 ci_summary.py comment runs/  --run-url URL --run-id ID > comment.md

Reads report.json, report.md and changeset.json from the given directory.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

MAX_BODY = 60_000  # GitHub caps issue bodies at 65,536 characters


def changeset_counts(cs: dict) -> dict[str, int]:
    return {k: len(cs.get(k, [])) for k in ("delete", "update", "add", "skipped")}


def plan_table(cs: dict) -> list[str]:
    c = Counter((op["tag"], kind) for kind in ("delete", "update", "add") for op in cs.get(kind, []))
    if not c:
        return ["_No `Map Marker` changes proposed._"]
    tags = sorted({t for t, _ in c})
    rows = ["| Category | Remove | Update | Add |", "|---|---|---|---|"]
    rows += [f"| {t} | {c.get((t, 'delete'), '')} | {c.get((t, 'update'), '')} | {c.get((t, 'add'), '')} |"
             for t in tags]
    return rows


def apply_cmd(run_id: str) -> str:
    return f"gh workflow run map-sync.yml -f apply_run_id={run_id}"


def body(d: Path, run_url: str, run_id: str) -> str:
    rep = json.loads((d / "report.json").read_text())
    cs = json.loads((d / "changeset.json").read_text())
    md = (d / "report.md").read_text()
    n = changeset_counts(cs)
    out = [
        "<!-- map-sync tracking issue: this body is rewritten by every scheduled run -->",
        f"Latest run: [{rep['generated_at']}]({run_url}) (run id `{run_id}`)",
        "",
    ]
    if rep.get("source_errors"):
        out += ["> [!WARNING]",
                "> Some sources failed, so their categories were not checked this run: "
                + ", ".join(f"`{k}`" for k in rep["source_errors"]), ""]
    out += ["## Proposed `Map Marker` change set", ""] + plan_table(cs) + [""]
    if n["delete"] + n["update"] + n["add"]:
        out += [
            "Review the findings below (and `changeset.json` in the run's artifact). To write this exact change set:",
            "",
            "```bash",
            apply_cmd(run_id),
            "```",
            "",
            "or **Actions → Map sync → Run workflow** with `apply_run_id` = "
            f"`{run_id}`. Add `-f dry_run=true` to only back up, check and print the plan.",
            "",
        ]
    if n["skipped"]:
        out += [f"{n['skipped']} findings (dining metadata, entries without coordinates) need a manual fix; "
                "they are listed under `skipped` in `changeset.json`.", ""]
    out += ["<details><summary>Full report</summary>", "", md.replace("# Map data sync report", "### Map data sync report", 1)]
    text = "\n".join(out)
    tail = "\n</details>\n"
    if len(text) + len(tail) > MAX_BODY:
        text = text[: MAX_BODY - 200] + "\n\n…truncated. Download the `map-sync-report` artifact for the full report.\n"
    return text + tail


def comment(d: Path, run_url: str, run_id: str) -> str:
    rep = json.loads((d / "report.json").read_text())
    cs = json.loads((d / "changeset.json").read_text())
    n = changeset_counts(cs)
    if not (n["delete"] + n["update"] + n["add"]) and not rep.get("source_errors"):
        return ""  # nothing new to act on: don't ping issue subscribers
    kinds = Counter(f["kind"] for f in rep["findings"])
    lines = [f"Map sync [{rep['generated_at']}]({run_url}): "
             f"{n['delete']} to remove, {n['update']} to update, {n['add']} to add "
             f"({kinds.get('lint', 0)} lint findings)."]
    if rep.get("source_errors"):
        lines.append("Failed sources: " + ", ".join(f"`{k}`" for k in rep["source_errors"]) + ".")
    if n["delete"] + n["update"] + n["add"]:
        lines += ["", "```bash", apply_cmd(run_id), "```"]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("body", "comment"))
    ap.add_argument("dir", type=Path)
    ap.add_argument("--run-url", required=True)
    ap.add_argument("--run-id", required=True)
    a = ap.parse_args()
    fn = body if a.mode == "body" else comment
    sys.stdout.write(fn(a.dir, a.run_url, a.run_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
