"""轻量版本号同步工具：python scripts/bump_version.py 1.0.1 "修复说明" """

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_PY = ROOT / "src" / "version.py"
PYPROJECT = ROOT / "pyproject.toml"
CHANGELOG = ROOT / "CHANGELOG.md"

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def main() -> int:
    if len(sys.argv) < 2 or not _SEMVER_RE.match(sys.argv[1].strip()):
        print('用法: python scripts/bump_version.py <X.Y.Z> ["本次更新说明"]')
        return 1

    new_ver = sys.argv[1].strip()
    note = sys.argv[2].strip() if len(sys.argv) >= 3 else "日常迭代优化"
    today = dt.date.today().isoformat()

    # 1. 更新 src/version.py
    vtxt = VERSION_PY.read_text(encoding="utf-8")
    vtxt_new, n1 = re.subn(r'__version__\s*=\s*"[^"]+"', f'__version__ = "{new_ver}"', vtxt)
    if n1 != 1:
        raise RuntimeError("未能更新 src/version.py 中的 __version__")
    VERSION_PY.write_text(vtxt_new, encoding="utf-8")

    # 2. 更新 pyproject.toml
    ptxt = PYPROJECT.read_text(encoding="utf-8")
    ptxt_new, n2 = re.subn(r'(?m)^version\s*=\s*"[^"]+"', f'version = "{new_ver}"', ptxt, count=1)
    if n2 != 1:
        raise RuntimeError("未能更新 pyproject.toml 中的 version")
    PYPROJECT.write_text(ptxt_new, encoding="utf-8")

    # 3. 插入 CHANGELOG.md 顶部
    ctxt = CHANGELOG.read_text(encoding="utf-8")
    entry = f"## [{new_ver}] - {today}\n\n- {note}\n\n"
    marker = "## ["
    idx = ctxt.find(marker)
    if idx != -1:
        ctxt_new = ctxt[:idx] + entry + ctxt[idx:]
    else:
        ctxt_new = ctxt.rstrip() + "\n\n" + entry
    CHANGELOG.write_text(ctxt_new, encoding="utf-8")

    print(f"已同步更新版本号至 v{new_ver}（src/version.py, pyproject.toml, CHANGELOG.md）")
    print(f'建议提交命令: git add -A && git commit -m "chore: release v{new_ver} - {note}" && git tag -a v{new_ver} -m "v{new_ver}" && git push origin main --tags')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
