# 附件接口与边界

Anti-Artex 核心不提供木马、可执行附件或主动反制程序，也不提供把此类文件上传到公开蜜罐并下发的接口。镜像预留的是虚构资料的展示与下载接口，供业务方接入自己的无害诱饵内容。

## 已实现的镜像接口

- GET /api/v1/internal/exports：返回当前镜像会话可见的虚构资料目录。
- GET /api/v1/internal/exports/{id}/download：返回该会话对应的 JSON 附件，并设置下载响应头。其他会话不能读取默认生成的资料 ID。

运行时通过 anti_artex.contracts.FictionalAttachmentProvider 定义 catalog(session_id) 和 document(session_id, document_id)。MirrorServer 可注入业务方实现，默认实现按会话生成虚构资料。业务方实现应只返回可序列化的无害 JSON 内容；镜像不会收到原站 Cookie、Authorization 或真实数据库连接。

这些是访问者侧的镜像接口。管理端上传不是公开镜像 API，当前版本也未实现管理端上传服务。后续如增加资料管理，应独立鉴权、审核文件类型与内容，并把通过审核的资料交给 provider。AI 只能选择何时展示已批准的虚构资料，不能自行写入或执行附件。

入口网关记录资料访问的会话、路径、时间、路由原因、响应状态与摘要；业务方需按自己的保留策略管理日志。附件 ID 和访问轨迹是行为证据，不等同于访问者真实身份。
