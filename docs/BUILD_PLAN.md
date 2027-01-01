# Build Plan：规则枚举与构建时 AI

Build Plan 是镜像包的构建时文件 `build_plan.json`。它列出已发现接口、发现来源、敏感性复核优先级、AI 生成的虚构字段规则和待核实路径假设。运行时只执行通过校验的字段规则；AI 假设不加入 `manifest.json`，不影响覆盖率，也不对外提供服务。

## 规则枚举算法

1. 从授权的前端 HTML/JS 查找 `fetch`、`api`、`axios/client/http.<method>` 调用和页面文档中的路径；从授权源码用 Python AST 查 Handler 风格路由，用静态表达式查常见 Python、JavaScript、TypeScript、Go 和 Java 声明。
2. 合并 OpenAPI 的方法、路径、响应结构、请求体字段结构、标签和鉴权声明；合并脱敏 HAR 与浏览器观察到的请求及响应形状。HAR 样本值和请求体值不写入清单。
3. 去除查询参数和尾斜杠，把模板变量、较长数字、UUID 与长十六进制片段归一为 `{id}`；按“HTTP 方法＋归一化路径”合并，并保留来源列表。
4. 对每条接口计算敏感性复核分数。路径或 OpenAPI 标签命中凭据、导出、管理、财务、个人信息、审计、安全操作、业务记录等词类时取该类权重；请求体字段命中取权重减 10，响应字段命中取权重减 20；OpenAPI 声明鉴权加 10，列出 401/403 加 5，敏感写操作再加 5，上限 100。75 分及以上为高，45–74 为中，其余为低。每条分数附原因码，不把分数当作数据真实敏感度的证明。
5. 对比来源：已发现但没有 OpenAPI 的接口、只有 OpenAPI 声明而未在其他来源出现的接口分别计数；缺少响应结构的接口阻止发布。 `canary_paths` 声明的自定义诱饵也会标记为诱饵，不计入普通业务候选。

这是离线静态枚举和已授权观察资料的合并，不向原站猜测路径或做字典扫描。隐藏服务端路由、动态拼接的复杂路径、GraphQL 操作、WebSocket 和未提供的登录后流程可能缺失；“已发现接口 100% 有结构”不能解释为“原站接口发现率 100%”。

## 构建时 coding agent

使用 `--agent` 时，构建器向 Anthropic 兼容的模型服务发送有限的 Build Plan 上下文：站点标识、归一化路径、方法、发现来源、优先级、字段名与类型。它不发送原始 HAR、请求值、Cookie、Authorization、用户资料或源码正文。页面和接口名称作为不可信数据处理。

模型只提议两类 JSON 内容：

- `field_values`：已发现字符串字段的虚构文案。编译器检查字段白名单、长度、虚构前缀和内容；`{hex6}` 可产生随会话与路径稳定的后缀。ID、时间、邮件、令牌和路径类字段仍由固定规则处理；构建器还静态查找前端 JS 中参与相等比较的字段，并保护 state、status、severity、kind 等控制字段，避免 AI 文案破坏筛选与按钮判断。
- `review_candidates`：引用已发现的非诱饵中高优先级路径提出的新接口假设。候选带 `unverified_ai_hypothesis` 状态，不自动加入运行时。

模型提议先经过校验，再写进镜像包的 `build_plan.json` 和 `manifest.json` 的受限数据配置。假响应仍由确定性生成器和独立 SQLite 会话状态提供。模型出错或输出不可解析时，`--agent` 构建失败且不会发布半成品；不使用 `--agent` 时生成纯规则版 Build Plan。

同一个 Build Agent 也可检查授权站点文件并提出受限页面改动；它不能单凭接口名证明某条未发现路径存在，也不会生成任意后端状态机。

## 运行

设置构建模型的地址、名称和令牌后：

    export ANTI_ARTEX_BUILD_MODEL_BASE_URL=https://model.example.invalid
    export ANTI_ARTEX_BUILD_MODEL_NAME=your-open-model
    export ANTI_ARTEX_BUILD_MODEL_TOKEN=...
    python3 -m anti_artex.site_bundle build --agent --config examples/lanport/site.json --output work/lanport-ai-bundle

私网 HTTP 需显式设置 `ANTI_ARTEX_BUILD_MODEL_ALLOW_PRIVATE_HTTP=1`。令牌只从环境读取，不写入仓库或包。每次构建使用新的输出目录；`python3 -m anti_artex.site_bundle validate --bundle <目录>` 可校验产物。

岚港云本次真实模型构建结果见 [枚举报告](BUILD_PLAN_REPORT.md)。
