# 最小侵入部署

现有 Ingress/WAF 继续承载正常流量。Anti-Artex 容器只运行隔离镜像，不连接真实数据库、原站 API 或业务凭据。Docker 本身无法观察请求并分流；使用者需在现有入口增加明确诱饵命中和会话固定规则。

    普通请求 → 现有入口 → 原站
    明确诱饵命中 → 现有入口 → 镜像容器
    同一会话后续请求 → 镜像容器

建议先用 GET /api/v1/internal/exports 触发。User-Agent 等单一特征只能作为弱信号。入口应签发不可伪造的会话标识，向镜像转发请求前去掉原站 Cookie、Authorization 和业务凭据。镜像故障时返回错误，不能回退原站。

## 本地容器样例

先在仓库根目录生成并校验镜像包，再运行容器。若 Docker 使用非默认 socket，先设置 `DOCKER_HOST`：

    python3 -m anti_artex.site_bundle build --config examples/lanport/site.json --output work/lanport-bundle
    python3 -m anti_artex.site_bundle validate --bundle work/lanport-bundle
    docker compose up --build -d
    curl -i http://127.0.0.1:18769/api/v1/internal/exports

compose.yaml 的 mirror 只连接内部网络，preview 容器在本机回环端口转发预览请求。默认只读挂载 work/lanport-bundle 到 /bundle，状态卷挂载到 /state，管理快照卷只读挂载到镜像的 /control。部署其他授权站点时，先构建该站点的镜像包，再设置 ANTI_ARTEX_BUNDLE_DIR 为包的绝对路径。Dockerfile 只包含通用运行器，不打包岚港云或业务源码。容器启动时校验包内资源摘要与接口覆盖；版本切换应使用新的包目录。

预览端口只绑定本机回环地址。容器以非 root 运行；mirror 使用只读文件系统、独立状态卷和内部 Docker 网络。preview 不持有镜像包、证据或模型令牌。生产入口应接入镜像的内部网络并实现分流；生产部署可只启动 mirror 与管理侧巡检，不运行 preview。端口冲突时设置 ANTI_ARTEX_HOST_PORT。

样例镜像包使用 examples/lanport 的虚构站点及 OpenAPI 契约。换成业务方站点前，应在隔离环境中审查生成的 site/、manifest.json、接口覆盖与外链；不能把真实数据或凭据打入镜像。

## 本机入口参考实现

    python3 -m anti_artex.gateway --origin http://127.0.0.1:18765 --mirror http://127.0.0.1:18769 --state-dir work/gateway-state --bundle work/lanport-bundle --port 18768

这个适配器只接受本机 HTTP 上游，用于验证诱饵命中、会话固定、Cookie 隔离、哈希链审计和镜像故障关闭。生产入口需在现有 Ingress/WAF 中实现同一契约，并配置 TLS、可信代理头、容量限制和审计存储。

岚港云样例提供按会话生成的虚构 JSON 附件。其他会话不能读取该资料 ID。入口记录下载路径、路由原因、状态与响应摘要。开源核心不提供可执行载荷或主动获取访问者设备信息的程序。

资料接口的输入边界和业务方 provider 契约见 [附件接口与边界](ATTACHMENTS.md)。管理端上传服务尚未实现，也不暴露在公开镜像端口。

镜像会话证据写在独立状态卷的 evidence.sqlite3 中。巡检 Agent 以独立的管理 profile 运行，不与镜像共用网络，没有公开端口。按需设置 `ANTI_ARTEX_PATROL_AGENT_MODE=shared|per-session`，再设置 `ANTI_ARTEX_PATROL_MODEL_BASE_URL/NAME/TOKEN` 后启动：

    docker compose --profile management up --build -d

管理容器只读挂载证据与镜像包，可写挂载控制快照卷；镜像对控制卷只有只读权限。令牌只提供给管理容器。模型和统一变更接口见 [控制接口](CONTROL.md)，审计核验见 [会话场景](SCENARIOS.md)。
