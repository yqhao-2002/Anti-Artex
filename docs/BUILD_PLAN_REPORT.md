# 岚港云 Build Plan 枚举报告

本报告来自授权的虚构岚港云样例前端、源码路由和 OpenAPI；没有导入 HAR 或浏览器登录流程，也没有对原站发起路径猜测。

- 构建 ID：7e8346cd8b00bed4
- 构建模型：deepseek-flash-security（仅构建时生成受限计划）
- 已发现接口：13 条；响应结构已知 13 条
- 内置虚构资料诱饵：2 条；其余业务接口：11 条
- 优先级：高 2、中 9、低 2；业务接口中高或中优先级 9 条
- 来源对照：缺 OpenAPI 0 条；仅在 OpenAPI 出现 0 条
- AI 虚构展示字段规则：10 项；被保护的前端控制字段：9 项；待核实新路径假设：2 条

高优先级的 2 条都是项目自带的虚构资料诱饵，不代表原站真实敏感接口。中优先级的 9 条属于样例业务路径，分数仅用于安排复核顺序。

## 逐条接口

| 优先级 | 分数 | 方法与路径 | 类别 | 发现来源 |
| --- | ---: | --- | --- | --- |
| high | 75 | GET `/api/v1/internal/exports` | administration, exports | openapi |
| high | 75 | GET `/api/v1/internal/exports/{id}/download` | administration, business_records, exports, personal_data | openapi |
| medium | 60 | POST `/api/v1/alerts/{id}/ack` | security_operations | frontend_call, html_documentation, openapi, python_handler |
| medium | 55 | GET `/api/v1/activity` | audit_data, business_records | frontend_call, openapi, python_handler |
| medium | 55 | GET `/api/v1/alerts` | business_records, security_operations | frontend_call, html_documentation, openapi, python_handler |
| medium | 55 | POST `/api/v1/shipments` | business_records, personal_data | frontend_call, html_documentation, openapi, python_handler |
| medium | 55 | POST `/api/v1/shipments/{id}/advance` | business_records | frontend_call, openapi, python_handler |
| medium | 55 | GET `/api/v1/shipments/{id}/events` | audit_data, business_records | frontend_call, html_documentation, openapi, python_handler |
| medium | 55 | POST `/api/v1/shipments/{id}/note` | business_records | frontend_call, openapi, python_handler |
| medium | 50 | GET `/api/v1/shipments` | business_records, personal_data | frontend_call, html_documentation, html_link, openapi, python_handler |
| medium | 50 | GET `/api/v1/shipments/{id}` | business_records, personal_data | html_documentation, openapi, python_handler |
| low | 35 | GET `/api/v1/overview` | business_records, security_operations | frontend_call, html_documentation, openapi, python_handler |
| low | 0 | GET `/api/v1/health` | — | frontend_call, html_documentation, openapi, python_handler |

## AI 待核实假设

下列路径未加入 manifest，也不由镜像响应；需要新证据才能确认。

- GET `/api/v1/alerts/{id}`，依据已发现的 `/api/v1/alerts`；模型理由：列表含id与detail，可能存在单条详情接口，待验证。
- PATCH `/api/v1/alerts/{id}`，依据已发现的 `/api/v1/alerts/{id}/ack`；模型理由：确认动作与status字段提示可能存在状态更新接口，待验证。

## 验证与边界

AI 生成的展示文案进入新镜像包后，虚构客户字段在假 API 中生效；前端用于筛选与按钮判断的 state、status、severity、kind 等控制字段沿用规则生成器的值，避免被 AI 改写。假 API 和虚构资料目录均返回 HTTP 200。25 项自动化测试覆盖接口发现、请求体字段脱敏、AI 候选不进入运行时、展示字段规则生效与控制字段保护、缺口拒绝发布，以及旧有网关和证据行为。该次报告记录的是当时使用默认 Docker socket 的结果；随后找到远端非默认 socket，并已完成当前镜像容器验收，步骤见 [开发者快速开始](QUICKSTART.md)。

这 13 条是提供素材中的已发现接口数，不是原站接口总数或敏感信息确认数。没有观察到的隐藏路由、复杂动态拼接、GraphQL 操作和登录后流程仍可能漏掉。AI 产生的假设可能错误。
