# FNOS PhotoScan 自动化工具

📖 **项目简介**

一个用于 FNOS（飞牛 OS）系统的照片文件夹自动化扫描工具，Docker 容器化部署，解决**飞牛相册挂载远程目录时无法自动感知新照片**的问题。

采用 **双通道** 设计：

| 通道 | 触发方式 | 作用 |
|------|----------|------|
| 👀 文件监听（实时） | watchdog 监听挂载目录，发现文件新增/移入/修改 | 新照片落地后秒级触发扫描 |
| ⏰ Cron 定时（兜底） | 固定周期执行 | 监听失效/漏事件时的保底补偿 |

✨ **核心功能**

- ✅ **目录级文件监听** - 宿主机目录映射进容器，文件变动立即触发扫描
- ✅ **智能防抖合并** - 批量拷贝只触发一次扫描，扫描中再有变动自动合并到下一轮
- ✅ **双通道兜底** - 监听 + cron 并行，互不干扰
- ✅ **支持指定文件夹** - 通过 `FNOS_PHOTO_FOLDER_IDS` 只扫描需要的相册目录
- ✅ **自动登录认证** - WebSocket 登录获取 token，签名请求
- ✅ **批量文件夹扫描** - 一次会话内扫描全部（或指定）照片文件夹
- ✅ **任务清理** - 自动清理已完成的扫描任务
- ✅ **结构化日志** - 带时间戳，支持落盘到宿主机

## 🧠 工作原理

```
宿主机 /volume2/homes/godlong/Photos/
        │  (docker volume 同路径映射)
        ▼
容器内 /volume2/homes/godlong/Photos/
        │  inotify (watchdog)              ┌── cron 兜底 ──┐
        ▼                                  ▼               │
   变动聚合 + 防抖 ──────────► 扫描任务（flock 互斥）◄──────┘
                                   │
                                   ▼
                    FNOS API: folder/list → folder/scan → clear-done
```

- 监听进程与 cron 进程**各自独立**，通过 `/tmp/fnos-photoscan.lock` 文件锁串行化，不会重复扫描
- 监听进程崩溃后由 entrypoint 守护，5 秒自动重启

## 🚀 快速开始

### 前置要求

- Docker 或 Podman
- 可访问的 FNOS 系统（宿主机）

### 1. 构建镜像

```bash
git clone <repository-url>
cd fnPhotosAutoScan
docker build -t fnos-photoscan .
```

### 2. 单次任务（测试连通性）

```bash
docker run --rm \
    -e FNOS_HOST="your-server:port" \
    -e FNOS_USERNAME="your-username" \
    -e FNOS_PASSWORD="your-password" \
    god1ong/fn-photo-scan:latest
```

### 3. 生产部署（监听 + cron 兜底）

```bash
docker run -d \
    --name fn-photo-scan \
    --restart unless-stopped \
    -e FNOS_HOST="your-server:port" \
    -e FNOS_USERNAME="your-username" \
    -e FNOS_PASSWORD="your-password" \
    -e TZ="Asia/Shanghai" \
    -e WATCH_PATHS="/volume2/homes/godlong/Photos" \
    -e CRON_SCHEDULE="0 */6 * * *" \
    -v /volume2/homes/godlong/Photos:/volume2/homes/godlong/Photos \
    -v $(pwd)/logs:/var/log \
    god1ong/fn-photo-scan:latest
```

> ⚠️ **映射路径必须两侧一致**：宿主机 `/volume2/homes/godlong/Photos` → 容器 `/volume2/homes/godlong/Photos`。
> 容器内 `WATCH_PATHS` 填的就是**容器内**这个路径。写成 `/photos` 之类的简写会导致监听目标不存在。

### 4. 使用 docker-compose（推荐）

```yaml
services:
  fn-photo-scan:
    image: god1ong/fn-photo-scan:latest
    container_name: fn-photo-scan
    restart: unless-stopped
    environment:
      - FNOS_HOST=your-fnos-ip:port
      - FNOS_USERNAME=your-username
      - FNOS_PASSWORD=your-password
      - TZ=Asia/Shanghai
      - WATCH_PATHS=/volume2/homes/godlong/Photos
      - WATCH_DEBOUNCE=10
      - CRON_SCHEDULE=0 */6 * * *
    volumes:
      - /volume2/homes/godlong/Photos:/volume2/homes/godlong/Photos
      - ./logs:/var/log
```

```bash
docker compose up -d
docker compose logs -f
```

## ⚙️ 配置选项

### 环境变量

| 变量名 | 必填 | 默认值 | 说明 |
|--------|------|--------|------|
| `FNOS_HOST` | ✓ | - | FNOS 服务器地址，格式：`ip:port` 或 `hostname:port` |
| `FNOS_USERNAME` | ✓ | - | FNOS 系统登录用户名 |
| `FNOS_PASSWORD` | ✓ | - | FNOS 系统登录密码 |
| `FNOS_PHOTO_FOLDER_IDS` | | 全部 | 只扫描指定文件夹，逗号分隔的 folderId，如 `1,3,5` |
| `WATCH_PATHS` | | - | 容器内监听目录，多个用英文逗号分隔；**不设置则不启用监听** |
| `WATCH_DEBOUNCE` | | `10` | 静默防抖秒数，持续拷贝时不断续期 |
| `WATCH_MAX_WAIT` | | `120` | 单次合并最长等待秒数，防止超大拷贝无限续期 |
| `WATCH_COOLDOWN` | | `30` | 两次扫描最小间隔秒数 |
| `WATCH_POLLING` | | `false` | `true` 强制轮询模式（SMB/NFS 挂载必备） |
| `WATCH_POLL_INTERVAL` | | `10` | 轮询间隔秒数 |
| `WATCH_EXT_ALLOW` | | 不限 | 扩展名白名单，如 `.jpg,.heic,.mp4`；仅影响触发判断 |
| `WATCH_IGNORE_DIRS` | | - | 额外忽略的目录名，逗号分隔（与内置 `@eaDir`/`.thumbnails`/`$RECYCLE.BIN` 等合并） |
| `WATCH_SCAN_ON_START` | | `false` | 启动时先扫描一次 |
| `WATCH_SCAN_SCOPE` | | `all` | `all`=监听触发后扫描全部文件夹；`config`=遵循 `FNOS_PHOTO_FOLDER_IDS` |
| `CRON_SCHEDULE` | | - | Cron 表达式（兜底通道），不设置且无 `WATCH_PATHS` 时执行单次任务 |
| `TZ` | | `Asia/Shanghai` | 容器时区 |
| `HTTP_TIMEOUT` | | `60` | 单次 HTTP 请求超时秒数（scan 为同步接口，大目录会被前置代理 60s 截断） |
| `SCAN_LOCK_FILE` | | `/tmp/fnos-photoscan.lock` | 扫描互斥锁文件路径 |

> 未设置 `WATCH_PATHS` 且未设置 `CRON_SCHEDULE` → 容器执行一次扫描后退出（保持旧行为）。

### 指定目录支持（v1.4+）

不配置时扫描**全部**照片文件夹；配置 `FNOS_PHOTO_FOLDER_IDS` 后只扫描指定目录，减少无谓任务、加快响应：

```bash
-e FNOS_PHOTO_FOLDER_IDS="1,3,5"
```

- folderId 可在飞牛相册「设置 → 文件夹管理」的 URL 或接口 `/p/api/v1/photo/folder/list` 返回值中查看
- 不存在的 ID 会被忽略并打印警告；全部非法时自动回退为全量扫描
- 监听模式下默认 `WATCH_SCAN_SCOPE=all`（触发后扫全部目录），想沿用白名单请设为 `config`

### 常用 Cron 表达式示例

| 表达式 | 说明 |
|--------|------|
| `*/5 * * * *` | 每 5 分钟执行一次 |
| `0 */2 * * *` | 每 2 小时执行一次 |
| `0 * * * *` | 每小时的第 0 分钟执行 |
| `30 3 * * *` | 每天凌晨 3:30 执行 |
| `0 2 * * 0` | 每周日凌晨 2:00 执行 |

## 👀 文件监听详解

### 会触发扫描的变动

| 变动 | 是否触发 | 说明 |
|------|----------|------|
| 新增文件 | ✅ | 主场景，如拷贝照片、手机自动备份 |
| 文件移入/重命名 | ✅ | `moved` 事件的 dest_path |
| 文件内容修改 | ✅ | 如覆盖同名文件 |
| 新增/移入目录 | ✅ | 整目录拷贝时先感知目录，内部文件事件随后合并 |
| `.tmp` / `.part` / `.crdownload` 等临时文件 | ❌ | 拷贝未完成不触发 |
| `.DS_Store` / `._xxx` / `~$xxx` 等隐藏或 Office 临时文件 | ❌ | 过滤噪声 |
| `@eaDir` / `.@__thumb` / `#recycle` / `$RECYCLE.BIN` / `.thumbnails` | ❌ | 缩略图与回收站目录 |
| 目录的 `modified` 事件 | ❌ | 子文件变动时高频产生，无意义 |

### 时间参数怎么调

- 少量照片陆续落入：`WATCH_DEBOUNCE` 小一些（5-10s）响应更快
- 大相册一次性拷贝：`WATCH_DEBOUNCE` 大一些（30-60s）可减少扫描次数
- `WATCH_MAX_WAIT` 是硬上限，长时间拷贝也会在中途扫一次，后续扫描会补齐剩余文件

### 网络挂载一定要用轮询

`inotify` 依赖本地文件系统事件。若监听目录本身就是宿主机上的 **SMB / NFS / rclone / WebDAV 挂载点**，容器内通常收不到任何事件（表现为「文件变了但从不扫描」）：

```bash
-e WATCH_POLLING=true -e WATCH_POLL_INTERVAL=10
```

轮询会定期比对目录树，代价是延迟与 IO，可配合 `WATCH_EXT_ALLOW` 缩小开销。

## 🛠️ 开发指南

### 本地开发环境

```bash
# 1. 创建虚拟环境
python -m venv .venv

# 2. 激活
source .venv/bin/activate      # Windows: .venv\Scripts\activate

# 3. 安装依赖
pip install -r requirements.txt

# 4. 设置环境变量
export FNOS_HOST="your-server:port"
export FNOS_USERNAME="your-username"
export FNOS_PASSWORD="your-password"

# 5. 单次扫描
python fnPhotoScan.py

# 6. 监听模式（本地直接监听宿主机目录）
export WATCH_PATHS="$HOME/Photos"
python fnPhotoScan.py --watch
```

### 命令行参数

| 命令 | 说明 |
|------|------|
| `python fnPhotoScan.py` | 单次扫描（兼容旧用法） |
| `python fnPhotoScan.py --scan` | 单次扫描 |
| `python fnPhotoScan.py --watch` | 目录监听常驻进程 |

### 目录结构

```
fnPhotoScan.py   # 扫描核心：签名、登录、文件夹扫描、互斥锁、CLI
watcher.py       # 目录监听：事件过滤、防抖聚合、扫描调度
entrypoint.sh    # 容器入口：监听守护 + crond 兜底 + 日志统一输出
sdk/             # FNOS 客户端（WebSocket 登录）
```

## 🔧 故障排除

**容器启动后立即退出**
- 检查环境变量是否完整：`docker logs <container-id>` 会直接提示缺失项
- 校验单独跑通：`docker run --rm ... python fnPhotoScan.py --scan`

**文件变动不触发扫描**
1. 确认 `WATCH_PATHS` 与 `docker inspect` 里的 `Mounts` 目标路径**完全一致**
2. `docker exec <container> ls -la /volume2/homes/godlong/Photos` 应有内容
3. 日志里出现 `👀 检测到目录变动` 说明事件已收到；未出现则多半是网络挂载 → 开 `WATCH_POLLING=true`
4. `docker logs` 中看到「降级为轮询模式」表示 inotify 不可用，已自动切换

**扫描过于频繁**
- 提高 `WATCH_DEBOUNCE` 与 `WATCH_COOLDOWN`
- 用 `WATCH_EXT_ALLOW` 只关注照片/视频扩展名
- 确认缩略图目录已被忽略（群晖 `@eaDir`、QNAP `.@__thumb`，自定义目录用 `WATCH_IGNORE_DIRS` 追加）

**日志里出现「已有扫描任务在执行，本次触发跳过」**
- 正常现象：监听与 cron 撞车时由文件锁去重，无需处理

**日志里出现「未等到返回（服务端可能仍在扫描）」或 `HTTP 504`**
- FNOS 的 `folder/scan` 是**同步接口**，大相册一次扫描要几分钟，会被前置反向代理在 60s 处截断（504）
- **扫描任务本身仍在服务端继续**，可用任务面板接口确认：`/p/api/v1/task-panel/list` 中 `state=scanning`
- 本项目对该异常只记录不中断，因此整轮仍会跑完并清理任务；换个判断标准看日志即可

**日志里出现「Folder is scanning, please do not scan repeatedly」**
- FNOS 自身的去重：该文件夹已有一轮扫描在跑，本次提交被拒（并非失败）
- 新一轮触发要等上一轮扫描结束后才生效，兜底由 cron 或下一次文件变动触发

**日志里出现「已有扫描任务在执行，本次触发跳过」**
- 正常现象：监听与 cron 撞车时由文件锁去重，无需处理

**Cron 任务未执行**
- 确认容器内时间：`docker exec <container> date`
- 检查 cron 配置：`docker exec <container> crontab -l`

**认证失败 / 连接 FNOS 失败**
- 确认账号密码与权限，验证连通性：`docker exec <container> ping <fnos-host>`

### 调试模式

```bash
# 进入容器
docker exec -it fn-photo-scan /bin/sh

# 查看环境变量
env | grep -E 'FNOS|WATCH|CRON'

# 手动跑一次扫描
cd /app && python fnPhotoScan.py --scan

# 实时日志（容器内文件）
tail -f /var/log/fnPhotoScan.log
```

## 📄 许可证与版权

**版权信息**
作者: godlong
邮箱: godlong.cn@gmail.com

**使用说明**
本项目仅供学习和参考使用，请遵守相关法律法规和服务条款。

## 🤝 贡献指南

1. Fork 本仓库
2. 创建功能分支 (`git checkout -b feature/AmazingFeature`)
3. 提交更改 (`git commit -m 'Add some AmazingFeature'`)
4. 推送分支 (`git push origin feature/AmazingFeature`)
5. 开启 Pull Request

## 📞 支持与反馈

- 📧 邮箱：godlong.cn@gmail.com
- 🐛 提交 Issue

**提示**：在生产环境中使用前，请务必充分测试，确保脚本行为符合预期。
