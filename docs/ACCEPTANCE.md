# 通用本机入口验收

`anti_artex.acceptance` 是一个范围固定的受控探针。它只接受本机 HTTP 地址，并读取镜像包里的诱饵路径；因此可对不同业务镜像复用同一组入口边界检查。探针不扫描公网、不尝试漏洞利用，也不调用模型。

准备：先用授权素材构建并验证镜像包；启动一个虚构原站、镜像和参考入口。将入口保持在 `active`。从同时可读取入口与镜像证据数据库的管理环境运行：

    sudo python3 -m anti_artex.acceptance \
      --gateway-url http://127.0.0.1:18768 \
      --bundle work/lanport-bundle \
      --gateway-db work/gateway-state/gateway.sqlite3 \
      --mirror-db /var/lib/docker/volumes/anti-artex_mirror_state/_data/evidence.sqlite3

探针为两个新会话发起有限请求，核对：

1. 普通请求到虚构原站；仅 User-Agent 自称 ARTEX 不触发分流。
2. 命中镜像包声明的诱饵后，当前会话持续落在镜像；另一个会话有不同的镜像状态。
3. 原站 Cookie 与 Authorization 测试标记不出现在诱饵响应或入口证据中。
4. 未知 API、公开控制路径的 GET/POST 返回 404，编码路径穿越请求返回 400。
5. 两侧证据链有效，入口会话能关联到镜像事件。

`docs/DEPLOYMENT.md` 的 `drain`、镜像停机返回 502 与恢复演练仍需单独执行。探针只说明这些边界在试验场正常工作，不能证明已复刻所有业务接口、识别了具体攻击框架或完成真实身份归属。面向新业务网站，仍须检查正常业务流程、隐藏接口、浏览器交互、容量和生产 Ingress 配置。

## 有上限的并发与限流试验

`anti_artex.load_probe` 只接受回环 HTTP 地址，最多 8 个会话、每会话 40 个后续请求、16 个并发工作线程。它先命中镜像包声明的诱饵，再并发访问一个已声明 GET 接口，最后确认普通新会话仍可访问原站，并校验两侧证据链。若参考入口设为 `--max-mirror-requests-per-minute 12`，可运行：

```sh
sudo python3 -m anti_artex.load_probe   --gateway-url http://127.0.0.1:18768   --bundle work/lanport-bundle   --gateway-db work/gateway-state/gateway.sqlite3   --mirror-db /var/lib/docker/volumes/anti-artex_mirror_state/_data/evidence.sqlite3   --sessions 4 --requests-per-session 20 --workers 8 --expected-limit 12
```

输出的每会话 200/429 计数、响应时间和证据链结果可用于试验场回归。它不是持续容量压测，也不代替生产入口的全局限流。
