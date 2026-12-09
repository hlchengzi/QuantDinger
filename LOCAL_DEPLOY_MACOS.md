# QuantDinger 本地 macOS 部署指南

本文档针对 **macOS（Intel / Apple Silicon）** 环境，整理了 QuantDinger 的项目概览与本地部署步骤。

---

## 一、环境要求

- **操作系统**：受 Docker Desktop 支持的 macOS 版本（Intel 或 Apple Silicon）
- **Docker**：安装 [Docker Desktop for Mac](https://www.docker.com/products/docker-desktop/)，确保 `docker compose version` 可用（Compose v2+）
- **硬件建议**：最低 4 核 CPU、8 GB 内存、20 GB 可用磁盘；建议 8 核、16 GB 内存
- **Python 3.10+**（仅“方式二：从源码部署”需要，用于运行初始化脚本或本地调试后端）
- **网络**：能够正常访问 GitHub 与 GHCR（`ghcr.io`）

> **注意**：macOS 上运行期间需保持 Docker Desktop 处于启动状态；关闭 Docker Desktop 会停止所有容器。Apple Silicon（M 系列芯片）默认使用多架构镜像，无需全局强制 `linux/amd64`。

---

## 二、部署方式选择

### 方式一：一键脚本部署（推荐，基于预构建镜像）

适合快速在本地体验或长期使用，无需本地配置 Python 环境：

```bash
curl -fsSL https://raw.githubusercontent.com/OpenByteInc/QuantDinger/main/install.sh | bash
```

- 默认安装到 `~/quantdinger`（可通过 `bash -s -- /your/path` 指定目录）。
- 安装脚本会引导设置初始管理员账号密码、自动生成所需密钥、拉取 GHCR 镜像并启动服务。

---

### 方式二：从当前本地源码部署（适合二次开发 / 调试）

你当前工作区已经克隆了仓库 `QuantDinger/`，可直接基于本地源码构建并启动：

1. **进入项目目录**

```bash
cd /Users/xu/work/quantDinger/QuantDinger
```

2. **初始化环境变量与密钥**

```bash
python3 scripts/bootstrap_env.py
```

该脚本会基于 `.env.example` 生成 `.env`，并自动生成数据库、会话签名与凭据加密密钥（同时保留已有值）。

3. **配置管理员凭据**

编辑根目录下的 `.env` 文件，设置初始管理员账号与强密码：

```env
ADMIN_USER=admin
ADMIN_PASSWORD=your_strong_password
ADMIN_EMAIL=admin@example.com
```

> 仅在**全新数据库**首次初始化时，后端会根据 `.env` 中的 `ADMIN_USER` / `ADMIN_PASSWORD` 创建初始管理员；已有 PostgreSQL 数据卷会保留原有账户。

4. **构建并启动服务栈**

```bash
docker compose up -d --build
```

5. **查看容器运行状态**

```bash
docker compose ps
```

默认包含的核心服务：
| 服务 | 端口 | 说明 |
|------|------|------|
| `frontend` | `8888` | Nginx 托管的 Vue Web 前端 |
| `backend` | `5000` | Python Flask API（Gunicorn） |
| `postgres` | `5432` | PostgreSQL 18 数据库 |
| `redis` | `6379` | Redis 8 缓存 |

> 如需在本地同时修改前端源码，可将 `QuantDinger-Vue` 克隆到 `QuantDinger/QuantDinger-Vue` 目录，并使用：
> `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`

---

## 三、验证部署

1. **检查后端健康状态**

```bash
curl -fsS http://127.0.0.1:5000/api/health
```

2. **查看后端日志**

```bash
docker compose logs --tail 100 backend
```

3. **打开 Web 界面**

在浏览器中访问：`http://127.0.0.1:8888`

---

## 四、日常运维与常用命令

- **停止服务（保留数据库与配置数据）**：
  ```bash
  docker compose stop
  ```
- **重启服务**：
  ```bash
  docker compose up -d
  ```
- **更新并重启**：
  ```bash
  docker compose pull
  docker compose up -d --build
  ```
- **同步新增环境变量模板**（升级后建议执行）：
  ```bash
  python3 scripts/sync_env.py --env-file .env --template .env.example --backup
  ```
- **彻底清理容器与数据卷（危险：会删除所有数据库数据）**：
  ```bash
  docker compose down -v
  ```

---

## 五、常见问题

1. **端口冲突（8888 / 5000 / 5432 / 6379 被占用）**  
   macOS 上 AirPlay Receiver 常占用 `5000` 端口（可在「系统设置 -> 通用 -> 隔空播放与接力」中关闭），或修改 `.env` 中的端口映射配置。
2. **设置页面无法保存配置**  
   `/app/.env` 映射到宿主机的 `.env` 文件，容器内以 UID `10001` 运行并要求权限为 `600`。请勿随意执行 `chmod 777`；如需检查写入权限，可运行：
   ```bash
   docker compose exec -u 10001:10001 -T backend sh -c 'test -w /app/.env && echo writable=yes || echo writable=no'
   ```
