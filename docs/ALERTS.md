# 工作台智能预警

管理员在「数据与成员 → 智能预警」为每位联系人单独设置关注词、排除词、AI 复核标准和接收渠道。填入联系人已同意接收预警的地址。可以先保存停用的配置，并用「预览」检查近期真实公告的关键词命中情况。预览最多检查最近 200 条可检索公告，列出最多 10 个例子，全程在本机计算。

填写 AI 复核标准后，可在预览结果中点击一条公告的「AI 试筛」。工作台重新读取该公告，使用与自动预警相同的规则，并显示通过或排除的理由。AI 服务与外发开关就绪后才可试筛；通过关键词检查的样本会将去除来源链接的公告文本和复核标准提交给模型，可能产生模型用量。试筛可以在保存联系人之前使用，全程不会向联系人发送通知。

启用联系人后，工作台从当时的入库位置持续读取新公告。公告的公开标题或已收录正文片段包含任一关注词，且未命中任何排除词时，进入下一步。填写 AI 复核标准后，还须取得模型的肯定判断。可以写「采购实际涉及冷链仓储设备，排除仅在背景介绍中出现冷链的项目」。只采到标题的公告按已有证据判断。运营可以据预览结果和投递记录调整规则。配置变更后的新公告使用新规则。

各渠道分别记录处理结果。「已受理」表示服务商或邮件服务器接受了请求。送达、阅读或电话接听情况可在服务方后台查看。明确失败按队列规则重试；提交时断线等不确定情况进入待核实状态，避免再次拨号或发送同一条短信。模型返回无效结构或拒绝答复时，该联系人对应通知不会被放行。

## 服务配置

在**运行预警工作台服务**的私有环境文件中配置。变量统一以 `BIDMONITOR_ALERTS_` 开头，表格只列后半部分。例如 `AI_URL` 的全名为 `BIDMONITOR_ALERTS_AI_URL`。配置生效需要重启该工作台服务。不同工作台实例各自管理联系人。

| 项目 | 变量 | 配置内容 |
| --- | --- | --- |
| 外发开关 | `OUTBOUND` | 明确设置为 `1` 才允许模型调用和通知外发。默认关闭。 |
| 复核时补读公开正文（可选） | `FETCH_PUBLIC_BODY` | 外发开启且此项为 `1` 时，AI 规则标题命中、库内缺正文且采集来源已启用，可临时读取公开 HTML 的正文摘录。系统跳过受限页面、验证页和附件，正文仅用于这次复核，复核模型可读到隐藏来源后的摘录。默认关闭。 |
| 工作台链接（可选） | `WORKSPACE_ORIGIN` | 联系人可访问的工作台 HTTPS 根地址。邮件和企业微信会附上对应工作台公告详情链接，查看原文沿用该账号的解锁权限。 |
| 大模型 | `AI_URL`、`AI_KEY`、`AI_MODEL` | 兼容 Chat Completions 的 HTTPS API 基址（含版本路径）或完整接口地址、专用密钥和已开通的具体模型名。模型需支持 JSON 对象输出及 `max_completion_tokens`。 |
| 邮件 | `SMTP_HOST`、`SMTP_USER`、`SMTP_PASSWORD`、`SMTP_FROM` | SMTP 主机、账号、授权码和发件邮箱。默认隐式 TLS 465。需要 STARTTLS 时设置 `SMTP_MODE=starttls`，默认端口 587。可通过 `SMTP_PORT` 指定服务商端口。 |
| 企业微信 | `WECOM_CORP_ID`、`WECOM_AGENT_ID`、`WECOM_SECRET` | 企业 ID、自建应用 AgentId 和应用 Secret。联系人填该应用可见范围内的成员 UserID。接收入口为企业微信应用消息。 |
| 阿里云短信和语音 | `ALIYUN_ACCESS_KEY_ID`、`ALIYUN_ACCESS_KEY_SECRET` | 为预警服务单独配置 RAM 访问凭据，按实际启用的渠道授予 `dysms:SendSms`、`dyvms:SingleCallByTts` 权限。 |
| 短信 | `SMS_SIGN`、`SMS_TEMPLATE` | 已通过审核的通知短信签名与模板 Code。模板使用一个变量 `${title}`，值为已处理公告标题的前 20 个字符。大陆手机号可填 11 位，国际及港澳台手机号填带国家或地区区号的 + 号码，具体可达地区取决于开通的服务和模板。 |
| 语音电话 | `VOICE_TEMPLATE` | 已通过审核的国内语音通知 TTS 模板 ID，使用一个变量 `${title}`。接受大陆手机号及含区号的大陆座机。默认使用公共模式。专属模式另填 `VOICE_CALLER`（已开通的真实号或服务实例 ID），模板需与模式匹配。 |

模型只接收筛选标准及已隐藏来源的公告文本，单条最多 400 字标题和 4,000 字正文片段。模型答复须包含布尔判断和简短理由。工作台与外部模型的协议可参考 [Chat Completions 接口文档](https://platform.openai.com/docs/api-reference/chat/create)。

企业微信使用企业应用访问令牌，逐个成员发送文本消息。将服务所在机器的出口 IP 配置到该应用要求的可信 IP 范围。可见范围、接收限制和令牌管理以企业管理后台为准。[获取 access_token](https://developer.work.weixin.qq.com/document/path/91039) · [发送应用消息](https://developer.work.weixin.qq.com/document/path/90236)

阿里云短信和语音分别部署签名、模板、资质及套餐。服务方审核和单号码频控会影响实际触达时间。国内语音模板应使用审核通过的通知话术，预警受理后由服务商发起呼叫。工作台对两个接口使用 ACS3 请求签名。[短信 SendSms](https://help.aliyun.com/zh/sms/developer-reference/api-dysmsapi-2017-05-25-sendsms) · [语音 SingleCallByTts](https://help.aliyun.com/zh/vms/developer-reference/api-dyvmsapi-2017-05-25-singlecallbytts) · [ACS3 签名](https://help.aliyun.com/zh/sdk/product-overview/v3-request-structure-and-signature)
