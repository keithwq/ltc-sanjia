# AGENTS.md — 三假评估平台（`sanjia`）工程约束

## 1. 项目定位与产品边界
- **核心定位**：面向 **医保长护险中心**、**商保公司/失能评估机构**、**第三方护理服务机构** 的 **公网演示系统 + 单客户私有化独立部署原型底座**（方案 A：完全独立自包含仓库，不搞多租户 SaaS）。
- **核心设计原则**：
  1. **完全去研发化**：前端禁止暴露硬件寄存器、帧计数、`VDD`/`Tdie` 电压温漂、裸热像像素坐标或手调阈值等 `D:\dev\code\ts` 内部调试工具；仅呈现 **无隐私纯人像轮廓**、**K6 毫米波心肺/在离床体征**、**5 项数据可信门禁**、**确定性“三假”条款结论（PASS / FAIL / REVIEW_REQUIRED / INCONCLUSIVE）** 及 **可打印 PDF 三方核验凭证**。
  2. **三方视角一键切换**：支持一键切换「医保长护险中心（基金稽核/拒付裁定）」「商保与评估机构（失能核保/评估质控）」「第三方护理服务机构（履约自证/防拒付）」三种视角。
  3. **演示永不冷场**：同时支持 **真实设备实时联动**（OSS 热像纯人像 + 华为云 K6 雷达）与 **内置典型“三假”工单案件库**（5 大典型场景 + 真实录包可一键重置与出报告）。
- **与 `D:\dev\code\ts` 的边界**：`D:\dev\code\ts` 是公司内部硬件联调与算法校验工作台；本项目仅通过 `scripts/sync_core_from_ts.py` 只读引入 `ts` 经验证的底层协议/OSS/雷达/算法内核（`protocol`, `oss_*`, `radar_client`, `recorder`, `analytics/*`），绝不在 `ts` 内保留或新增业务监管 UI。

## 2. 公网运行与华为云 ECS 部署规范
> 完整跨云规范唯一真值维护在 [`D:\dev\ops\dev-infra\cloud\跨项目通用部署实战手册_华为云ECS与阿里云OSS.md`](../../ops/dev-infra/cloud/跨项目通用部署实战手册_华为云ECS与阿里云OSS.md)（本仓 [`docs/`](docs/跨项目通用部署实战手册_华为云ECS与阿里云OSS.md) 仅保留摘要索引）。
- **线上部署约定（与 `ts` 彻底进程隔离）**：
  - **宿主机**：华为云 ECS `<ECS_PUBLIC_IP>`（已配置 `ssh root@<ECS_PUBLIC_IP>` 免密登录）；
  - **独立程序目录**：`/opt/sanjia-platform`（`venv`: `/opt/sanjia-platform/venv/bin/python`）；
  - **独立数据目录**：`/var/lib/sanjia-platform`（SQLite 工单/案件库、`recordings/`、`oss_cache/`、配置文件）；
  - **独立密钥文件**：`/etc/sanjia-platform.env`（权限 `0600`，严禁打包或覆盖；仅引用只读阿里云 OSS `anqiaokj-thermal-data` 与 K6 雷达源 `api.health-track.anqiaokj.com`）；
  - **独立服务与端口**：systemd 服务 `sanjia.service`，监听 **`127.0.0.1:8768`**（绝不占用 `ts` 使用的 `8765`）；
  - **公网访问入口**：`https://anqiaokj.com/sanjia/`（Nginx `location ^~ /sanjia/` 反代至 `http://127.0.0.1:8768/`，含 `/sanjia/ws/...` WebSocket 升级）。
- **上线铁律（强制执行）**：
  - **每次代码或界面改动在本地通过验证后，必须同步通过 `scripts/build_linux.py` 打包并部署上线到 `https://anqiaokj.com/sanjia/`，完成回环 `127.0.0.1:8768` 与公网 `https://anqiaokj.com/sanjia/` 双端验活**（重启后等待 `5~8s` 待目录扫描完成再校验 HTTP 200 与静态资源 `?v=...` 版本号）。

## 3. 跨平台编码与安全红线
1. **Nginx `/sanjia/` 子路径兼容**：前端所有 API、静态资源与 WebSocket 请求一律使用 **无前导斜杠的相对路径**（`fetch("api/...")`、`href="static/..."`、`new URL("ws/...", location.href)`）；每次前端静态改动必须更新 `?v=YYYYMMDDtag`。
2. **浏览器兼容**：前端 JS 禁止使用可选链 `?.` 与空值合并 `??`（改用 `a && a.b`），上线前必须通过 `node --check`。
3. **服务端 Python 3.11.5 兼容**：禁止使用仅 Python 3.12+ 支持的 PEP 701 嵌套同引号或 f-string 内反斜杠；打包后须经远端 `venv/bin/python -m compileall` 校验。
4. **Windows PowerShell 5.1 规范**：命令链使用 `;` 配合 `$LASTEXITCODE` 检查（不用 `&&`）；多行远端脚本先写无 BOM 的本地临时文件再 `cmd /c "ssh ... < script.py"`，严禁通过 PowerShell 管道直接喂给 `ssh`（防 UTF-8 BOM 破坏执行）。
5. **安全与隐私红线**：严禁提交 `.env*`、打印密码/AK/SK/Token，或向前端/报告/日志透出参保人手机账号（`account`）等真实 PII。
