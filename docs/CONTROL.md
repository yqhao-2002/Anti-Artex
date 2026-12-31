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

`api.response.set/reset` 只能改镜像包中已声明的精确 GET 路由，响应必须匹配其结构；内置资料下载不可改。`page.set/reset` 仅允许站点范围的 HTML/CSS/JS 文件，拒绝外部 URL、密码框和未知 API。单次最多 8 个操作，版本冲突会被拒绝。服务端不执行模型生成的代码，也不能连接原站。发布的本地 JavaScript 会在访问者浏览器中运行，必须审查其行为。

    python3 -m anti_artex.control --bundle work/lanport-bundle --control-dir work/control --changeset /private/change.json

Patrol Agent 在独立进程中读取并核验镜像证据，只把固定行为标签与有限的授权镜像结构发给模型；不发送原始请求体、凭据、查询值或 IP。模型可提出最多两个操作，经同一接口校验后发布。它可以按会话调整假响应，也可发布站点页面版本。

    export ANTI_ARTEX_PATROL_MODEL_BASE_URL=https://model.example.invalid
    export ANTI_ARTEX_PATROL_MODEL_NAME=your-model
    # 私下设置 ANTI_ARTEX_PATROL_MODEL_TOKEN
    python3 -m anti_artex.patrol_agent --bundle work/lanport-bundle --evidence work/lanport-state/evidence.sqlite3 --control-dir work/control --poll-seconds 5

`--poll-seconds 0` 只巡检一次；没有模型配置时返回 `model_not_configured`。管理容器的配置见 [部署](DEPLOYMENT.md)。当前巡检按新出现的诱饵、下载或探查标签触发，不做访问者身份归属；人工审核、额度和外部证据锚定是生产部署的后续工作。
