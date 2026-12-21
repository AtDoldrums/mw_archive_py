# 3D打印本地模型管理工具

![mw_archive](https://aliyun-wb-h9vflo19he.oss-cn-shanghai.aliyuncs.com/use/makerworld_archive.png)

一个面向本地模型管理的工具，支持模型归档、本地 3MF 解析导入、模型库浏览与维护。

## 当前版本
- `v5.8.1`（fork 维护版，基于上游 v5.8.0）
- 更新说明见 [doc/logs/v5.8.0_update_log.md](doc/logs/v5.8.0_update_log.md)
- 本次重点：
  - 新增移动端 H5 页面，并接入主程序 `/h5` 路径直接访问；
  - 完成模型详情、附件下载、配置模型下载、收藏筛选、深色模式等移动端能力补齐；
  - 新增 PWA 支持，安卓与苹果可添加到主屏幕；
  - Docker 构建流程接入 `h5` 前端产物。
- 升级提醒：
  - 本次为功能增强版本，原有桌面端和 API 使用方式不变；
  - 若使用 Docker 部署，建议使用本次新镜像以获得 `/h5` 与 PWA 支持；
  - 若要在手机上安装 PWA，正式环境建议使用 `HTTPS` 访问。

## 核心能力
- 支持本地上传 3MF 后自动解析并入库，快速建立个人模型库
- 支持本地 `3MF` 目录批量导入，自动识别同模型不同配置并聚合到同一个 `LocalModel_*`
- 支持监控目录定时扫描，自动移动已处理文件并输出批量导入汇总
- 支持固定目录一键整理本地 `3MF` 文件，按模型归类、按配置重命名，并分离重复文件
- 支持模型库浏览、搜索、筛选与状态标记（如收藏、已打印）
- 支持首页图库索引缓存与手动全量重建，减少大模型库下的列表等待时间
- 支持手动导入本地模型与附件管理，便于整理历史文件
- 支持缺失文件记录与重试机制，降低导入失败后的手工处理成本
- 支持从归档模型、图片、实例 3MF、说明等内容到本地
- 支持一键重建历史归档页面，版本升级后同步旧数据展示效果
- 支持 Telegram 成功通知、失败告警与机器人链接归档
- 支持 Telegram 命令重试缺失 3MF 下载
- 支持国内 / 国际平台分别配置 Cookie

## 项目结构
```text
mw_archive/
├─ app/
│  ├─ archiver.py
│  ├─ server.py
│  ├─ tg_push.py
│  ├─ notify_dispatcher.py
│  ├─ config/
│  │  ├─ config.json
│  │  ├─ cookie.json
│  │  ├─ gallery_flags.json
│  │  ├─ gallery_index.json
│  │  └─ local_batch_import_state.json
│  ├─ data/
│  ├─ logs/
│  ├─ organize/
│  ├─ static/
│  ├─ templates/
│  └─ watch/
├─ plugin/
│  ├─ chrome_extension/
│  │  ├─ mw_quick_archive_ext/
│  │  └─ 使用说明.md
│  └─ tampermonkey/
│     ├─ mw_quick_archive.user.js
│     └─ 使用说明.md
├─ scripts/
├─ doc/
├─ Dockerfile
├─ docker_build.sh
└─ update.sh
```

## 页面
![主页](doc/screenshot/主页.png)
![模型详情](doc/screenshot/模型详情.png)

## 运行环境
- Python `3.10+`（建议 `3.11`）
- 依赖见 [app/requirements.txt](app/requirements.txt)
- 可选：Docker

## 本地启动
```bash
cd app
python -m venv .venv
# Windows
. .venv/Scripts/activate
# macOS/Linux
# source .venv/bin/activate
pip install -r requirements.txt
python server.py
```

默认地址：
- 模型库：`http://127.0.0.1:8000/`
- 配置页：`http://127.0.0.1:8000/config`

## Docker 启动
推荐先在宿主机创建目录：
- `app/data`
- `app/logs`
- `app/config`
- `app/watch`
- `app/organize`

注意：
- `app/config` 现在是推荐挂载项；
- 即使这个目录是空的，容器首次启动后也会自动生成默认配置文件；
- `app/watch` 用于本地批量导入监控目录，推荐单独挂载到宿主机；
- `app/organize` 用于本地 3MF 整理目录，推荐单独挂载到宿主机；

### 直接拉取
```bash

 docker run -d \
  --name mw-archiver \
  -p 8000:8000 \
  -v $PWD/app/data:/app/data \
  -v $PWD/app/logs:/app/logs \
  -v $PWD/app/config:/app/config \
  -v $PWD/app/watch:/app/watch \
  -v $PWD/app/organize:/app/organize \
  sonicming/mw-archiver:latest
```

如果网络问题可以更换镜像源 `docker.1ms.run/sonicming/mw-archiver:latest`

### 本地构建
```bash
bash docker_build.sh

docker run -d \
  --name mw-archiver \
  -p 8000:8000 \
  -v $PWD/app/data:/app/data \
  -v $PWD/app/logs:/app/logs \
  -v $PWD/app/config:/app/config \
  -v $PWD/app/watch:/app/watch \
  -v $PWD/app/organize:/app/organize \
  mw-archiver
```

### Docker 参数详细说明
- `-d`：后台运行容器。
- `--name mw-archiver`：为容器指定名称，便于 `docker logs`、`docker stop` 管理。
- `-p 8000:8000`：映射容器 `8000` 端口到宿主机 `8000`。
- `-v $PWD/app/data:/app/data`：持久化归档数据目录。
- `-v $PWD/app/logs:/app/logs`：持久化日志目录，便于排查失败、缺失下载等问题。
- `-v $PWD/app/config:/app/config`：持久化配置目录，保存通知配置、Cookie 配置、模型库状态配置。空目录也可自动初始化。
- `-v $PWD/app/watch:/app/watch`：持久化本地批量导入监控目录，适合宿主机直接投放 `3MF` 文件。
- `-v $PWD/app/organize:/app/organize`：持久化本地 3MF 整理目录，适合配置页点击“开始整理”后统一处理。
- `sonicming/mw-archiver:latest`：使用的镜像及版本标签。

## Docker Compose 启动
创建 `docker-compose.yml` 文件：

```yaml
version: '3.8'

services:
  mw-archiver:
    image: sonicming/mw-archiver:latest
    container_name: mw-archiver
    ports:
      - "8000:8000"
    volumes:
      - ./app/data:/app/data
      - ./app/logs:/app/logs
      - ./app/config:/app/config
      - ./app/watch:/app/watch
      - ./app/organize:/app/organize
    restart: unless-stopped
```

然后执行：

```bash
docker-compose up -d
```

## 配置说明
### 配置文件
一般不用手动修改，程序会自动维护。

当前配置目录：`app/config/`

主要文件：
- [app/config/config.json](app/config/config.json)
- [app/config/cookie.json](app/config/cookie.json)
- [app/config/gallery_flags.json](app/config/gallery_flags.json)
- [app/config/local_batch_import_state.json](app/config/local_batch_import_state.json)
- `app/config/local_3mf_organizer_state.json`（运行后自动生成）

`config.json` 示例：

```json
{
  "download_dir": "./data",
  "cookie_file": "./config/cookie.json",
  "logs_dir": "./logs",
  "local_batch_import": {
    "enabled": false,
    "watch_dirs": ["./watch"],
    "processed_dir_name": "_imported",
    "failed_dir_name": "_failed",
    "scan_interval_seconds": 300,
    "max_parse_workers": 2,
    "notify_on_finish": true,
    "duplicate_policy": "skip"
  },
  "local_3mf_organizer": {
    "root_dir": "./organize",
    "mode": "move"
  },
  "notifications": {
    "telegram": {
      "enable_push": false,
      "bot_token": "",
      "chat_id": "",
      "web_base_url": "http://127.0.0.1:8000"
    },
    "wecom": {
      "enable_push": false,
      "enable_command": false
    }
  }
}
```

### 本地批量导入
- 监控目录默认是 `app/watch/`
- 只处理本地导入模型，生成或更新 `LocalModel_*`
- 不会和在线归档 `MW_*` 混合
- 导入成功或判重跳过后，源文件会移动到 `watch/_imported/`
- 导入失败后，源文件会移动到 `watch/_failed/`
- 移动完成后会自动清理原路径上的空文件夹
- 配置页会显示：
  - 最新扫描记录
  - 最近 5 次成功记录
  - 每次处理的耗时、处理数量、成功 / 跳过 / 失败统计
- 推送标题区分：
  - 监控目录导入完成
  - 手动目录导入完成

推荐使用方式：
- 少量文件：手动导入弹窗里直接“选择目录批量导入”
- 大量文件：先把文件放进 `watch` 目录，再到配置页手动点击“立即扫描并导入”
- 如果是 Docker 部署，推荐把宿主机目录映射到 `app/watch`

### 本地 3MF 整理
- 固定整理目录默认是 `app/organize/`
- 入口在配置页“其他功能”中的“本地 3MF 整理”
- 配置项包括：
  - 整理目录
  - 处理模式：`move` / `copy`
- 点击“开始整理”后会在目标目录下自动生成：
  - `整理完成/`
  - `重复文件/`
  - `整理失败/`
  - `整理报告/`
- 模型目录命名规则：
  - 有 `DesignModelId`：`MW_<作者名>_<模型名>`
  - 无 `DesignModelId`：`Others_<作者名>_<模型名>`
  - 若缺少作者信息，则不拼接作者段
- 配置文件命名优先使用 `ProfileTitle`，若标题过弱则回退到原始文件名
- 配置页会显示最近一次整理记录、耗时和最近报告路径
- Docker 部署时建议把宿主机目录映射到 `app/organize`

### 收藏夹自动同步（国内站，v5.8.1 新增）
把 makerworld.com.cn 收藏的模型自动归档到本地，避免模型下架后丢失。入口在配置页「配置信息」中的「收藏夹自动同步（国内站）」面板，默认关闭。

使用步骤：
1. 先在配置页保存国内站（cn）Cookie；
2. 点「探测收藏接口」确认能拉到收藏数量（探测只读取收藏列表，不归档；收藏接口为非官方接口，可能随站点调整变化，探测结果会显示命中的接口与数量）。接口逻辑为先拉收藏夹列表、再逐个收藏夹拉取夹内模型并汇总去重，探测显示的收藏夹数与模型数可对照站点核对；
3. 探测成功后再打开「启用自动同步」并保存。

行为说明：
- 首次启用会把全部收藏纳入待补队列分批补存，本地已归档的自动跳过；之后按轮询间隔（默认 6 小时）同步新增收藏，新收藏优先于补存队列；
- 限速：每日归档上限默认 60 个、模型间隔默认 120 秒，均可在面板调整；状态保存在 `config/favorites_sync_state.json`，重启后断点续跑；
- 归档时间窗口：定时轮询照常检查新收藏并入队，但实际归档默认只在凌晨 2-8 点窗口内执行（面板可改起止小时，起止相同表示全天不限，支持跨午夜如 23-5；后台会在窗口开始时刻唤醒开跑，归档中跨出窗口则当前模型完成后停下）；点「立即同步」绕过窗口立即归档。窗口判定、每日上限的日期切分等全部时间计算使用配置时区 `timezone`（默认 `Asia/Shanghai`，zoneinfo），不依赖容器 `TZ` 环境变量（NAS 容器常为 UTC，否则凌晨窗口会偏移到白天）；时区加载失败时回退本地时间并记录日志，面板窗口信息行会标明；
- 单个模型失败会自动重试，累计失败 3 次后标记失败不再自动重试，可在面板点「重置失败」恢复；
- 疑似 Cookie 失效或触发验证时会立即暂停并发送通知，更新 Cookie 后点「立即同步」即可恢复；
- 取消收藏不会删除本地已归档模型，本地归档只增不删；
- 每轮同步有新增/成功/失败时发送汇总通知（复用 Telegram / 飞书通知配置），无变化不打扰。

对应配置写入 `config.json` 的 `favorites_sync` 字段：`enabled`、`poll_interval_hours`、`daily_cap`、`min_interval_seconds`、`archive_window_start_hour`（默认 2）、`archive_window_end_hour`（默认 8）、`timezone`（默认 `Asia/Shanghai`）、`platform`（目前仅 `cn`）。旧配置没有窗口/时区字段时自动按默认 2-8、Asia/Shanghai 生效。

### 前端加载优化（v5.8.4）
- 画廊封面/头像、详情页轮播与配图走 `/api/thumb/{model_dir}/{path}?w=` 缩略图（JPEG，落盘缓存于数据目录 `.thumbs/`，按源文件 mtime/大小失效；需 Pillow，缺失或生成失败自动回退原图，灯箱仍看原图）；
- 图片与带版本号的静态资源返回长缓存 `Cache-Control: immutable`（保留 ETag 条件请求），API JSON 启用 gzip；
- `/api/gallery` 只下发卡片字段（不再带 summary 全文），支持 `?limit=&offset=` 分页（不带参数仍返回数组，兼容旧前端）；画廊前端增量渲染（20/批无限滚动）不变；
- 接口端点改为同步 def 由线程池执行，归档下载进行时不再阻塞事件循环。

### 3MF 下载请求模式（v5.8.6）
旧实现对每个打印配置生成最多约 32 个候选下载 URL 逐个请求、失败后 curl 全量重放，多配置模型一次归档可产生数百次下载接口请求，极易触发 MakerWorld 风控/验证，表现为 Cookie 频繁失效。v5.8.6 改为：候选压到个位数且 `api.bambulab.cn/.com` 优先（Bearer token、无 Cloudflare 页）；成功候选模板进程内缓存，后续配置只试 1 个；配置之间限速 1.5 秒；遇 429 或验证页立即停止本配置的其余候选并记录失败原因（`rate_limited`/`challenge`，日志只汇总各候选 host 与状态码，不记 Cookie/token/响应体）；curl 兜底仅在全部请求网络异常时试第一个候选。

### 国内 / 国际平台 Cookie
`cookie.json` 当前按平台分组：

```json
{
  "cn": [],
  "global": [],
  "_meta": {
    "rr_index": {
      "cn": 0,
      "global": 0
    }
  }
}
```

### 完整 Cookie 获取
随便打开一个模型，按 `F12`，选择 `Network`，然后刷新页面，找到请求，复制完整 `Cookie`。

![cookie](doc/screenshot/完整cookie获取.png)

### Tampermonkey 油猴脚本
- 说明文档：[plugin/tampermonkey/使用说明.md](plugin/tampermonkey/使用说明.md)
- 当前菜单项包括：
  - `⚙️ 设置后端地址与手动 Cookie`
  - `归档当前模型`
  - `重新下载缺失 3MF 文件`
  - `🍪 手动 Cookie 同步到后端`

### Telegram 机器人命令
- `/help`：查看命令说明
- `/cookies`：查看当前 Cookie 状态
- `/count`：查看已归档模型数
- `/search 关键词`：搜索本地模型
- `/url`：查看在线地址前缀
- `/seturl 地址`：设置在线地址前缀
- `/redl`：重新下载缺失的 3MF 文件

**Cookie 失效问题：**
有时候 Cookie 并不是真的失效，而是触发了验证，需要先手动下载一个模型完成验证。

![cookie手动验证](doc/screenshot/cookie手动验证.png)

之后尽快在控制台重新下载模型：

![重新下载](doc/screenshot/重新下载.png)

## 常用流程
1. 在 `/config` 设置国内 / 国际平台 Cookie 与通知配置。
2. 在 `配置/模型归档` 页面输入模型链接执行归档，或通过 Telegram 发送模型链接触发归档。
3. 如果要批量导入本地文件：
   - 少量文件可在手动导入弹窗中选择目录直接导入
   - 大量文件建议先放到 `watch` 目录，再到配置页点击“立即扫描并导入”
4. 若同模型再次归档，系统自动执行更新。
5. 归档历史样式升级时，点击“其他功能”中的“一键更新历史归档”。
6. 在 `/` 模型库查看、筛选、标记和打开本地模型页面。

注：为减少触发验证，目前同一时间仍建议一次归档一个模型。

## API 清单
> 详细的接口、传参示例和返回说明，请参见完整的 [API 接口文档 (doc/api.md)](doc/readme/api.md)

## 插件说明
Chrome 插件：
- 一键归档
- 目录：`plugin/chrome_extension/mw_quick_archive_ext`
- 说明：[plugin/chrome_extension/使用说明.md](plugin/chrome_extension/使用说明.md)

油猴脚本：
- 一键归档
- 文件：`plugin/tampermonkey/mw_quick_archive.user.js`
- 说明：[plugin/tampermonkey/使用说明.md](plugin/tampermonkey/使用说明.md)
- 直接安装插件地址 [地址](https://github.com/sonicmingit/mw_archive_py/raw/refs/heads/main/plugin/tampermonkey/mw_quick_archive.user.js)

## 文档目录
- [api.md (API 接口文档)](doc/readme/api.md)
- [meta.json 字段说明](doc/readme/meta_json_fields.md)
- [Bug 跟踪说明与模板](doc/bugs/README.md)
- [需求开发记录说明与模板](doc/plan/README.md)
- [版本日志说明与模板索引](doc/logs/README.md)
- [update.sh 使用说明](doc/readme/update_sh_usage.md)
- [项目架构与功能文档.md](doc/archives项目架构与功能文档.md)

## License
本项目采用 [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) 开源协议。

本仓库为上游项目 [sonicmingit/mw_archive_py](https://github.com/sonicmingit/mw_archive_py) 的 fork 维护版，保留上游出处与署名；上游 README 声明采用 Apache License 2.0 但仓库未附 LICENSE 文件，本 fork 已补入官方 LICENSE 文本（见仓库根目录 `LICENSE`）。
