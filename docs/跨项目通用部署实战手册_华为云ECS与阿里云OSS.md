# 跨项目通用部署实战手册（`sanjia` 速查指引）

> **唯一权威全文已统一归档维护于**：[`D:\dev\ops\dev-infra\cloud\跨项目通用部署实战手册_华为云ECS与阿里云OSS.md`](../../../ops/dev-infra/cloud/跨项目通用部署实战手册_华为云ECS与阿里云OSS.md)
> 本文件仅保留 `sanjia` 单仓快速检索摘要，避免多份拷贝导致规范漂移。

## `sanjia` 线上运行关键参数

- **宿主机**：华为云 ECS `<ECS_PUBLIC_IP>`（`ssh root@<ECS_PUBLIC_IP>`）
- **运行目录**：`/opt/sanjia-platform`（`venv`: `/opt/sanjia-platform/venv/bin/python`）
- **数据目录**：`/var/lib/sanjia-platform`（SQLite、`recordings/`、`oss_cache/`）
- **密钥文件**：`/etc/sanjia-platform.env`（`0600`，严禁覆盖）
- **本地监听与公网入口**：`systemd: sanjia.service` → `127.0.0.1:8768` → `https://anqiaokj.com/sanjia/`
- **打包与验活**：
  ```powershell
  node --check src/sanjia/web/app.js
  python -m unittest discover -s tests_unit -v
  python scripts/build_linux.py
  ```
