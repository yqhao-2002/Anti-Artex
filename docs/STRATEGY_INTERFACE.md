# 后台策略接口 v1

镜像提供内部 StrategyAdvisor 接口，让后端模型根据有限的行为标签选择后续诱饵动作。它不是公开 HTTP 接口，访问者不能直接提交策略。模型不会参与当前 HTTP 响应，也不能生成任意 URL、附件、代码或原站数据。

## 输入

StrategyContext 是不可变对象，包含：

| 字段 | 含义 |
| --- | --- |
| schema_version | 当前为 1，供后续扩展时区分契约 |
| trigger | 本次预设动作推进的标签，例如 canary_catalog、api_probe、decoy_download |
| recent_signals | 同一镜像会话最近最多 6 个固定标签，按发生顺序排列 |
| current_action | 当前已生效的预设动作 |
| allowed_actions | 模型可提议的动作白名单，只包含不会倒退的动作 |
| state_version | 会话状态版本，用于拒绝过期提议 |

输入不包含会话 ID、原始路径或查询值、请求正文、Cookie、Authorization、IP 和真实业务资料。当前标签集合与预设动作定义在 anti_artex/scenario.py。

## 输出与接入

业务方可实现 anti_artex.contracts.StrategyAdvisor：

    class MyAdvisor:
        def choose(self, context):
            if context.trigger == "api_probe" and "catalog_audit" in context.allowed_actions:
                return "catalog_audit"
            return context.current_action

然后在启动 MirrorServer 时传入 model_client=MyAdvisor()。内置 AnthropicChoiceClient 也是这个接口的实现，可从 ANTI_ARTEX_MODEL_BASE_URL、ANTI_ARTEX_MODEL_NAME、ANTI_ARTEX_MODEL_TOKEN 读取配置。业务方接入其他模型时，只需实现同一方法，不必修改镜像的请求处理。

返回值只能是 allowed_actions 中的一个动作名，或 None。核心再次验证白名单、动作单调推进和 state_version。有效结果只影响后续请求；失败、超时、队列满或版本过期时沿用预设动作。每条访问记录和模型决策进入镜像哈希链证据。公开镜像 API 不提供修改策略的入口。

目前三个动作只控制虚构资料目录展示一、二或三项。这个接口为后续增加经审核的假目标和被动证据线索留出了边界；不提供主动探测访问者设备的能力。
