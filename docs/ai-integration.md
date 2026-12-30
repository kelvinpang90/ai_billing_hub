# AI 标准接口：接入说明

> 给要用 AI 的 Acuven 产品看的：照本文配置，就能用官方 SDK 经本平台（下称 Hub）调用模型，并自动计量、扣费、停用。
> 首次编写：2026-12-29。依据：设计闸门 #911 v7（[AI-STANDARD-INTERFACE.md](design/AI-STANDARD-INTERFACE.md)）§2.0、#927 v3 §2.1。
> 完整的字段、错误码与响应头以 [api.md](api.md)「标准 AI 接口」为准；本文与它不一致时以它为准，并修正本文。

## 1. 先知道的规则

- **要用 AI，只能经标准接口。** 产品不许自己持有 Anthropic、OpenAI 等供应商的密钥。
- 只给 Acuven 自己的产品用（含装在客户机器上的），不给第三方开发的系统用。
- **产品不上报用量。** Hub 从供应商的应答里取用量，自己计量和扣费。产品只拿到 AI 密钥，拿不到签名凭据。
- 归属只由密钥决定：用哪个项目的密钥，就算在哪个项目、哪个客户头上。
- **Hub 停，AI 就停。** 没有绕过 Hub 直连供应商的备用路，产品要自己准备替代话术或提示。
- 旧接口 `POST /v1/messages` 不接新的调用方。

现在能用的能力：

| 能力 | 地址 | 状态 |
| --- | --- | --- |
| Anthropic 对话（文字、图片、PDF、工具、按格式输出） | `/anthropic/v1/messages` | 可用 |
| OpenAI 语音转写 | `/openai/v1/audio/transcriptions` | **还没上线**（AIH-TASK-294..300），见第 7 节 |

不支持：流式输出、供应商的服务器端工具（网页搜索、代码执行）、MCP、批处理、文件 API、1 小时缓存、`temperature`。
需要没列出的功能，先在本仓库过设计闸门，不要自己绕开。

## 2. 接入前：管理员在 Hub 后台做的

1. **客户**：卖给外部客户的产品用预付（`PREPAID`）客户；Acuven 自用的产品用内部计量客户。
   ⚠️ 内部计量客户没有余额上限，它的密钥**不许放到客户机器上**。
2. **项目**：新建一个项目，不要与别的产品共用。卖给客户的每一套安装各建一个项目。
3. **签名凭据**：给项目签发一份集成 API 凭据，供 Hub 自己投递用量。没有它，用量会积压、不计费。
   **密钥不交给产品，也不复制到任何地方**，原因见 [runbook.md](runbook.md)「标准 AI 接口」一节的「上线前要做的」。
4. **模型与价格**：产品要用的每个模型都在模型目录里、状态可用、有已发布的供应商价格；供应商应答里写的是带日期的名字
   （如 `claude-haiku-4-5-20251001`）时，配好别名。用 `claude-haiku-5-5` 的还要配齐长提示代码，见 [pricing-engine.md](pricing-engine.md)「长提示代码」。
5. **试算**：在后台「Pricing preview」给这个客户、这个项目、每个模型各算一次，确认价格与规则正确。
6. **AI 密钥**：在项目的「AI client keys」里签发，得到客户端编号（`aic_…`）与密钥（`ait_…`）。密钥只显示这一次；
   每个项目最多两把可用，轮换时先签新的、换上、再吊销旧的。

第一个产品接入之前，还要做完 [runbook.md](runbook.md) 同一节里的内存实测与长 PDF 时长实测。

## 3. 产品要配的四个值

| 环境变量（建议的名字） | 内容 |
| --- | --- |
| `BILLING_AI_BASE_URL` | 地址，以 `/anthropic` 结尾，**不要**写 `/v1`（SDK 自己拼 `/v1/messages`） |
| `BILLING_AI_CLIENT_ID` | 客户端编号 `aic_…` |
| `BILLING_AI_KEY` | AI 密钥 `ait_…`。只放在后端，不进仓库、日志、前端或手机应用 |
| `BILLING_AI_MODEL` | 模型代码，如 `claude-haiku-5-5` |

地址怎么写：

- **与 Hub 同一台服务器、容器挂在 `proxy_net` 上**：`http://billing_nginx/anthropic`，不绕公网。
- **其他机器（例如装在客户那里的）**：`https://<Hub 的域名>/anthropic`，域名向管理员要，不写进公开仓库。
  ⚠️ 公网这条路还要外层网关先放行（请求大小、超时、424），**目前没有改**：超过 1 MB 的请求会被它挡下。接入前先找管理员确认。

## 4. 用官方 SDK 调用（Python）

只用 `anthropic` SDK **1.x**，并锁定版本：

```text
anthropic>=1.17,<2
```

2.x 默认发更新的 API 版本，Hub 不接受，会返回 400。其他语言的 SDK 没有验证过；要用时先确认它发的 `anthropic-version`
是 `2023-06-01`，并跑通第 8 节的检查表。

<!-- snippet: client -->
```python
import os

import anthropic

client = anthropic.Anthropic(
    api_key=os.environ["BILLING_AI_KEY"],
    base_url=os.environ["BILLING_AI_BASE_URL"],
    default_headers={
        "X-Acuven-Client-Id": os.environ["BILLING_AI_CLIENT_ID"],
        "X-Acuven-Feature": "customer_service.reply",
    },
    # Read timeout must be at least 100 seconds while SDK retries are on (section 5).
    timeout=anthropic.Timeout(100.0, connect=5.0),
)
```

<!-- snippet: call -->
```python
response = client.messages.create(
    model=os.environ["BILLING_AI_MODEL"],
    max_tokens=1024,
    messages=[{"role": "user", "content": "What time is check-in?"}],
    # Optional: groups the calls of one conversation. Use an internal id, never a phone number.
    extra_headers={"X-Acuven-Conversation-Id": "conv_0001"},
)
```

- **`X-Acuven-Feature`（必填）**：这次调用做什么用，后台按它看用量。两到四段、用点隔开，每段小写字母开头，只含小写字母、
  数字、下划线，总长不超过 64，例如 `customer_service.reply`、`erp.receipt_extract`。每种用途各用一个，用 `extra_headers` 按次覆盖。
- **`X-Acuven-Conversation-Id`（可选）**：1–128 位的字母、数字与 `. _ : -`。它会随用量保存并给客户看，**不许放电话、邮箱、姓名**。
- 工具循环照官方写法，自己写循环或用 SDK 的 `tool_runner` 都可以。一轮就是一次调用、一条用量；工具在产品里执行。
- 图片与 PDF 只能用 `base64` 内嵌，不能给网址或文件编号。整个请求不超过 30 MiB。
- 默认上限：`max_tokens` 16000，`messages` 200 条。`max_tokens` 只是上限，按实际用量计费。
- **`max_tokens` 调大不等于一定答得完**：等模型最多约 52 秒（超过 1 MiB 的大请求约 45 秒），到时间没答完是 504
  `AI_PROVIDER_TIMEOUT`，整份答案都拿不到，而且不该重试。长任务要拆小，按实测的应答时长定大小。
- **没列在 [api.md](api.md) 允许清单里的字段一律 400。** 升级 SDK 时先跑产品自己的测试：新版本可能自动带上 Hub 没放行的字段。
- 不用 SDK 也可以直接发 HTTP：除上面的头之外，自己带 `X-Api-Key`、`anthropic-version: 2023-06-01` 与 `Content-Length`，
  错误是否可以重试看响应头 `x-should-retry`。

## 5. 等待与重试（必须遵守）

二选一：

1. **读超时 ≥ 100 秒**，可以留着 SDK 默认的重试。第 4 节的写法就是这一种。
2. **读超时更短**，必须关掉 SDK 的重试，自己的代码也不许在超时后重发：

<!-- snippet: short_timeout -->
```python
short_client = client.with_options(timeout=30.0, max_retries=0)
```

在外层限时、到点取消整个调用的（例如 `asyncio.wait_for`），按第 2 种办。

**为什么**：产品超时放弃时，Hub 仍会把这次调用做完并计费。SDK 默认再发两次，于是同一个问题付三次钱、客户被扣三次。

## 6. 出错时怎么办

SDK 会照 Hub 的指示自动重试该重试的错误。**最后抛到你代码里的，就不要再自己重发**，按下面处理：

<!-- snippet: errors -->
```python
def hub_error_code(error: anthropic.APIStatusError) -> str | None:
    body = error.body
    detail = body.get("error") if isinstance(body, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def ask(question: str) -> str:
    try:
        response = client.messages.create(
            model=os.environ["BILLING_AI_MODEL"],
            max_tokens=1024,
            messages=[{"role": "user", "content": question}],
        )
    except anthropic.APIStatusError as error:
        if hub_error_code(error) == "AI_SERVICE_BLOCKED":
            return "SERVICE_PAUSED"  # Show the paused message; do not alert engineers.
        # Log only the code and the request id, never the conversation.
        print(hub_error_code(error), error.response.headers.get("x-acuven-request-id"))
        return "TRY_LATER"
    except anthropic.APIConnectionError:  # Includes timeouts.
        return "TRY_LATER"
    return "".join(block.text for block in response.content if block.type == "text")
```

| `code` | 意思 | 产品怎么做 |
| --- | --- | --- |
| `AI_SERVICE_BLOCKED`（403） | 余额用完，或客户、项目被停用 | 显示「服务暂停」的提示或转人工。**恢复后自动可用**，不用重启，也不用另外查状态 |
| `AI_AUTH_FAILED`（401） | 密钥或客户端编号不对、已吊销 | 配置错误，通知工程师 |
| `MODEL_NOT_ALLOWED`、`VALIDATION_ERROR`、`PROVIDER_REJECTED_REQUEST`（400），`LENGTH_REQUIRED`（411），`PAYLOAD_TOO_LARGE`（413） | 请求本身有问题，重发也没用 | 改代码或配置；413 提示用户文件太大 |
| `RATE_LIMITED`、`AI_PROVIDER_RATE_LIMITED`（429），`AI_BUSY`、`AI_STORE_UNAVAILABLE`（503），`AI_PROVIDER_UNAVAILABLE`（502） | 暂时忙，没有产生费用 | SDK 已经重试过，仍失败就提示稍后再试 |
| `AI_PROVIDER_TIMEOUT`（504）、`AI_PROVIDER_RESULT_UNKNOWN`（502）、`AI_USAGE_NOT_PERSISTED`（503）、`AI_GATEWAY_UNAVAILABLE`（424） | 失败了，但供应商**可能已经收费** | **不许重发**，提示稍后再试。部署 Hub 期间会短暂出现 424 |
| `AI_PROVIDER_NOT_CONFIGURED`（503）、`INTERNAL_ERROR`（500） | Hub 自己的问题 | 提示稍后再试，通知 Hub 管理员 |

- 工具循环中途失败时，已经执行的工具（例如已经建好的预约）不会撤销。不要对用户说「没有办成」。
- 报问题时给出响应头 `X-Acuven-Request-Id`（成功也有）；它与后台那条用量的 `request_id` 相同。424 与 nginx 的 413、429 没有这个头，给时间即可。
- 一个客户多套安装时，按当前客户取它自己的密钥；取不到就不调用，**不许退回用别人的密钥**。

## 7. 语音转写（还没上线）

设计已批准（[AI-TRANSCRIPTION.md](design/AI-TRANSCRIPTION.md)），做完之前不要接。先知道三点：

- 用同一把项目 AI 密钥，本文第 1、5、6 节的规则同样适用。
- 官方 OpenAI SDK 的 `base_url` 是 `https://<Hub 的域名>/openai/v1`，**这里要写 `/v1`**，与 Anthropic 那个地址不同。
- **密钥放在 `Authorization: Bearer`，不是 `X-Api-Key`**：OpenAI 的 SDK 固定这样发，照常填 `api_key` 即可；自己发 HTTP 时不要照抄
  Anthropic 的写法，否则得到 401。

上线后由 AIH-TASK-300 写进 [api.md](api.md)，那时再补全本节。

## 8. 上线检查表

逐条核对，结果写进产品自己的接入 PR。

**配置**

- [ ] 用的是自己项目的密钥；客户机器上的是预付客户的密钥
- [ ] 产品的环境与仓库里没有任何供应商密钥，也没有 Hub 的签名凭据；原来自己上报用量的代码已关掉
- [ ] SDK 锁定在 1.x
- [ ] **等待与重试**：逐处列出每个调用的读超时、外层限时与重试次数，都符合第 5 节
- [ ] 日志里没有密钥、对话内容

**在测试或内部项目上实际走一遍**

- [ ] 普通调用成功，后台能按 `feature` 看到恰好一条用量，金额符合试算
- [ ] 用到工具、图片、PDF 的，各走一次；工具循环至少两轮
- [ ] 故意填错密钥，得到 401 且产品有合理的提示
- [ ] 停用项目后得到 403，产品显示暂停提示；恢复后不重启就能用
- [ ] 把地址指到连不上的地方，产品有替代话术，不卡死、不反复重发

**收尾**

- [ ] 产品自己的 `CLAUDE.md` 与部署说明写明「AI 只经标准接口」
- [ ] 从直连迁过来的：删掉自己的供应商密钥，并告诉管理员去吊销
