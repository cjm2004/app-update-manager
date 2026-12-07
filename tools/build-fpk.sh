#!/bin/bash
# 构建 fnos-update-manager.fpk（产物在项目根目录）
# 优先系统 fnpack（fnOS/Linux），没有才退回 tools/ 下的 Windows 版。
# 打包后补齐三件事（缺任一都会出问题）：
#   1) manifest.checksum = 内层 app.tgz 的 MD5  （缺：应用中心安装报 10150）
#   2) 目录权限 755                              （缺 +x：启动读 config/privilege 失败，报 11000）
#   3) 顶层 ui/（只放 config + images）           （缺：手机端应用中心无图标/入口）
set -euo pipefail
ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
OUT="$ROOT/fnos-update-manager.fpk"
if command -v fnpack >/dev/null 2>&1; then
  FNPACK="$(command -v fnpack)"
elif [ -x "$ROOT/tools/fnpack-1.2.3.exe" ]; then
  FNPACK="$ROOT/tools/fnpack-1.2.3.exe"
else
  echo "未找到 fnpack，请先安装 fnOS 官方 fnpack。" >&2; exit 1
fi
cd "$ROOT"
chmod +x cmd/main cmd/install_init cmd/install_callback cmd/upgrade_init cmd/upgrade_callback cmd/uninstall_init cmd/uninstall_callback
rm -f "$OUT"
"$FNPACK" build --directory "$ROOT"
[ -f "$OUT" ] || { echo "fnpack 未生成预期 FPK 文件。" >&2; exit 1; }

TMP="$(mktemp -d)"
tar -xzf "$OUT" -C "$TMP"
# 顶层 ui 只保留入口配置与图标（手机端用），避免把 logo/index.html 重复打两遍
rm -rf "$TMP/ui"
mkdir -p "$TMP/ui/images"
cp -a "$ROOT/app/ui/config" "$TMP/ui/config"
cp -a "$ROOT"/app/ui/images/icon_*.png "$TMP/ui/images/" 2>/dev/null || true
find "$TMP" -type d -exec chmod 755 {} \;
find "$TMP" -type f ! -path "*/cmd/*" -exec chmod 644 {} \;
chmod 755 "$TMP"/cmd/*
SUM="$(md5sum "$TMP/app.tgz" | cut -d" " -f1)"
grep -v "^checksum" "$TMP/manifest" > "$TMP/manifest.tmp"
printf "checksum              = %s\n" "$SUM" >> "$TMP/manifest.tmp"
mv "$TMP/manifest.tmp" "$TMP/manifest"
( cd "$TMP" && tar -czf "$OUT" manifest ICON.PNG ICON_256.PNG cmd config wizard ui app.tgz )
rm -rf "$TMP"
echo "已生成：$OUT"
echo "checksum: $SUM"
