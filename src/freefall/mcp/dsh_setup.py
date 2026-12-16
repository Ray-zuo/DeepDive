"""One-command, idempotent DeepSeek Harness (`dsh`) configurator for Freefall Fast Desktop MCP.

Automatically locates `$DSH_HOME` (default `~/.dsh`), discovers existing DSH
profiles (`profiles/<name>/cordis.patch.yml`), safely injects or updates the
`@deepseek-ai/dsh-mcp-client` stdio block for `freefall_desktop` without
disturbing existing plugins, comments, or custom `!!js` YAML tags, backs up
existing files, and runs a live MCP stdio handshake verification.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MARKER_START = "# >>> freefall-fast-desktop >>>"
MARKER_END = "# <<< freefall-fast-desktop <<<"
PLUGIN_ID = "mcp-freefall-desktop"
SERVER_NAME = "freefall_desktop"


@dataclass
class PatchResult:
    path: Path
    action: str  # created | updated | unchanged | removed | dry-run
    backup: Path | None = None


def project_root() -> Path:
    """Resolve the repository root containing `src/freefall`."""
    return Path(__file__).resolve().parents[3]


def resolve_python_exe(root: Path | None = None) -> Path:
    """Prefer the project's `.venv` Python, falling back to `sys.executable`."""
    base = root or project_root()
    candidates = [
        base / ".venv" / "Scripts" / "python.exe",
        base / ".venv" / "bin" / "python",
    ]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    return Path(sys.executable).resolve()


def resolve_dsh_home(dsh_home: str | Path | None = None) -> Path:
    if dsh_home:
        return Path(dsh_home).expanduser().resolve()
    env = os.environ.get("DSH_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".dsh").resolve()


def _yaml_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_dsh_patch_block(
    *,
    python_exe: Path,
    src_dir: Path,
    server_name: str = SERVER_NAME,
    plugin_id: str = PLUGIN_ID,
    dry_run_mcp: bool = False,
    max_edge: int = 960,
) -> str:
    """Render a valid Cordis `cordis.patch.yml` `- insert:` block wrapped in markers."""
    args = ["-m", "freefall.mcp.fast_win", "--max-edge", str(max_edge)]
    if dry_run_mcp:
        args.append("--dry-run")
    args_yaml = "\n".join(f"          - {_yaml_single_quote(a)}" for a in args)
    return (
        f"{MARKER_START}\n"
        f"- insert:\n"
        f"    - id: {plugin_id}\n"
        f"      name: '@deepseek-ai/dsh-mcp-client'\n"
        f"      config:\n"
        f"        serverName: {server_name}\n"
        f"        transport: stdio\n"
        f"        command: {_yaml_single_quote(str(python_exe))}\n"
        f"        args:\n"
        f"{args_yaml}\n"
        f"        env:\n"
        f"          PYTHONPATH: {_yaml_single_quote(str(src_dir))}\n"
        f"{MARKER_END}\n"
    )


_MARKED_BLOCK_RE = re.compile(
    rf"{re.escape(MARKER_START)}\r?\n.*?{re.escape(MARKER_END)}\r?\n?",
    re.S,
)


def merge_patch_content(existing: str, block: str) -> str:
    """Idempotently insert or replace our marked block while preserving all other YAML/tags."""
    normalized = existing.replace("\r\n", "\n")
    if _MARKED_BLOCK_RE.search(normalized):
        # Use a callable replacement so Windows backslashes (e.g. C:\Users\...) are never parsed as regex escapes.
        updated = _MARKED_BLOCK_RE.sub(lambda _m: block, normalized, count=1)
        return updated if updated.endswith("\n") else updated + "\n"

    stripped = normalized.rstrip()
    if not stripped:
        return block
    return stripped + "\n\n" + block


def remove_patch_content(existing: str) -> str:
    """Remove our marked block cleanly while keeping every other line untouched."""
    normalized = existing.replace("\r\n", "\n")
    if not _MARKED_BLOCK_RE.search(normalized):
        return normalized
    cleaned = _MARKED_BLOCK_RE.sub("", normalized).strip()
    return (cleaned + "\n") if cleaned else ""


def discover_patch_targets(
    dsh_home: Path,
    *,
    profile: str | None = None,
    include_global: bool = False,
) -> list[Path]:
    """Find target `cordis.patch.yml` file(s) under `$DSH_HOME`."""
    targets: list[Path] = []
    if profile:
        targets.append(dsh_home / "profiles" / profile / "cordis.patch.yml")
    else:
        profiles_dir = dsh_home / "profiles"
        if profiles_dir.is_dir():
            for child in sorted(profiles_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    targets.append(child / "cordis.patch.yml")
        if not targets:
            # Default DSH web profile when no profiles exist yet.
            targets.append(dsh_home / "profiles" / "web" / "cordis.patch.yml")
    if include_global:
        global_patch = dsh_home / "cordis.patch.yml"
        if global_patch not in targets:
            targets.append(global_patch)
    return targets


def apply_patch_file(path: Path, block: str, *, dry_run: bool = False, uninstall: bool = False) -> PatchResult:
    """Write or remove the Freefall MCP block in one `cordis.patch.yml` file."""
    existed = path.is_file()
    original = path.read_text(encoding="utf-8") if existed else ""

    if uninstall:
        if not existed:
            return PatchResult(path, "unchanged")
        updated = remove_patch_content(original)
        if updated == original.replace("\r\n", "\n"):
            return PatchResult(path, "unchanged")
        if dry_run:
            return PatchResult(path, "dry-run")
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, backup)
        path.write_text(updated, encoding="utf-8", newline="\n")
        return PatchResult(path, "removed", backup=backup)

    updated = merge_patch_content(original, block)
    if existed and updated == original.replace("\r\n", "\n"):
        return PatchResult(path, "unchanged")
    if dry_run:
        return PatchResult(path, "dry-run")

    backup: Path | None = None
    path.parent.mkdir(parents=True, exist_ok=True)
    if existed and original.strip():
        backup = path.with_suffix(path.suffix + ".bak")
        shutil.copy2(path, backup)
    path.write_text(updated, encoding="utf-8", newline="\n")
    return PatchResult(path, "updated" if existed else "created", backup=backup)


def verify_mcp_stdio(python_exe: Path, src_dir: Path, timeout_s: float = 10.0) -> tuple[bool, list[str], str]:
    """Spawn the MCP server in `--dry-run` mode and verify real MCP `initialize` + `tools/list`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        [str(python_exe), "-m", "freefall.mcp.fast_win", "--dry-run"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "dsh-setup-verify", "version": "1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n")
        proc.stdin.flush()

        line1 = proc.stdout.readline()
        line2 = proc.stdout.readline()
        if not line1 or not line2:
            err = proc.stderr.read() if proc.stderr else ""
            return False, [], f"MCP server exited before responding: {err[:300]}"
        resp1 = json.loads(line1)
        resp2 = json.loads(line2)
        if "error" in resp1 or "error" in resp2:
            return False, [], f"MCP error: {resp1.get('error') or resp2.get('error')}"
        tools = [t["name"] for t in resp2.get("result", {}).get("tools", [])]
        return len(tools) >= 7, tools, "ok"
    except Exception as exc:
        return False, [], f"{type(exc).__name__}: {exc}"
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=min(3.0, timeout_s))
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def setup_dsh(
    *,
    dsh_home: str | Path | None = None,
    profile: str | None = None,
    include_global: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    verify: bool = True,
    dry_run_mcp: bool = False,
    max_edge: int = 960,
    root: Path | None = None,
) -> dict:
    """Run the full idempotent DeepSeek Harness MCP setup and return a structured report."""
    repo = (root or project_root()).resolve()
    src_dir = (repo / "src").resolve()
    python_exe = resolve_python_exe(repo)
    home = resolve_dsh_home(dsh_home)

    block = render_dsh_patch_block(
        python_exe=python_exe,
        src_dir=src_dir,
        dry_run_mcp=dry_run_mcp,
        max_edge=max_edge,
    )
    targets = discover_patch_targets(home, profile=profile, include_global=include_global)
    results = [apply_patch_file(t, block, dry_run=dry_run, uninstall=uninstall) for t in targets]

    verified = None
    tools: list[str] = []
    verify_detail = ""
    if verify and not uninstall:
        verified, tools, verify_detail = verify_mcp_stdio(python_exe, src_dir)

    dsh_bin = shutil.which("dsh")
    return {
        "ok": (verified is not False),
        "dsh_home": str(home),
        "dsh_cli_found": bool(dsh_bin),
        "dsh_cli_path": dsh_bin,
        "python": str(python_exe),
        "src_dir": str(src_dir),
        "server_name": SERVER_NAME,
        "plugin_id": PLUGIN_ID,
        "results": [
            {"path": str(r.path), "action": r.action, "backup": str(r.backup) if r.backup else None}
            for r in results
        ],
        "verified": verified,
        "tools": [f"mcp__{SERVER_NAME}__{t}" for t in tools],
        "verify_detail": verify_detail,
        "patch_yaml": block,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="freefall-dsh-setup",
        description="One-command DeepSeek Harness (dsh) setup for Freefall Fast Windows Desktop MCP",
    )
    p.add_argument("--dsh-home", help="override DSH_HOME (default: $DSH_HOME or ~/.dsh)")
    p.add_argument("--profile", help="target one DSH profile name (default: all existing profiles, or 'web')")
    p.add_argument("--global", dest="include_global", action="store_true", help="also patch $DSH_HOME/cordis.patch.yml")
    p.add_argument("--dry-run", action="store_true", help="preview changes without writing files")
    p.add_argument("--dry-run-mcp", action="store_true", help="configure MCP server to start in --dry-run mode")
    p.add_argument("--max-edge", type=int, default=960, help="default max screenshot edge in px (default: 960)")
    p.add_argument("--uninstall", action="store_true", help="remove Freefall MCP block from DSH patch files")
    p.add_argument("--no-verify", action="store_true", help="skip live MCP stdio handshake check")
    p.add_argument("--json", dest="as_json", action="store_true", help="output machine-readable JSON report")
    args = p.parse_args(argv)

    report = setup_dsh(
        dsh_home=args.dsh_home,
        profile=args.profile,
        include_global=args.include_global,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
        verify=not args.no_verify,
        dry_run_mcp=args.dry_run_mcp,
        max_edge=args.max_edge,
    )

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    print("=== Freefall Fast Desktop MCP -> DeepSeek Harness (dsh) Setup ===")
    print(f"DSH_HOME : {report['dsh_home']}")
    print(f"Python   : {report['python']}")
    print(f"Server   : {report['server_name']} (plugin id: {report['plugin_id']})")
    for r in report["results"]:
        bak = f" (backup: {r['backup']})" if r["backup"] else ""
        print(f"  [{r['action']:>9}] {r['path']}{bak}")
    if report["verified"] is True:
        print(f"Verify   : OK ({len(report['tools'])} tools ready)")
        for name in report["tools"]:
            print(f"  - {name}")
    elif report["verified"] is False:
        print(f"Verify   : FAILED ({report['verify_detail']})", file=sys.stderr)
    if not args.uninstall and not args.dry_run:
        print("\nNext step: restart `dsh` / `dsh web` (or run `dsh --profile web --dump-config` to inspect).")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
