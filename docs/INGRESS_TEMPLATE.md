# 可配置 Nginx 入口模板

`anti_artex.ingress_template` 根据已校验的镜像包生成 Nginx 配置。它只用镜像包声明的精确诱饵路径触发分流：普通请求直达原站；命中诱饵或携带 `aa_sid` Cookie 的请求交给参考网关。网关校验会话签名，固定镜像会话，并在转发镜像前剥离原站 Cookie 和 Authorization。仅自报 ARTEX 的 User-Agent 不触发分流。

模板用入口观察到的连接 IP 对分流流量限速；普通流量的限流键为空。这样新建会话或丢弃 Cookie 仍会受到入口限速。可信代理、NAT、公网 TLS 和全局容量限制必须由部署者按现场入口配置。模板关闭 Nginx 普通访问日志；不要将查询值或凭据写入新增日志。实现依据为 [Nginx map 文档](https://nginx.org/en/docs/http/ngx_http_map_module.html) 和 [limit_req 文档](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html)。

## 岚港云回环试验

以下命令只生成并启动本机试验入口，目标均为虚构服务：

```sh
python3 -m anti_artex.ingress_template \
  --bundle work/lanport-bundle \
  --origin http://127.0.0.1:18765 \
  --gateway http://127.0.0.1:18768 \
  --listen-host 127.0.0.1 --listen-port 18772 \
  --decoy-rate 5 --decoy-burst 10 \
  --output work/ingress-trial.conf
docker compose -f compose.ingress-trial.yaml up --wait -d
sudo python3 -m anti_artex.ingress_acceptance \
  --ingress-url http://127.0.0.1:18772 \
  --bundle work/lanport-bundle \
  --gateway-db work/gateway-state/gateway.sqlite3 \
  --mirror-db /var/lib/docker/volumes/anti-artex_mirror_state/_data/evidence.sqlite3 \
  --churn-requests 25
```

`compose.ingress-trial.yaml` 用主机网络连接回环上游，容器只以非 root 身份运行，根文件系统只读。配置文件明确监听 `127.0.0.1`，不会自动开启公网端口。试验文件默认放在 `work/`，不提交仓库。更换端口时同时设置 `ANTI_ARTEX_INGRESS_PORT`，供容器健康检查使用。若镜像版本需固定，可设置 `ANTI_ARTEX_NGINX_IMAGE`。

受控验收确认普通流量没有进入网关、诱饵会话被固定、公开控制 POST 返回 404、重建会话的诱饵请求出现 429，且两侧证据链有效。这个工具最多发送 40 个新会话诱饵请求，仅接受回环 HTTP 地址。

## 诱饵可发现性

模板只负责**命中后**的分流，不会让攻击者自动发现诱饵。增强 ARTEX 试验中，Agent 对虚构站点发送 120 次请求并猜测多个导出路径，却没有命中唯一的 `/api/v1/internal/exports`；本地构建使用的 OpenAPI 文件虽然包含该路径，试验原站并未对访客公开它，因此后台没有新增会话。详见 [试验记录](TRIAL_RESULTS.md)。

业务方应为每个明确无真实业务含义的诱饵路径提供经授权、低侵入的发现线索，例如虚构 API 文档或页面入口，并在部署前确认该路径不会覆盖真实接口。若选择多个诱饵，应将其加入站点配置和镜像包，逐一验证假响应、会话固定及原站隔离。当前模板不自动修改原站页面或文档；没有发现线索时，只能验证分流正确，不能保证捕获自主探索的 Agent。

## 业务接入边界

生成器接受显式原站地址、网关地址、监听 IP/端口及分流限额；原站可以是本机 HTTP 或 HTTPS，上游镜像仍由参考网关限制在本机 HTTP。输入中的主机、诱饵路径和数值都经过校验，生成器不覆盖已有配置文件。

接入现有 Nginx 时，应将 `map` 和限流区放入 `http` 配置，并将 `server` 中的分流规则合并到现有 TLS 站点；保留业务已有的认证、Header、上传和 WebSocket 行为，并逐条回归。当前模板支持普通 HTTP 请求，尚未验证 WebSocket、复杂登录、文件上传或多级可信代理。普通流量直达原站，因此只读后台只显示经过参考网关的会话；完整访客统计需接入业务方已有的入口日志。来源 IP 是观察线索，不代表真实身份。
