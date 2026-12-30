# 镜像会话动作与证据

镜像的每个 HTTP 请求先读取当前会话动作，再由假接口和虚构资料立即返回。请求线程不调用模型。响应发出前，镜像在独立 SQLite 中写入一条带哈希链的证据事件；写入失败时返回 503。

## 预设动作

- catalog_basic：资料目录展示一项。
- catalog_more：明确诱饵命中或假接口探查后展示两项。
- catalog_audit：虚构资料下载后展示三项。

动作只向更深阶段推进。模型只能从仍然允许的动作中选择，不能提供新 URL、代码、附件或响应正文。后台模型任务只在预设动作推进时提交，并有 128 项队列上限和三秒请求超时；结果过期、无效或超时时沿用预设动作。并发请求读取固定版本的动作，较旧的模型结果不会覆盖较新的预设状态。

不配置模型时，预设动作照常运行。可选的 Anthropic 兼容后端通过 ANTI_ARTEX_MODEL_BASE_URL、ANTI_ARTEX_MODEL_NAME、ANTI_ARTEX_MODEL_TOKEN 配置。默认要求 HTTPS；仅在明确设置 ANTI_ARTEX_ALLOW_PRIVATE_HTTP_MODEL=1 时允许数字私网 IP 的 HTTP 地址。不要把令牌写进仓库或镜像。发给模型的只有最近最多 6 个固定行为标签、当前动作和允许动作，不含请求体、Cookie、Authorization、IP 或原站数据。模型返回值仍需经过白名单校验。

## 证据

镜像在独立状态目录的 evidence.sqlite3 中保存（旧式直接运行默认使用 mirror/state/）请求时间、会话 ID、访问路径、方法、响应状态、客户端连接 IP、有限长度的 User-Agent、请求头名称、查询参数名称与摘要、请求长度和请求及响应 SHA-256。Cookie、Authorization 值、查询参数值和请求正文不写入该事件流。模型提议、耗时、是否接受及版本也记录在同一哈希链。入口网关仍保存自己的路由证据；镜像看到的客户端 IP 可能是入口代理的 IP，不能直接当作真实来源。

使用以下命令核验链并查看最近事件：

    python3 -m anti_artex.scenario --db work/lanport-mirror/state/evidence.sqlite3 --limit 20

命令会输出事件数和当前链头哈希。应定期把链头哈希保存在镜像之外；单独保存在 SQLite 中的哈希链不能证明末尾事件没有被整体删除。根据部署场景设置日志访问权限、保留期限和外部备份。

系统级信任边界与剩余风险见 [威胁模型](THREAT_MODEL.md)。

后台模型适配契约见 [策略接口](STRATEGY_INTERFACE.md)。
