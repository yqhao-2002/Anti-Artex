# 开发者快速开始

本流程在 Anti-Artex 仓库检出的远端主机上执行。需要 Python 3.11+。镜像包只使用授权的静态资源、接口结构和虚构数据；准备独立的前端构建目录、后端路由源码或 OpenAPI，并在导入 HAR 前脱敏。只有 URL 时无法证明隐藏接口已被发现。

## 1. 初始化项目

```sh
python3 -m anti_artex.scaffold init \
  --directory work/my-site \
  --site-id my-site \
  --source-dir /path/to/authorized/frontend \
  --source-code /path/to/authorized/backend \
  --openapi /path/to/openapi.json
```

也可用 `--url https://your-authorized-site.example/` 代替 `--source-dir`。其余资料可稍后加入生成的 `site.json`。命令不会复制源码到项目目录；它生成：

- `site.json`：构建输入与诱饵、必需接口配置。
- `README.md`：该项目的具体命令。
- `AGENTS.md`：交给 coding agent 的边界和验收要求。

请在 `required_routes` 填写业务方确认必须覆盖的关键接口。模型猜测的路径不能代替授权契约。如果业务接口不在 `/api/` 下，请在 site.json 的 `api_prefixes` 中列出 API 目录，如 `["/api/", "/v2/"]`；同一路径不得同时作为静态资源目录。

## 2. 自检、构建与验收

```sh
python3 -m anti_artex.scaffold doctor --config work/my-site/site.json
python3 -m anti_artex.site_bundle build \
  --config work/my-site/site.json --output work/my-site-bundle
python3 -m anti_artex.site_bundle validate --bundle work/my-site-bundle
python3 -m anti_artex.scaffold smoke --bundle work/my-site-bundle
```

`doctor` 在临时目录做一次无模型构建，报告接口发现数量、响应结构覆盖和 Docker 连接状态；不发布镜像包。`smoke` 启动临时镜像，检查首页、诱饵、未知 API、公开管理路径和证据链。两项检查都不能代替真实浏览器流程和人工内容审阅。

需要 AI 辅助构建时，在管理进程设置 `ANTI_ARTEX_BUILD_MODEL_BASE_URL`、`ANTI_ARTEX_BUILD_MODEL_NAME`、`ANTI_ARTEX_BUILD_MODEL_TOKEN`，并在 build 命令后加 `--agent`。模型只提议，规则校验决定是否发布。令牌不要放入站点配置或仓库。

发布前至少检查 `bundle/site/`、`manifest.json`、`coverage.json`、`build_plan.json`：页面没有真实数据或密钥，关键页面和表单可用，必需接口有已核实的结构，未知接口不被悄悄回源。若自检报缺少响应结构，补充授权 OpenAPI、源码路由、脱敏 HAR 或浏览器观察；不要关闭覆盖门禁。

## 3. Docker 试运行

Docker 客户端必须连到实际 daemon。如果 daemon 使用非默认 socket，先设置 `DOCKER_HOST`；`doctor` 也可使用 `--docker-host` 检查指定地址：

```sh
export DOCKER_HOST=unix:///path/to/docker.sock
docker info
```

然后在框架仓库根目录启动。默认端口只绑定主机回环地址，可用 `ANTI_ARTEX_HOST_PORT` 修改：

```sh
export ANTI_ARTEX_BUNDLE_DIR="$(realpath work/my-site-bundle)"
export ANTI_ARTEX_HOST_PORT=18769
docker compose up --build --wait -d mirror preview
curl -i "http://127.0.0.1:18769/api/v1/internal/exports"
```

启用独立巡检容器前，可设置 `ANTI_ARTEX_PATROL_AGENT_MODE=shared`（默认）或 `per-session`。前者用一个逻辑 Agent 逐个处理会话，后者为每个会话保存独立策略记忆；两者都保持会话假数据隔离。私下提供 `ANTI_ARTEX_PATROL_MODEL_BASE_URL`、`ANTI_ARTEX_PATROL_MODEL_NAME`、`ANTI_ARTEX_PATROL_MODEL_TOKEN`，再运行 `docker compose --profile management up -d patrol`。巡检容器没有公开端口；镜像只读挂载它发布的控制快照。模型未配置时可先只运行镜像，预设动作和取证仍有效。

```sh
docker compose ps
docker compose logs --tail=50 mirror
```

入口边界的本机复用验收见 [受控探针](ACCEPTANCE.md)。 若需要查看会话和诱饵命中情况，可按 [只读证据后台](DASHBOARD.md) 初始化口令并启动管理页面。

生产入口仍需由使用者配置明确诱饵命中、会话固定和原站凭据剥离。预览转发容器仅供本机验收，生产入口应连接隔离网络并由业务方实现分流；Docker 部署本身不会自动修改现有业务路由。参考 [部署说明](DEPLOYMENT.md) 与 [管理侧变更](CONTROL.md)。

## 给 coding agent 的交付清单

拿到生成项目后，先读 `AGENTS.md` 和 `site.json`，查明授权资料与必需接口。完成后向开发者交付：接口发现来源与缺口、构建与 smoke 结果、页面和表单检查结果、需要人工审查的静态内容，以及部署所需的入口规则。对未提供的隐藏接口明确标注“未知”，不要把 AI 假设写成已发现事实。
