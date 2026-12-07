# 应用更新管理器 v2 改造契约（fnos-update-manager 1.2.0 → 2.0.0）

目标：① 版本资源支持**本地存储**与**WebDAV 存储**（不再只能填链接）；② **备份导出**（可选内容）；③ **AI 接入管理**（复制提示词给做 App 的 AI）；④ **手机端页面合理显示**。

## 运行环境（必须遵守）
- 应用目录 `/vol1/@appcenter/fnos-update-manager/`（root 所有，写文件必须用 `sudo -n cp/tee`）：`main.py`（单文件后端，标准库 http.server）、`ui/index.html`（单文件前端，内联 CSS/JS）。
- 数据目录 `/vol1/@appdata/fnos-update-manager/`：`manager.db`（sqlite）、`downloads/`。
- 重启服务：`sudo -n appcenter-cli stop fnos-update-manager && sleep 2 && sudo -n appcenter-cli start fnos-update-manager`（端口 18080，界面同端口）。
- 已备份：`/vol1/@appshare/Harness/dshapk/backup-um-202612080109/`（整目录）、`backup-um-db-202612080109.db`。
- **不得破坏**现有接口：`/api/check-update`(公开)、`/api/auth/*`、`/api/software`、`/api/software/<id>/versions`、`/api/download`、`/api/tasks/<id>`、`/api/settings`、`/api/logs`、`/api/logs/clear`、`/api/tutorial`、`/api/summary`、静态资源。
- 不要改 admin 账户/密码；不要删除现有 software/versions 数据；DB 迁移必须是**加列/建表且幂等**（重复执行不报错）。

## 一、数据模型（ADD COLUMN，幂等）
`versions` 增加：
- `storage_type TEXT DEFAULT 'link'`（`link` | `local` | `webdav`）
- `storage_path TEXT DEFAULT ''`（本地相对路径，如 `storage/<app_key>/1.7.1_dsh-mobile.apk`）
- `storage_url TEXT DEFAULT ''`（对外可下载 URL：local → `/files/...`；webdav → public_base + path）
- `uploaded_at TEXT DEFAULT ''`
`settings` 新增键（用现有 upsert）：`webdav_enabled`、`webdav_url`、`webdav_username`、`webdav_password`、`webdav_base_path`、`webdav_public_base`。
（可选）新表 `backups(id, filename, size, parts, created_at)` 记录导出历史。

## 二、新接口（都要 `require_auth`，除标注 public）

1. **上传到本地存储** `POST /api/upload?app_key=<key>&filename=<name>`
   - 请求体为**原始字节**（`Content-Type: application/octet-stream`），流式写入 `<DATA_DIR>/storage/<app_key>/<sanitized filename>`（同名覆盖）。
   - 返回 `{ok, file_name, file_size, sha256, storage_path, storage_url}`；`storage_url = /files/<app_key>/<file_name>`。
   - 限制：单文件 ≤ 2GB，`app_key`/文件名做白名单消毒；目录不可穿越。

2. **公开下载（public，无鉴权）** `GET /files/<app_key>/<file_name>`
   - 只允许 `<DATA_DIR>/storage/<app_key>/` 下的真实文件；支持 `Range`（大文件断点）；`Content-Disposition: attachment`；返回正确 `Content-Length`/`Content-Type`（按扩展名）。

3. **WebDAV 连接测试** `POST /api/webdav/test` body `{url,username,password,base_path}`
   - 依次：`OPTIONS`（超时 8s）→ `PROPFIND Depth:0` → `PUT` 一个 `fnos-update-manager-test-<ts>.txt` → `DELETE` 它。
   - 返回 `{ok:true/false, steps:[{step,ok,status,ms,detail}], writable:bool, ms:int}`；失败也要给出具体哪一步/状态码/错误。
   - 支持 http/https、URL 末尾斜杠归一化、Basic 认证；不校验证书（自签 WebDAV 常见，`ssl._create_unverified_context`）。

4. **发布版本（扩展现有）** `POST /api/software/<id>/versions` 增加字段：
   - `storage_type`（默认 link）；`storage_path`/`file_name`/`file_size`/`sha256`（local 时来自 /api/upload 的返回值）。
   - `storage_type=webdav` 时：服务端从 `storage_path`（先本地上传的临时文件）PUT 到 WebDAV `<base_path>/<app_key>/<version>_<file_name>`，成功后 `storage_url = webdav_public_base + '/' + 该路径`，`direct_url` 若为空自动填 `storage_url`。
   - 无论哪种类型，`direct_url` 最终必须是客户端可直接下载的 URL；`cloud_url` 保持原样（兜底）。
   - `GET /api/software/<id>` / `software_with_versions()` 的版本对象必须带 `storage_type/storage_url/storage_path/file_name/file_size/sha256`。

5. **存储概况** `GET /api/storage` → `{local:{dir,files,bytes}, webdav:{enabled,url,configured}, versions_by_type:{link,local,webdav}}`

6. **备份导出** `GET /api/export?parts=software,versions,settings,logs&include_files=0|1&format=json|zip`
   - json：`{meta:{version,exported_at,parts,include_files}, software:[...], versions:[...], settings:{...}, logs:[...]}`（settings 里 webdav_password 打码为 `***`，除非 `include_secrets=1`）。
   - zip：包内 `manifest.json` + `data/*.json` +（`include_files=1` 时）`files/storage/**` 的本地包。
   - 同时落盘 `<DATA_DIR>/backups/<ts>-backup.<ext>` 并记 `backups` 表；`GET /api/backups` 列出历史；`GET /api/backups/<filename>` 下载。
   - 响应头必须 `Content-Disposition: attachment; filename=...`。

7. **备份导入（可选）** `POST /api/import`（json 备份体，`mode=merge|replace`，默认 merge）：软件按 app_key upsert、版本按 (software_id,version,channel) upsert；返回统计 `{software,versions,settings,logs}`。

8. **AI 接入提示词** `GET /api/ai-prompt?app_key=&name=&platform=fnos&format=md|txt|skill`（auth）
   - 生成一段**可直接粘给 AI 的中文提示词**，内容含：更新检查 URL（`http://<请求 host>/api/check-update`）、请求/响应字段表、强制更新规则、SHA-256 校验、下载/网盘兜底、错误处理、以及针对该 app_key 的**示例代码（Python 与 JS 各一份）**。
   - `format=skill` 时加 YAML front-matter（`name: fnos-update-manager-integration`）。文本内容与现有 `/api/tutorial` 保持一致口径，可复用 `tutorial_content()`。

## 三、前端（ui/index.html 单文件）
1. **导航新增两项**：`存储与备份`、`AI 接入`（现有：概览/软件管理/下载任务/接入教程/更新策略/操作日志）。
2. **发布版本弹窗**：加「资源存储方式」三选一 radio：
   - `链接`：现有 direct_url / cloud_url 输入；
   - `本地上传`：文件选择 → 显示文件名/大小 → 上传进度（%）→ 完成后展示 sha256 与 storage_url（只读），提交时带 storage_type=local + storage_path/file_name/file_size/sha256；
   - `WebDAV`：先选文件（同上），提示将上传到 WebDAV，提交后展示最终 storage_url。
3. **设置页（更新策略）** 新增「WebDAV 存储」卡片：url / username / password / base_path / public_base / enabled 开关 + `测试连接` 按钮（显示四步结果与耗时，失败标红）+ 保存。
4. **存储与备份页**：存储概况卡片（本地目录/文件数/占用、WebDAV 状态、各存储类型版本数）；导出区（勾选 软件/版本/设置/日志 + 包含本地包文件，json/zip 两个导出按钮）；历史备份列表（下载/删除）。
5. **AI 接入页**：选择软件（或输入 app_key/名称）→ 生成提示词（textarea，等宽）+ 「复制」按钮 + 「下载 .md / .skill」；附一句说明「复制后粘给你做 App 的 AI，即可让它把 App 接入本更新系统」。
6. **手机适配（重点）**：≤700px 时——表格改**卡片列表**（每行一个卡片，字段名做小标签，不再横向滚动）、表单单列、按钮最小高度 40px、弹窗全屏（`inset:0; border-radius:0`）、顶部导航横向滚动且 sticky、字号 13px、卡片间距 10px；≤380px 再缩一档。桌面布局保持不变。
7. 所有请求失败要有可见错误提示（toast/红色条），不要静默。

## 四、验收
- `python3 -m py_compile main.py` 通过；重启后 `/`、`/api/check-update`、`/api/auth/status` 正常。
- 用 curl（带 admin cookie 或临时用 `X-Admin` 不行，必须走登录）验证：上传小文件 → `/files/...` 公开下载（校验 sha256 一致）、Range 请求 206、`/api/webdav/test`（错误 URL 时应返回 ok:false 且指出哪步失败）、`/api/export?format=zip&include_files=1` 能下载且包含 storage 文件、`/api/ai-prompt` 返回可读中文提示词。
- 前端：Playwright 412×839 与 1440×900 截图（API 用 route 拦截 mock，无需真实登录），确认手机端无横向滚动、表格已变卡片、弹窗铺满。