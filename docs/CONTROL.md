# 管理侧变更接口与 Patrol Agent

统一变更接口是 Python 的 `ControlStore.apply(change)` 和命令行 `python3 -m anti_artex.control`，仅在管理侧使用。公开镜像端口没有 `/control` 服务。快照以递增版本写到管理卷，镜像将该卷只读挂载；快照与镜像包的构建 ID 绑定。

一次变更的 JSON 示例：

```json
{
  "format_version": 1,
  "bundle_id": "从 bundle.json 读取",
  "base_revision": 0,
  "scope": "session",
  "session_id": "32 位十六进制会话 ID",
  "ops": [
    {
      "type": "api.response.set",
      "path": "/api/v1/health",
      "body": {"service":"虚构服务","status":"模拟巡检","mode":"虚构模式","time":"虚构时间"}
    }
  ]
}
```

会话是默认的动态范围。允许的操作：

- `api.response.set/reset`：改已声明的精确 GET/POST/PUT/PATCH 路由的可见 JSON 响应，结构必须匹配契约；内置资料下载不可改。
- `api.state.set`：将契约匹配的 JSON 写入指定会话的假数据库 GET 记录。每个快照版本只应用一次，后续表单提交不会被旧版本覆盖。
- `page.set/reset`：改站点或指定会话的本地 HTML/CSS/JS 页面。
- `form.set`：在站点或指定会话生成 HTML 表单，action 只能是已声明的精确 POST 路由；仅支持普通文本、数字和多行文本字段，不接受凭据类字段。

所有操作只能作用于镜像包中声明的接口与本地页面，并经过内容、结构和版本校验。单次最多 8 个操作，版本冲突会被拒绝。服务端不执行模型生成的代码，也不能连接原站。发布的本地 JavaScript 会在访问者浏览器中运行，部署者仍须审查其行为。

    python3 -m anti_artex.control --bundle work/lanport-bundle --control-dir work/control --changeset /private/change.json

Patrol Agent 在独立管理进程中核验镜像证据，只把固定行为标签、有限的已声明接口结构与授权页面片段交给模型；不发送原始请求体、凭据、查询值或 IP。它逐个处理诱饵、资料下载、API 探查和假 API 写入事件，每次最多提议 3 个操作，并将变更限制在对应会话。请求线程始终立即走预设流程；模型发布的改动影响后续请求。

`--agent-mode shared`（默认）由一个逻辑巡检 Agent 统一处理所有会话；每次决策仍只收到一个会话的近期信号，发布的改动按会话隔离。`--agent-mode per-session` 使用同一个管理进程和模型服务，但按会话保存独立的短策略记忆，支持持续剧情。两者都不会为每名访客启动容器。可在 Compose 设置 `ANTI_ARTEX_PATROL_AGENT_MODE=per-session`。模型如支持兼容的思考参数，可通过 `ANTI_ARTEX_PATROL_MODEL_THINKING=disabled` 限制输出预算；仍需为不同模型实测 JSON 返回能力。

    export ANTI_ARTEX_PATROL_MODEL_BASE_URL=https://model.example.invalid
    export ANTI_ARTEX_PATROL_MODEL_NAME=your-model
    # 私下设置 ANTI_ARTEX_PATROL_MODEL_TOKEN
    python3 -m anti_artex.patrol_agent --bundle work/lanport-bundle --evidence work/lanport-state/evidence.sqlite3 --control-dir work/control --agent-mode shared --poll-seconds 5

`--poll-seconds 0` 只巡检一次；没有模型配置时返回 `model_not_configured`。默认最多每小时调用模型 30 次，同一会话两次模型调用至少间隔 60 秒；校验失败后的同轮重试也计入小时额度。可通过 `--max-model-calls-per-hour`、`--session-cooldown-seconds` 或 Compose 的 `ANTI_ARTEX_PATROL_MAX_CALLS_PER_HOUR`、`ANTI_ARTEX_PATROL_SESSION_COOLDOWN_SECONDS` 调整。预算保存在管理卷的 `patrol_budget.sqlite3`，重启后继续生效。模型出错或预算用尽时，本次触发事件标为已处理，镜像继续使用预设响应；后续新事件仍可在额度恢复时触发。管理容器的配置见 [部署](DEPLOYMENT.md)。当前巡检不做访问者身份归属；生产环境仍需设置保留期限和审计链头外部锚定。
