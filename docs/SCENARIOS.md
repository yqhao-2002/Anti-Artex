# 会话预设动作与证据

镜像请求线程先读取会话状态，再从本地假接口和虚构资料立即应答。默认目录依次有三种预设动作：

- `catalog_basic`：一项资料。
- `catalog_more`：命中诱饵目录或探查假 API 后两项。
- `catalog_audit`：下载虚构资料后三项。

动作只前进。自定义 `canary_paths` 也触发诱饵信号；`api_prefixes` 中的未知路径和假写入会分别标记为 API 探查与写入。镜像不调用模型。Patrol Agent 在独立管理侧读取证据并发布经校验的版本快照；变更只影响后续请求。管理侧可按会话预置假数据库记录、API 响应、页面与表单；表单只能提交到已有的假 POST 接口。模型未配置或失败时，预设动作与原有假响应照常运行。

镜像在独立状态目录的 `evidence.sqlite3` 中记录请求时间、会话 ID、路径、方法、状态、连接 IP、截断的 User-Agent、请求头名称、查询参数名称和摘要、请求及响应 SHA-256，以及所用控制快照版本。Cookie、Authorization 值、查询值和请求正文不进入事件详情。路径和 User-Agent 仍可能含个人信息，部署者需要设置访问权限与保留期限。入口网关有自己的路由证据；镜像所见 IP 可能只是代理地址。

    python3 -m anti_artex.scenario --db work/lanport-state/evidence.sqlite3 --limit 20

证据链可检测中间事件被改动；应定期在镜像之外保存链头以发现整段尾部被删除。Patrol Agent 会在读取前核验证据链。详见 [管理侧变更](CONTROL.md)。
