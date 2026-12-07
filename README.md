# 应用更新管理器

开发者：无名的小卒  
发布者：无名的小卒

面向 x86_64 fnOS 的软件版本与更新策略管理器。可管理任何接入 HTTP 协议的软件，不限于 FPK 应用。运行依赖为 fnOS 应用中心中的 `python312`（界面显示为 Python 3.12）。

## 已实现能力

- 软件管理：名称、唯一标识、当前版本、渠道、启用状态和说明。
- 版本管理：发布版本、标记最新、更新说明、最低可运行版本、重启标志、稳定/测试/开发渠道。
- 更新来源：直链后台下载并显示进度；网盘链接直接在浏览器打开。
- 更新策略：强制或可选更新、启动检查弹窗、可编辑标题和文案。
- 接入协议：`/api/check-update` 返回统一 JSON；可导出 `SKILL.md`、Markdown、TXT 教程。
- 保障措施：SHA-256 校验、下载失败记录、保留已下载文件、操作日志。
- FPK 工程：x86 `manifest`、生命周期脚本、权限与资源声明、打包脚本。

## 本地运行

```bash
C:/Users/22303/.workbuddy/binaries/python/versions/3.13.12/python.exe app/main.py
```

打开 `http://127.0.0.1:18080`。服务默认尝试监听 IPv6 `::` 并兼容 IPv4；使用公网 IPv6 访问时，请在浏览器中使用 `http://[你的IPv6地址]:18080/`，域名需有 AAAA 记录。

## 接入检查示例

```text
GET /api/check-update?app_key=my-ai-app&current_version=1.0.0&channel=stable
```

被管理软件需要在启动时调用该接口。收到 `update_mode=forced` 且 `update_available=true` 时，应阻止进入主界面并执行更新或跳转下载。

## 打包 FPK

fnOS 侧或配好 `fnpack` 的构建环境中执行：

```bash
bash tools/build-fpk.sh
```

产物位于项目根目录：`fnos-update-manager.fpk`。当前版本为 `2.0.0`，应用 manifest 使用 fnOS 官方模板字段：`maintainer=无名的小卒`、`distributor=无名的小卒`、`desktop_uidir=ui`、`desktop_applaunchname=fnos-update-manager.Application`。安装向导会初始化管理员账户，密码只保存为 PBKDF2 哈希。登录页支持记住登录状态 30 天，保存的是可撤销令牌而不是密码；管理界面已适配手机端动态缩放和玻璃质感视觉。

## 待你确认的运行策略

1. `root` 权限是否允许用于管理器。当前 FPK 配置为 root，原因是未来需代管应用更新、重启与安装。
2. 直链在线下载完成后，是否需要由管理器直接调用 fnOS 安装命令安装 FPK，还是仅下载并由用户确认安装。当前实现下载并保留文件，避免未经确认替换其他软件。
3. 网盘地址是否只需打开浏览器，还是也要支持特定网盘的解析下载。
4. 管理器是否需要配置公网访问、账号登录或 API Token。当前为 NAS 本机管理界面，无认证；不建议直接暴露到公网。

## v2.0.0 新增（2026-12-08）

### 1. 版本资源三种存储方式
- **链接**：沿用原来的 `direct_url` / `cloud_url`。
- **本地上传**：`POST /api/upload?app_key=&filename=` 原始字节流式落盘到 `<数据目录>/storage/<app_key>/`，边写边算 SHA-256；公开下载地址 `http://<NAS>:18080/files/<app_key>/<文件名>`（支持 Range/断点续传、防目录穿越）。
- **WebDAV**：发布时把本地暂存文件 PUT 到 WebDAV（`<base_path>/<app_key>/<版本>_<文件名>`），`storage_url` 用 `public_base` 拼出对外直链。

### 2. WebDAV 连通性测试
设置页「WebDAV 存储」卡片：URL / 用户名 / 密码 / 基础路径 / 对外前缀 / 启用开关 + **测试连接**，依次执行 `OPTIONS → PROPFIND → PUT 探针 → DELETE`，四步各自返回状态码与耗时。

### 3. 备份与恢复
- 导出 `json` 或 `zip`（`manifest.json` + `data/*.json` + 可选 `files/storage/**`），内容可勾选：软件 / 版本 / 设置 / 日志；默认把 WebDAV 密码打码为 `***`。
- 备份自动落盘 `backups/`，页面可列出、下载、删除；支持 `POST /api/import`（merge / replace）恢复。

### 4. AI 接入提示词
「AI 接入」页选软件 → 生成一段中文提示词（含 `check-update` 地址、字段表、强制更新规则、SHA-256 校验、下载与网盘兜底、错误处理、Python/JS 示例）→ 一键复制或下载 `.md` / `.skill`。直接粘给做 App 的 AI，即可让它把 App 接入本更新系统。

### 5. 手机端适配
≤700px：表格转卡片（字段名作小标签）、表单单列、按钮 ≥40px、弹窗全屏、导航 sticky 横向滚动；≤380px 再缩一档。已用 1440×900 / 412×839 / 380×800 三视口验证无横向滚动。

### 6. 构建说明（tools/build-fpk.sh）
打包脚本已改为：优先用系统 `fnpack`，打包后自动补 `manifest.checksum`（内层 `app.tgz` 的 MD5）、目录权限 755、顶层 `ui/`——这三项缺任一项会导致应用中心安装报 `10150` / 启动报 `11000` / 手机端图标缺失。

### 7. 升级注意
应用中心对**已安装**应用调用 `install-fpk` 会直接返回 “is installed”（不升级）。升级请用应用中心界面里的安装/升级入口，或先卸载再安装（数据目录 `/vol1/@appdata/fnos-update-manager` 会保留，管理员账号与数据库都在其中）。

## 本机升级（保数据）

飞牛的 `install-fpk` 对已安装应用只会回 “is installed”，`uninstall` 子命令在该版本是空壳；但 `install-local` 会走完整流程：**停止 → 卸载 → 安装 → 启动**，且 `TRIM_PKGVAR`（`/vol1/@appdata/fnos-update-manager`）不会被删除。

```bash
sudo bash tools/upgrade-local.sh     # 内部就是 appcenter-cli install-local --dir .
```

升级后 `appcenter-cli list` 会显示新版本号；管理员账号、`manager.db`、`backups/`、`storage/`（已上传的更新包）都保留。
