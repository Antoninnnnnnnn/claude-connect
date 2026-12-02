#!/usr/bin/env python3
"""Build a Claude skill ZIP; --personal uses the ignored, configured local guide."""

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ecoledirecte"))

from skill_package import build_package, personalize_guide, write_private


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--personal", action="store_true")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    output = (
        args.output_dir
        or ROOT
        / (
            "ecoledirecte-skill.local"
            if args.personal
            else "ecoledirecte-skill-template.local"
        )
    ).resolve()
    if output == ROOT:
        parser.error("Use a dedicated output directory")
    guide_path = ROOT / (
        "LLM_ECOLEDIRECTE_USAGE.local.md"
        if args.personal
        else "LLM_ECOLEDIRECTE_USAGE.md"
    )
    if args.personal:
        if subprocess.run(
            ["git", "check-ignore", "-q", str(guide_path)], cwd=ROOT, check=False
        ).returncode:
            parser.error("The personal guide must be ignored by Git")
        if (
            output.is_relative_to(ROOT)
            and subprocess.run(
                ["git", "check-ignore", "-q", str(output)], cwd=ROOT, check=False
            ).returncode
        ):
            parser.error(
                "Personal outputs inside the repository must be ignored, for example a *.local directory"
            )
    guide = guide_path.read_text()
    if args.personal:
        guide = personalize_guide(
            (ROOT / "LLM_ECOLEDIRECTE_USAGE.md").read_text(), guide
        )
    folder, archive = build_package(
        guide,
        (ROOT / "ecoledirecte/estimated_average.jq").read_text(),
        output,
    )
    if args.personal:
        write_private(guide_path, guide)
    print(f"Skill folder: {folder}")
    print(f"ZIP: {archive}")
    print(f"SKILL.md: {(folder / 'SKILL.md').stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
