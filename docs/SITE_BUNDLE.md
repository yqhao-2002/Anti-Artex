# 通用镜像包 v1

业务方提供授权前端资源和接口结构，构建器生成只包含静态站点、假接口契约与路由元数据的镜像包。业务源码只用于发现接口，不会复制进镜像包或运行器镜像。

## 构建与运行

在仓库根目录执行：

    python3 -m anti_artex.site_bundle build --config examples/lanport/site.json --output work/lanport-bundle
    python3 -m anti_artex.site_bundle validate --bundle work/lanport-bundle
    docker compose up --build -d

每次构建使用新目录；已存在的输出目录不会被覆盖。包包括 site/、manifest.json、coverage.json、build_plan.json 和 bundle.json；启用 --agent 时另有 construction_report.json。bundle.json 记录站点 ID、构建 ID、诱饵路径及文件 SHA-256。校验可发现包文件的意外改动；它不是数字签名，不能证明构建者身份。

Dockerfile 只装通用运行器。compose.yaml 用 ANTI_ARTEX_BUNDLE_DIR 指向包目录，默认使用 work/lanport-bundle；挂载为只读 /bundle，独立可写状态卷是 /state。镜像启动时再次校验包，缺失结构或资源摘要不符就拒绝启动。远端的 Docker daemon 使用非默认 socket；设置正确的 `DOCKER_HOST` 后已完成镜像与本机预览容器验收。

本地入口参考网关可传 --bundle work/lanport-bundle，读取同一份诱饵路径。生产 Ingress/WAF 需另行实现相同的诱饵命中与会话固定规则。

## 配置格式

examples/lanport/site.json 是可复制的 v1 样例：

- format_version、site_id：必填。site_id 是小写短标识。
- source_dir 或 url：二选一。source_dir 指向已授权的前端构建资源；url 只抓取公开同源页面和静态资源，不带登录凭据、不请求 API。
- source_code、openapi、har、browser_inventory：可选的接口发现来源。文件路径相对配置文件所在目录解析。HAR 和浏览器观察器只保留字段形状。
- canary_paths：精确 GET 路径列表，必须在镜像中可访问；默认内置虚构资料目录。自定义诱饵也进入 Build Plan 标记和巡检信号，并禁止管理侧改写诱饵 API 响应。
- api_prefixes：API 路径目录前缀，默认 `["/api/"]`；例如站点使用 `/v2/accounts` 时加入 `/v2/`。已声明的接口按路径处理，前缀内未知路径返回 404。前缀不要覆盖真实静态资源目录。
- required_routes：业务方必须覆盖的 method/path 列表。任何已发现接口缺少响应结构、必需接口未发现或诱饵路径不可访问，构建都会失败，且不会发布半成品。
- fake_data：目前固定为 schema_generated、404 未知 API、isolated 会话状态。额外的任意假业务规则尚未开放。
- mock_actions：可选，仅允许将已发现的 POST 路由指定为 ack、advance 或 note；这些动作使用现有受限假状态实现。

覆盖报告只能证明已发现接口的结构完整，不能证明服务端隐藏路由已全部发现。上线前应核对正常业务流程，审查 site/ 是否包含不应公开的静态内容，并提供后端路由、OpenAPI 和脱敏观察资料以补足覆盖。

## 当前验收

自动化测试用岚港云和第二套临时虚构站点构建两个不同镜像包，同一 MirrorServer 能分别服务假 API；还检查缺失结构时不发布、未知诱饵或必需接口被拒绝、文件篡改时启动失败以及状态目录与只读包分离。

可选的构建时 AI 与敏感接口排序见 [Build Plan](BUILD_PLAN.md)；站点文件构造见 [Coding Agent 构造](SITE_AGENT.md)。
