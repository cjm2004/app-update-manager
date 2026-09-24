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
python3 app/main.py
```

仅需 Python 3 标准库，无需安装任何依赖。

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

产物位于项目根目录：`fnos-update-manager.fpk`。当前版本为 `1.2.0`，应用 manifest 使用 fnOS 官方模板字段：`maintainer=无名的小卒`、`distributor=无名的小卒`、`desktop_uidir=ui`、`desktop_applaunchname=fnos-update-manager.Application`。安装向导会初始化管理员账户，密码只保存为 PBKDF2 哈希。登录页支持记住登录状态 30 天，保存的是可撤销令牌而不是密码；管理界面已适配手机端动态缩放和玻璃质感视觉。

## 运行策略说明

1. **权限**：FPK 以 `root` 运行，为后续代管其他应用更新、重启与安装预留能力。
2. **下载与安装**：直链下载完成后校验 SHA-256 并保留安装包，不自动调用 fnOS 安装命令，避免未经确认替换其他软件。
3. **网盘地址**：仅用系统浏览器跳转，不解析特定网盘。
4. **访问控制**：管理界面与写操作需管理员登录，账户在安装向导中初始化，密码仅保存 PBKDF2 哈希，记住登录状态使用 30 天可撤销令牌；`/api/check-update` 为公开接口。仍不建议直接暴露到公网。
