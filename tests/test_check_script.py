import os
import shutil
import subprocess
from pathlib import Path


def test_check_script_keeps_both_uv_calls_on_scratch(tmp_path):
    source = Path(__file__).resolve().parents[1]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(source / "scripts/check.sh", scripts / "check.sh")
    # The macOS preflight imports the project's volume verifier.
    (tmp_path / "src").symlink_to(source / "src", target_is_directory=True)
    scratch = tmp_path / "scratch with spaces"
    scratch.mkdir()
    tools = tmp_path / ".venv/bin"
    tools.mkdir(parents=True)
    for name in ("python", "ruff", "uv"):
        tool = tools / name
        command = 'printf "%s:%s\\n" "$1" "$UV_CACHE_DIR" >> calls' if name == "uv" else "exit 0"
        tool.write_text(f"#!/bin/sh\n{command}\n")
        tool.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "TMPDIR": str(scratch),
        "UV_CACHE_DIR": str(tmp_path / "unrelated"),
    }
    subprocess.run(["sh", "scripts/check.sh"], cwd=tmp_path, env=env, check=True)
    cache = scratch.resolve() / "simqueue-uv-cache"
    assert (tmp_path / "calls").read_text().splitlines() == [f"sync:{cache}", f"build:{cache}"]

    env.pop("TMPDIR")
    result = subprocess.run(["sh", "scripts/check.sh"], check=False, cwd=tmp_path, env=env)
    assert result.returncode != 0
    assert len((tmp_path / "calls").read_text().splitlines()) == 2
