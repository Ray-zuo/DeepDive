"""Tests for one-command DeepSeek Harness (`dsh`) MCP configurator."""
from __future__ import annotations

from pathlib import Path

import yaml

from freefall.cli import build_parser
from freefall.mcp.dsh_setup import (
    MARKER_END,
    MARKER_START,
    PLUGIN_ID,
    SERVER_NAME,
    discover_patch_targets,
    merge_patch_content,
    remove_patch_content,
    render_dsh_patch_block,
    setup_dsh,
)


def test_render_dsh_patch_block_is_valid_yaml():
    block = render_dsh_patch_block(
        python_exe=Path(r"C:\repo\freefall - MCP\.venv\Scripts\python.exe"),
        src_dir=Path(r"C:\repo\freefall - MCP\src"),
        max_edge=960,
    )
    parsed = yaml.safe_load(block)
    assert isinstance(parsed, list) and len(parsed) == 1
    inserted = parsed[0]["insert"][0]
    assert inserted["id"] == PLUGIN_ID
    assert inserted["name"] == "@deepseek-ai/dsh-mcp-client"
    cfg = inserted["config"]
    assert cfg["serverName"] == SERVER_NAME
    assert cfg["transport"] == "stdio"
    assert cfg["command"].endswith("python.exe")
    assert cfg["args"] == ["-m", "freefall.mcp.fast_win", "--max-edge", "960"]
    assert cfg["env"]["PYTHONPATH"].endswith("src")


def test_merge_preserves_existing_plugins_comments_and_js_tags_and_is_idempotent():
    existing = (
        "# user custom DSH plugins\n"
        "- insert:\n"
        "    - id: mcp-github\n"
        "      name: '@deepseek-ai/dsh-mcp-client'\n"
        "      config:\n"
        "        serverName: github\n"
        "        transport: stdio\n"
        "        command: npx\n"
        "        args: ['-y', '@modelcontextprotocol/server-github']\n"
        "        env:\n"
        "          GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN\n"
    )
    block1 = render_dsh_patch_block(python_exe=Path(r"C:\py1.exe"), src_dir=Path(r"C:\src1"))
    merged1 = merge_patch_content(existing, block1)
    assert "GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN" in merged1
    assert "# user custom DSH plugins" in merged1
    assert merged1.count(MARKER_START) == 1 and merged1.count(MARKER_END) == 1

    # Idempotent re-run with updated python path replaces in-place without duplicating.
    block2 = render_dsh_patch_block(python_exe=Path(r"C:\py2.exe"), src_dir=Path(r"C:\src2"))
    merged2 = merge_patch_content(merged1, block2)
    assert "C:\\py2.exe" in merged2 and "C:\\py1.exe" not in merged2
    assert merged2.count(MARKER_START) == 1
    assert "GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN" in merged2

    # Clean removal restores original content intact.
    removed = remove_patch_content(merged2)
    assert MARKER_START not in removed and PLUGIN_ID not in removed
    assert "GITHUB_TOKEN: !!js process.env.GITHUB_TOKEN" in removed


def test_setup_dsh_discovers_profiles_backs_up_and_verifies_mcp(tmp_path):
    dsh_home = tmp_path / ".dsh"
    web_dir = dsh_home / "profiles" / "web"
    cli_dir = dsh_home / "profiles" / "cli"
    web_dir.mkdir(parents=True)
    cli_dir.mkdir(parents=True)
    existing_web = web_dir / "cordis.patch.yml"
    existing_web.write_text("- insert:\n    - id: schedule\n      name: '@deepseek-ai/dsh-schedule'\n", encoding="utf-8")

    # Dry-run writes nothing.
    rep_dry = setup_dsh(dsh_home=dsh_home, dry_run=True, verify=False)
    assert rep_dry["ok"] is True
    assert all(r["action"] == "dry-run" for r in rep_dry["results"])
    assert not (cli_dir / "cordis.patch.yml").exists()

    # Real run patches both existing profiles, backs up web, and verifies real MCP stdio handshake!
    rep = setup_dsh(dsh_home=dsh_home, verify=True)
    assert rep["ok"] is True
    assert rep["verified"] is True
    assert "mcp__freefall_desktop__desktop_state" in rep["tools"]
    assert "mcp__freefall_desktop__desktop_act" in rep["tools"]
    assert "mcp__freefall_desktop__desktop_textbox" in rep["tools"]
    assert "mcp__freefall_desktop__desktop_draw" in rep["tools"]
    assert len(rep["tools"]) == 9

    by_name = {Path(r["path"]).parent.name: r for r in rep["results"]}
    assert by_name["web"]["action"] == "updated" and by_name["web"]["backup"] is not None
    assert by_name["cli"]["action"] == "created"
    assert "@deepseek-ai/dsh-schedule" in existing_web.read_text(encoding="utf-8")
    assert PLUGIN_ID in existing_web.read_text(encoding="utf-8")

    # Second run is unchanged (idempotent).
    rep2 = setup_dsh(dsh_home=dsh_home, verify=False)
    assert all(r["action"] == "unchanged" for r in rep2["results"])

    # Uninstall cleans our block cleanly while preserving user's schedule plugin.
    rep_rm = setup_dsh(dsh_home=dsh_home, uninstall=True, verify=False)
    assert all(r["action"] == "removed" for r in rep_rm["results"])
    assert PLUGIN_ID not in existing_web.read_text(encoding="utf-8")
    assert "@deepseek-ai/dsh-schedule" in existing_web.read_text(encoding="utf-8")


def test_discover_patch_targets_defaults_to_web_when_empty(tmp_path):
    targets = discover_patch_targets(tmp_path / ".dsh")
    assert targets == [tmp_path / ".dsh" / "profiles" / "web" / "cordis.patch.yml"]


def test_cli_setup_dsh_flag_parses():
    args = build_parser().parse_args(["fast-mcp", "--setup-dsh", "--profile", "web"])
    assert args.cmd == "fast-mcp" and args.setup_dsh is True and args.profile == "web"
