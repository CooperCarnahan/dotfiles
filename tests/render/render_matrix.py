#!/usr/bin/env python3
"""Render every template chezmoi would deploy on each target platform, then
check that the output parses.

CI can only boot Debian and Arch containers, so macOS, Windows and Omarchy
templates otherwise go unchecked until a real machine applies them. This
renders them all from any Linux host: --override-data fakes the platform, so
`chezmoi managed` lists exactly the files that platform would get (its
.chezmoiignore included), and each template among them is executed.

Output is validated by target type: TOML, JSON (JSONC accepted), shell
(`bash -n`), PowerShell (parsed when pwsh is installed) and nushell (`nu-check`
when nu is installed). Anything else only has to render. Modify templates are
skipped (they need the live target on stdin); the Claude settings object they
merge is rendered on its own instead.

Usage: tests/render/render_matrix.py [target ...]   (default: every target)
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

LINUX = {"os": "linux", "arch": "amd64"}
TARGETS = {
    "omarchy": {**LINUX, "osRelease": {"id": "omarchy", "idLike": "arch"}},
    "arch": {**LINUX, "osRelease": {"id": "arch", "idLike": ""}},
    "debian": {**LINUX, "osRelease": {"id": "debian", "idLike": ""}},
    "ubuntu": {**LINUX, "osRelease": {"id": "ubuntu", "idLike": "debian"}},
    "macos-arm64": {"os": "darwin", "arch": "arm64", "osRelease": {}},
    "macos-amd64": {"os": "darwin", "arch": "amd64", "osRelease": {}},
    "windows": {"os": "windows", "arch": "amd64", "osRelease": {}},
}
# Which targets also render with work = true (the only data key that changes
# what a template emits on every OS).
WORK_TARGETS = {"debian", "macos-arm64", "windows"}


def data_for(chezmoi: dict, work: bool) -> dict:
    """Mirror the [data] block .chezmoi.toml.tmpl writes, with prompts at defaults."""
    rid = chezmoi["osRelease"].get("id")
    osid = f"{chezmoi['os']}-{rid}" if rid else chezmoi["os"]
    return {
        "chezmoi": chezmoi,
        "osid": osid,
        "work": work,
        "windowsTweaks": False,
        "removeApps": False,
        "sshServer": False,
        "sshAuthorizedKey": "",
    }


def jsonc(text: str):
    text = re.sub(r"(?m)^\s*//.*\n", "", text)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    return json.loads(text)


def check_shell(text: str) -> str | None:
    r = subprocess.run(["bash", "-n"], input=text, capture_output=True, text=True)
    return r.stderr.strip() or None if r.returncode else None


def check_ps1(text: str) -> str | None:
    if not shutil.which("pwsh"):
        return None
    script = (
        "$e=$null; [void][System.Management.Automation.Language.Parser]::ParseInput("
        "[Console]::In.ReadToEnd(), [ref]$null, [ref]$e); "
        "if ($e) { $e | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    r = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", script],
        input=text, capture_output=True, text=True,
    )
    return (r.stdout + r.stderr).strip() or "parse error" if r.returncode else None


def check_nu(text: str, tmp: Path) -> str | None:
    if not shutil.which("nu"):
        return None
    f = tmp / "check.nu"
    f.write_text(text)
    r = subprocess.run(["nu", "-n", "-c", f"nu-check '{f}'"], capture_output=True, text=True)
    return (r.stdout + r.stderr).strip() or "parse error" if r.returncode else None


def validate(target_name: str, text: str, tmp: Path) -> str | None:
    if not text.strip():
        return None  # rendered empty on purpose (platform-gated file or script)
    try:
        if target_name.endswith(".toml"):
            tomllib.loads(text)
        elif target_name.endswith(".json"):
            jsonc(text)
        elif target_name.endswith(".sh"):
            return check_shell(text)
        elif target_name.endswith(".ps1"):
            return check_ps1(text)
        elif target_name.endswith(".nu"):
            return check_nu(text, tmp)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        return f"{type(e).__name__}: {e}"
    return None


def target_name(source_rel: str) -> str:
    """Strip chezmoi attribute prefixes/suffixes down to the deployed name."""
    name = Path(source_rel).name.removesuffix(".tmpl")
    prefixes = ("run_", "once_", "onchange_", "before_", "after_", "create_",
                "modify_", "private_", "readonly_", "executable_", "empty_",
                "encrypted_", "exact_", "symlink_", "dot_")
    changed = True
    while changed:
        changed = False
        for p in prefixes:
            if name.startswith(p):
                name = name[len(p):]
                changed = True
    return name


def main(argv: list[str]) -> int:
    names = argv or list(TARGETS)
    unknown = [n for n in names if n not in TARGETS]
    if unknown:
        print(f"unknown target(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    failures = 0
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        config = tmp / "chezmoi.toml"
        config.write_text("")
        base = ["chezmoi", "--no-tty", "--source", str(REPO), "--config", str(config),
                "--persistent-state", str(tmp / "state.boltdb")]

        for name in names:
            for work in (False, True) if name in WORK_TARGETS else (False,):
                label = name + (" (work)" if work else "")
                override = ["--override-data", json.dumps(data_for(TARGETS[name], work))]

                listed = subprocess.run(
                    base + ["managed", "--path-style", "source-relative",
                            "--include", "files,scripts"] + override,
                    capture_output=True, text=True,
                )
                if listed.returncode:
                    print(f"FAIL {label}: chezmoi managed: {listed.stderr.strip()}")
                    failures += 1
                    continue

                sources = [s for s in listed.stdout.splitlines() if s.endswith(".tmpl")]
                jobs = [(s, (REPO / s).read_text()) for s in sources
                        if not target_name(s).startswith("modify_")
                        and "modify_" not in Path(s).name]
                jobs.append(("claude-settings.json",
                             '{{ includeTemplate "claude-settings.json" . }}'))

                bad = 0
                for source, template in jobs:
                    r = subprocess.run(base + ["execute-template"] + override,
                                       input=template, capture_output=True, text=True)
                    if r.returncode:
                        err = r.stderr.strip()
                    else:
                        err = validate(target_name(source), r.stdout, tmp)
                    if err:
                        bad += 1
                        print(f"FAIL {label}: {source}\n    {err.replace(chr(10), chr(10) + '    ')}")
                failures += bad
                print(f"{'ok  ' if not bad else 'FAIL'} {label}: {len(jobs)} templates rendered")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
