# Anti-Artex

面向授权网站的隔离镜像与诱饵研究原型。当前仓库包含一个可运行的通用镜像构建器、假 API 运行器，以及虚构的「岚港云」样例。**镜像不会连接原站数据库或代理请求到原站 API。**

## 当前能做什么

- 从部署者提供的前端构建目录复制 HTML、JavaScript、CSS 和静态资源；或从一个公开 URL 有界抓取同源页面及资源。URL 模式不带登录凭据，不请求 API。
- 从前端调用、页面接口文档、常见源码路由声明、OpenAPI 和 HAR 合并接口清单，记录每条接口的来源。
- 从 OpenAPI、HAR 或授权浏览器流程推出响应结构。HAR 导入器和浏览器观察器只在清单中保存字段与类型，不保存样本值。构建结果提供缺失结构清单；结构不完整时运行器拒绝启动。
- Build Agent 在管理侧统一生成受限的 Build Plan 和假站点文件；接口枚举与发布门禁仍由规则校验。
- Build Agent 可在隔离副本中检查授权文件并编辑 HTML、CSS 和 JavaScript，补充虚构页面、表单和本地假流程；未知接口或外连会阻止发布。
- 按接口结构生成合成响应，使用独立 SQLite 保存会话状态。岚港云契约中的创建、确认、推进和添加记录操作可修改假数据。
- 对已声明接口按路径而非固定 /api 前缀分发；业务方可配置 api_prefixes，使未知 API 返回 404。没有回退到真实后端的路径。页面带限制外部连接的 CSP。
- 镜像运行预设诱饵动作和哈希链审计；独立管理侧的 Patrol Agent 根据固定行为标签发布经校验的会话假数据、API 响应、页面或表单快照。

Patrol 默认用一个逻辑 Agent 处理所有可疑会话，也可用 `ANTI_ARTEX_PATROL_AGENT_MODE=per-session` 为每个会话保留独立策略记忆；两种模式的假数据都按会话隔离。AI 的变更在后续请求生效，镜像应答不等待模型。巡检默认有持久化调用额度和单会话冷却时间。

## 快速开始

面向新站点的初始化、自检、构建、验收与 Docker 部署步骤见 [开发者快速开始](docs/QUICKSTART.md)。

需要 Python 3.11+。JSON 格式的 OpenAPI 无额外依赖；YAML 需要安装 PyYAML。

在仓库根目录执行：

    python3 -m anti_artex.site_bundle build --config examples/lanport/site.json --output work/lanport-bundle
    python3 -m anti_artex.site_bundle validate --bundle work/lanport-bundle
    python3 -m anti_artex.mirror_server --mirror work/lanport-bundle --state-dir work/lanport-state --require-bundle --port 18767

默认只监听 127.0.0.1。访问 http://127.0.0.1:18767/ 可以查看由快照和假 API 构成的岚港云镜像。停止来源网站后，这个镜像仍可独立运行。

部署者也可以在站点配置中用 url 替代 source_dir，捕获授权的公开同源页面及静态资源；部署仍通过同一个 site_bundle build 命令生成镜像包。URL 模式不带登录凭据，也不请求 API。

浏览器流程观察是可选的，需安装浏览器依赖与 Chromium。步骤文件只放在本机或受控远端，不要提交包含登录信息的步骤文件：

    pip install -e '.[browser]'
    python -m playwright install chromium --only-shell
    python -m anti_artex.browser_inventory \
      --url https://your-authorized-site.example/ \
      --steps /private/steps.json \
      --output /private/browser-inventory.json

在站点配置 `site.json` 中加入 `browser_inventory` 文件路径。步骤文件支持显式的 goto、click、fill 和 wait；程序不会自行提交表单。

初始化项目时使用 `--source-dir` 指向前端构建目录、`--source-code` 指向项目源码，或编辑 `site.json` 中对应字段。源码仅用于枚举路由，不会复制进镜像。请检查生成的 site/ 与 manifest.json；HTML 或前端资源若含有真实数据，仍需在发布前移除。外部绝对 URL 会使构建失败，直到部署者完成映射或清理。

## 接口枚举的边界

仅凭网站 URL 无法枚举服务端隐藏路由、登录后路径和运行时拼接的所有 URL。推荐同时提供：

1. 前端构建资源：发现可见调用和页面接口文档。
2. 后端源码：发现常见路由声明。当前支持 Python HTTP Handler、常见装饰器及部分 JavaScript/Go 风格声明；复杂框架需要新增适配器。
3. OpenAPI：提供路径、方法和响应结构。
4. 浏览器流程观察：补充运行时拼接的接口，只输出字段结构。
5. **脱敏** HAR：补充实际业务流程观察到的请求和响应形状。导入器不持久化 HAR 的原始值。

manifest.json 的 coverage 会列出发现数量和缺失响应结构。接口被发现不等于已覆盖全部功能。生成的假接口应在部署前用正常业务流程核对。

## 架构与下一阶段

整体模块边界与分阶段接入方式见 [项目骨架](docs/ARCHITECTURE.md)。

- anti_artex/scaffold.py：新站点初始化、预检和临时验收。
- anti_artex/mirror_builder.py：离线页面捕获与多来源接口清单。
- anti_artex/site_bundle.py：站点配置、覆盖门禁、版本化镜像包与校验。
- anti_artex/build_agent.py：构建期统一模型 Agent；build_plan.py 负责敏感接口复核优先级。
- anti_artex/site_agent.py：构建时 coding agent 的受限站点文件改动与校验。
- anti_artex/mirror_server.py：静态资源、合成响应、虚构附件与隔离状态。
- anti_artex/preview_proxy.py：本机预览入口；镜像容器保持内部网络隔离。
- anti_artex/dashboard.py：只读管理后台，验证并展示入口与镜像的会话证据；通过独立代理仅在管理回环端口访问。
- anti_artex/gateway.py：诱饵命中后的本机会话分流与审计参考实现。
- anti_artex/ingress_template.py：从镜像包生成 Nginx 分流与诱饵限流模板。
- anti_artex/scenario.py：镜像证据链和预设动作。
- anti_artex/patrol_agent.py、anti_artex/control.py：管理侧巡检和统一受限变更接口。
- examples/lanport/、examples/eventhouse/：两套虚构网站与仅含结构的 OpenAPI 契约。
- tests/：接口发现、数据脱敏、状态和失败关闭测试。

站点配置和构建门禁见 [通用镜像包](docs/SITE_BUNDLE.md)；构建时 AI 枚举见 [Build Plan](docs/BUILD_PLAN.md)，页面与表单构造见 [Coding Agent 构造](docs/SITE_AGENT.md)。容器样例与入口适配要求见 [最小侵入部署](docs/DEPLOYMENT.md)，受控攻击者流程见 [本机入口验收](docs/ACCEPTANCE.md)，最小侵入入口模板见 [Nginx 入口模板](docs/INGRESS_TEMPLATE.md)；镜像动作与证据见 [会话场景](docs/SCENARIOS.md)。管理侧模型和变更接口见 [控制接口](docs/CONTROL.md)；入口与镜像证据关联见 [证据导出](docs/TRACE.md)，会话观察界面见 [只读证据后台](docs/DASHBOARD.md)。当前信任边界、威胁和剩余风险见 [威胁模型](docs/THREAT_MODEL.md)。下一阶段将增加更多后端框架解析器、浏览器视觉与交互回归、复杂假业务状态机，以及生产入口适配。当前代码**没有**自动复刻任意复杂网站的保证，也**没有**可靠地认定访问者就是 ARTEX 的能力。 真实服务器的受控验收结果与未覆盖范围见 [试验场验收记录](docs/TRIAL_RESULTS.md)。

运行测试：

    python3 -m unittest discover -s tests -v

附件边界与业务方扩展接口见 [附件接口与边界](docs/ATTACHMENTS.md)。核心不提供木马附件或公开上传入口；镜像预留虚构资料展示、下载和 provider 扩展接口，下载行为进入审计。

仅在自己拥有或获明确授权的网站和测试环境中构建镜像。镜像使用合成数据；不要导入生产凭据、真实个人资料或可执行诱饵。
