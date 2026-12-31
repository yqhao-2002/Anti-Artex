# Coding Agent 构造假镜像网站

构建器先按规则复制授权前端、合并接口清单并检查响应结构，再让可选的 coding agent 修改**隔离暂存目录**中的页面。Agent 读取授权站点文件索引、按需追加检查有界片段和已确认接口，返回结构化文件改动；构建器负责应用、校验和发布。运行中的蜜罐不依赖这个构建模型。

## 启用

将 Anthropic 兼容模型的地址、令牌和模型名作为构建进程的环境变量提供；令牌应留在部署者的私有配置中，不写入 site.json 或仓库。

    export ANTI_ARTEX_BUILD_MODEL_BASE_URL=https://open.bigmodel.cn/api/anthropic
    export ANTI_ARTEX_BUILD_MODEL_NAME=glm-5.3
    export ANTI_ARTEX_BUILD_MODEL_MAX_TOKENS=16384
    export ANTI_ARTEX_BUILD_MODEL_THINKING=disabled
    export ANTI_ARTEX_BUILD_MODEL_EFFORT=low
    # 从私有配置向进程提供 ANTI_ARTEX_BUILD_MODEL_TOKEN
    python3 -m anti_artex.site_bundle build --config examples/eventhouse/site.json --output work/eventhouse-ai --agent
    python3 -m anti_artex.site_bundle validate --bundle work/eventhouse-ai

`--agent` 使用同一个 Build Agent 完成受限 Build Plan 与静态网站构造。先前已用 GLM-5.3 分别验证两项能力；整合后的入口仍需在目标模型上复测。上述输出与思考参数是这次 GLM-5.3 验证所用配置；其他网关只设置它支持的选项。每次选择一个新的输出目录。模型输出只用于构建阶段，镜像仍从本地假接口和隔离会话状态应答。

## 构造与门禁

1. 规则复制授权站点，合并前端调用、源码路由、OpenAPI、脱敏 HAR 和浏览器观察，确定接口方法、路径、响应结构。Build Plan 对敏感接口排序，未核实的路径假设不能成为已发布接口。
2. Agent 可编辑已有 HTML/CSS/JS，新增本地页面、样式或脚本，补充虚构表单、加载状态和假业务流程。当前每轮至多 8 处替换、4 个新文件，改动总文本有限额。Agent 提交 JSON 改动，不直接执行命令，也不写运行时后端代码。
3. 构建器要求旧文本精确匹配，检查路径和文件大小，拒绝密码字段、外部 URL、危险的前端内容及未声明的 API 方法或路径。接口覆盖门禁和镜像包摘要仍须通过。
4. 失败时把校验错误反馈给 Agent，最多从原始暂存副本重试三轮；仍失败就不发布镜像包。成功后将文件路径与 SHA-256 写入 `construction_report.json`，并纳入包校验。

这个流程只让模型增加已确认契约上的前端交互。未发现的后端接口不能凭模型猜测补齐；它们应通过部署者提供的源码、OpenAPI 或脱敏观察资料核实。构建前端内容可能包含不可信文本，部署者应先清除真实数据与密钥，检查生成的 site/，再发布。

## 当前验证

用第二套虚构「云栖会展」站点做了 DeepSeek、GLM-5.3 的独立构建及 GLM-5.3 组合构建。DeepSeek 修改首页、脚本和样式，补充活动列表与预约表单，第二轮通过接口扫描。GLM-5.3 修改首页和脚本，新增导出记录页面与脚本，第三轮通过接口扫描；其 `construction_report.json` 记录 4 个改动文件，已确认前端路由 3 条，未知路由 0 条。三个包均通过完整性校验；组合构建的 Build Plan 和站点改动状态均为 applied。对 GLM 包启动 MirrorServer 后，首页、导出页面和脚本均返回 200，假活动查询返回 200，预约提交返回 201，同一会话中的导出列表和附件下载均返回 200。自动化测试还覆盖新增页面、未知接口拒绝、外连拒绝和校验失败后的修复。

当前尚未自动做浏览器截图比对、视觉还原度评分、复杂多步业务流程或完整后端状态机生成。真实站点需要部署者逐页审阅并验证正常流程。
