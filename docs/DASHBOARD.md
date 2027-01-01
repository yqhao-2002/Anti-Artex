# 只读证据后台

后台从参考入口的 `gateway.sqlite3` 和镜像的 `evidence.sqlite3` 读取数据。每次读取先验证两条完整哈希链，再按入口会话关联镜像事件。后台提供会话列表、诱饵命中后的分流状态、入口观察地址、弱框架线索和双侧时间线；不显示原始 Cookie、Authorization、请求正文、查询值或模型令牌。

“已捕获”表示该会话至少一次被入口分流到镜像，不表示已确认攻击框架或真实身份。“入口观察地址”可能是代理地址。页面默认显示每条证据链最近 5000 条事件所覆盖的会话，并分别显示两条链的完整事件总数；证据被篡改时 API 返回 503。

## 部署

在框架仓库目录、已启动参考入口和镜像后执行：

```sh
python3 -m anti_artex.dashboard init-secret --directory work
docker compose --profile dashboard up --build --wait -d dashboard_proxy
```

初始化命令创建 `work/dashboard-password`（0600）和 `work/dashboard-token.sha256`（只含高熵口令摘要）。请将原始口令留在服务器受限目录。若入口状态目录或端口不同，设置 `ANTI_ARTEX_GATEWAY_STATE_DIR`、`ANTI_ARTEX_DASHBOARD_PORT`；摘要文件路径可用 `ANTI_ARTEX_DASHBOARD_TOKEN_SHA256_FILE` 设置。

`dashboard` 容器只读挂载两侧证据和口令摘要，位于内部 Docker 网络；`dashboard_proxy` 不挂载证据或口令文件，只将后台发布在主机 `127.0.0.1:18770`。两者都不持有模型令牌、控制快照写权限或原站数据库连接。后台只接受读取；公开镜像端口没有后台接口。

从自己的电脑访问试验服务器时，建立 SSH 隧道：

```sh
ssh -i ~/.ssh/your-key.pem -L 18770:127.0.0.1:18770 user@your-server
```

随后打开 `http://127.0.0.1:18770/`，用户名为 `admin`。在自己的 SSH 终端读取密码：

```sh
cat /path/to/Anti-Artex/work/dashboard-password
```

HTTP Basic 认证只用于受 SSH 隧道或等效 TLS 管理入口保护的连接。不要将 18770 直接开放到公网。后台 UI 使用同源静态资源并以文本节点显示路径等访客可控内容，避免把证据当作 HTML 执行。

目前后台只理解本仓库参考入口的 SQLite 证据格式；接入业务方 Ingress/WAF 时，需要实现相同的规范化事件契约或编写只读适配器。证据导出格式和局限见 [会话关联](TRACE.md)。
