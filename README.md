# 长护险“三假”确定性评估与三方核验平台（`sanjia`）

面向 **医保长护险中心**、**商保公司 / 失能评估机构**、**第三方护理服务机构** 的公网演示平台与单客户私有化独立部署原型底座。

## 仓库定位（与 `D:\dev\code\ts` 分工）

| 仓库 | 定位 | 运行端口与公网入口 |
| :--- | :--- | :--- |
| **`D:\dev\code\ts`** | 内部硬件联调与算法研发调试台（原始帧、遥测、斜床/跌倒调参、回放排障） | `127.0.0.1:8765` · `https://anqiaokj.com/ts/` |
| **`D:\dev\code\sanjia`（本仓库）** | 对外演示与三方业务核验平台（三假确定性裁定、无隐私纯人像、工单案件库、可打印凭证） | `127.0.0.1:8768` · `https://anqiaokj.com/sanjia/` |
| **`D:\dev\code\train-workbench`** | 模型标注、训练与门禁发布工作台（校验后向 `ts` 发布 ONNX 并联动同步本仓） | 预留 `:8769` |

> **关键原则**：本仓库采用**方案 A（完全独立自包含仓库）**，未来面向不同医保中心/商保/服务商可整包独立私有化交付，不受 `ts` 日常调试与重启影响。

## 文档索引

- [架构与产品设计文档（方案 A）](docs/plans/2026-12-16-sanjia-platform-design.md)
- [长护险热成像“三假”确定性评估规则与三方应用方案](docs/长护险三假确定性评估规则与三方应用方案.md)
- [跨项目通用部署实战手册（华为云 ECS × 阿里云 OSS）](../../ops/dev-infra/cloud/跨项目通用部署实战手册_华为云ECS与阿里云OSS.md)（本仓摘要：[docs/跨项目通用部署实战手册_华为云ECS与阿里云OSS.md](docs/跨项目通用部署实战手册_华为云ECS与阿里云OSS.md)）

## 常用维护命令

```powershell
# 从同级 D:\dev\code\ts 同步已验证内核与 ONNX 模型（自动定位 ../ts）
python scripts/sync_core_from_ts.py
python -m unittest discover -s tests_unit -v
python scripts/build_linux.py
```
