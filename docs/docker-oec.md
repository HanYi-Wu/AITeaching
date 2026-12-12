# OEC：Docker 内网部署预览

当前为开发预览，不是 2.0 正式发行包。前置条件：Linux、Docker Engine、带 `--wait` 的 Compose 和本地持久磁盘。先核对主机、CPU 架构、可用内存、剩余磁盘及已有服务。不要覆盖旧目录或在已有数据卷上试装。

| 容器 | 用途 | 对外发布 |
| --- | --- | --- |
| web | Caddy 提供前端、压缩和 API 反向代理 | 默认仅主机 127.0.0.1:8080 |
| api | FastAPI，单进程；账号、题库、试卷、答卷与配置持久化到 app-data | 无 |
| ocr | 简中和英文 Tesseract；只接收单页，私有网络，无业务数据卷 | 无 |
| mysql（选装） | 记录作答在线心跳，不迁移业务数据；独立 heartbeat-data 卷 | 无 |

## 1. 预检与启动

在目标机的独立源码目录中执行，确认项目名和端口未被使用。预览默认只监听回环地址，避免他人在管理员初始化前抢先注册。不要将数据库或本机配置上传至镜像。

```sh
uname -m
free -h
df -h .
docker version
docker compose version
docker compose ls -a
ss -ltn
```

以下命令在同一个 shell 执行。低配机建议先用默认组合，不额外常驻 MySQL。若决定启用 MySQL，执行完下面四行 export 后，先按第 3 节准备密钥并调整 COMPOSE_FILE，再从 config 检查开始继续。

```sh
export COMPOSE_PROJECT_NAME=originreach-oec-preview
export COMPOSE_FILE=compose.yaml
export COMPOSE_PARALLEL_LIMIT=1
export OR_BIND=127.0.0.1 OR_PORT=8080
docker compose config --quiet
docker compose build
docker compose up -d --wait --wait-timeout 180
docker compose ps
docker compose exec -T api python - --before-bootstrap < deploy/docker/check.py
```

构建需获取基础镜像、系统与项目依赖。内存不够时，在同架构构建机上用相同项目名构建，按 `docker compose config --images` 列出的镜像逐一保存、校验、传输并在 OEC 上加载，启动时用 `--no-build`。不要在考试时编译。预览不包含完整 TeX、Office 转换套件或桌面扩展安装器。

## 2. 初始化和访问

在管理员电脑上，将下列主机名替换成确认过的 IP，并核对 SSH 主机指纹。不要把 SSH 密码写入脚本或作为平台密码。

```sh
ssh -N -L 18080:127.0.0.1:8080 whenry@OEC_IP
```

浏览器打开 `http://127.0.0.1:18080/`，创建管理员后退出并重新登录。在 OEC 上执行：

```sh
docker compose exec -T api python - < deploy/docker/check.py
```

自检经过 Web 入口检查主页、静态缓存、路由、API、匿名拒绝、工作区和管理员状态，另测真实 OCR 样图以及可选 MySQL 查询。未通过时保留回环绑定，查看 `docker compose logs --tail 60 web api ocr`。自检不会创建用户。

通过后仅在隔离的测试内网开放。将 `OEC_IP` 替换为主机实际内网 IP；对外使用或处理真实账号和成绩前，接入有可信证书的 HTTPS 入口并限制来源。当前内置入口只提供 HTTP。

```sh
export OR_BIND=OEC_IP
docker compose up -d --no-deps --wait web
docker compose port web 8080
```

访问地址为 `http://OEC_IP:8080/`。确认端口仅绑定预期接口。新终端需要恢复相同的项目名、文件组合和绑定参数，或将这些非敏感配置写入独立部署目录的本地 `.env`。不要用不同的项目名误开一个空实例。

## 3. 可选：分离 MySQL 心跳

仅在新环境生成独立密码。父目录只允许部署用户进入，容器通过只读文件读取。已有密钥或数据库卷时必须沿用原密钥，不能重新生成。以下 Linux 示例遇到同名文件会停止。

```sh
(
  set -euC
  mkdir -m 700 secrets
  umask 022
  openssl rand -hex 32 > secrets/presence_password
  openssl rand -hex 32 > secrets/mysql_root_password
)
export COMPOSE_FILE=compose.yaml:compose.mysql.yaml
```

检查生成是否成功后再使用第 1 节的构建和启动命令，保留双文件设置。数据库表只在空卷初始化时创建。MySQL 失败时，在线心跳退回 SQLite，30 秒后允许再次连接；不影响成绩归属。默认 OCR 仅同时处理一页，长边缩到 2400 以内，限制单图 25 MiB、原图 4000 万像素，低内存解码限制 1600 万像素。默认 384 MiB、0.75 CPU 是容器上限，不是实测占用。可调整 `OR_OCR_MEMORY` 和 `OR_OCR_CPUS`。

## 4. 核对与回退

- 检查 `docker stats --no-stream`，验证新建班级、发布、学生交卷、成绩和重启后数据。按[路线图](roadmap-2.0.md)在独立测试数据上压测。
- 默认命名卷路径为容器内 `/data`，其中 `platform/.solaire/platform.db` 为主库，`workspace` 存放资料，`config` 存放配置。勿在网络共享盘运行 SQLite，也不要将同一卷挂到多个 API 实例。定期将加密备份移出主机并演练恢复。
- 更换版本前记下镜像 ID、配置与卷名。无作答时停止写入，完整快照数据卷及密钥；不要只复制运行中的数据库主文件。先用副本验证恢复和升级。仅前端变化可执行 `docker compose up -d --no-deps --build web`。
- 测试失败可执行 `docker compose stop` 停止该预览项目，保留卷并继续使用原服务。不要删除卷。涉及数据库升级时，先核验切换后的新增答卷，再用匹配的镜像和快照恢复。
