"""把 exe_app.py 打成 Windows 可执行文件，产出配置里的探针。

优先用 PyInstaller 真编译（产出 dist/meeting_client.exe）；
没有 PyInstaller 或不在 Windows 时，退到"同参数启动解释器+源码"的探针，
报告会如实标注这次用的是编译产物还是源码探针，两者走的是同一条进程协议。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = ROOT / "configs/subjects/meeting/exe_app.py"
OUT = ROOT / "configs/subjects/meeting/exe_probe.json"
FIXED_OUT = ROOT / "configs/subjects/meeting/exe_probe_fixed.json"


def build(app: Path, out: Path) -> str:
    pyinstaller = shutil.which("pyinstaller") or shutil.which("pyinstaller.exe")
    mode = "source-probe"
    argv = [sys.executable, str(app), "--one", "{cmd}", "{login}"]
    if pyinstaller:
        proc = subprocess.run([pyinstaller, "--onefile", "--name", app.stem,
                               "--distpath", str(ROOT / "dist"), "--workpath",
                               str(ROOT / "build"), "--specpath", str(ROOT / "build"),
                               str(app)], capture_output=True, text=True)
        exe = ROOT / "dist" / (f"{app.stem}.exe" if sys.platform.startswith("win")
                               else app.stem)
        if proc.returncode == 0 and exe.exists():
            arg = str(exe.resolve())
            mode = "exe" if arg.lower().endswith(".exe") else "binary"
            argv = [arg, "--one", "{cmd}", "{login}"]
    out.write_text(json.dumps({"mode": mode, "argv": argv, "app": str(app.relative_to(ROOT))},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"探针已写入 {out.relative_to(ROOT)}：mode={mode}")
    return mode


def main() -> int:
    build(APP, OUT)
    fixed = ROOT / "configs/subjects/meeting/exe_app_fixed.py"
    if fixed.exists():
        build(fixed, FIXED_OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
