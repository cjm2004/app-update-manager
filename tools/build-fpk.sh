#!/bin/bash
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
OUT="$ROOT/fnos-update-manager.fpk"
if [ -x "$ROOT/tools/fnpack-1.2.3.exe" ]; then
  FNPACK="$ROOT/tools/fnpack-1.2.3.exe"
elif command -v fnpack >/dev/null 2>&1; then
  FNPACK="$(command -v fnpack)"
else
  echo "未找到 fnpack 1.2.3，请先按 fnOS 官方文档安装 fnpack。" >&2
  exit 1
fi
cd "$ROOT"
chmod +x cmd/main cmd/install_init cmd/install_callback cmd/upgrade_init cmd/upgrade_callback cmd/uninstall_init cmd/uninstall_callback
rm -f "$OUT"
"$FNPACK" build --directory "$ROOT"
[ -f "$OUT" ] || { echo "fnpack 未生成预期 FPK 文件。" >&2; exit 1; }
echo "已生成：$OUT"
