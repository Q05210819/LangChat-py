# SSE 事件契约（二期 / WS12）

本文件是 `docs/contracts/openapi.json` 的配套说明，描述平台流式响应（Server-Sent Events）的实际线格式。来源为真实代码 `backend/app/api/sse.py`（`chunk_for_event` / `encode_event` / `platform_sse`，第 22–93 行）；OpenAPI 只描述 JSON 请求/响应，无法表达 SSE 帧，故单列于此，供 `docs/phase2-developer-guide.md` 与 `docs/phase2-customization-package.md` 引用。

## 1. 线格式总则

- 传输为 `text/event-stream`。前端按 `\n\n` 切分帧，读取 `data:` 行并整帧 `JSON.parse`。
- **每个事件是一个完整 JSON 文档**，放在单条 `data:` 行内；不使用 SSE 的 `event:` 命名行。
- 平台自定义运行事件（tool/rag/error/completed 等）统一嵌套在 OpenAI chunk 的 `choices[0].delta.event` 中。
- 心跳为 SSE 注释 `: ping\n\n`（默认每 15 秒，`platform_sse(..., heartbeat_seconds=15.0)`），原前端解析器会忽略注释。
- 流结束发 `data: [DONE]\n\n`。

## 2. OpenAI chunk 信封

```json
{
  "id": "chatcmpl-<run_id>",
  "object": "chat.completion.chunk",
  "created": 1730000000,
  "model": "<model>",
  "choices": [
    { "index": 0, "delta": {}, "finish_reason": null }
  ]
}
```

## 3. 事件类型 → delta 映射

| 内部事件 type | `choices[0].delta` 形状 | 说明 |
| --- | --- | --- |
| `message.start` | `{"role": "assistant"}` | 助手回合开始 |
| `message.delta` | `{"content": "<text>"}` | 增量正文 |
| `message.stop` | `{}`（`finish_reason` 置为 `payload.finish_reason or "stop"`） | 回合结束 |
| `tool.before` / `tool.executed` / `tool.after` / `tool.error` | `{"event": {"name": "<type>", "type": "tool", ...payload}}` | 工具生命周期 |
| `rag.*`（如 `rag.retrieved`） | `{"event": {"name": "<type>", "type": "rag", ...payload}}` | 检索增强 |
| `error` / `timeout` | `{"event": {"name": "<type>", "type": "error", ...payload}}` | 失败语义 |
| `message.completed` | `{"event": {"name": "message.completed", ...payload}}` | 完成汇总 |
| 其他自定义事件 | `{"event": {"name": "<type>", ...payload}}` | 透传 |

> 约定：`type` 为 `tool` / `rag` / `error` 的细分事件都在 `delta.event` 内；正文增量始终走 `delta.content`。

## 4. 帧示例

正文增量：

```
data: {"id":"chatcmpl-run-1","object":"chat.completion.chunk","created":1730000000,"model":"e2e-agent","choices":[{"index":0,"delta":{"content":"你好"},"finish_reason":null}]}

```

工具事件：

```
data: {"id":"chatcmpl-run-1","object":"chat.completion.chunk","created":1730000000,"model":"e2e-agent","choices":[{"index":0,"delta":{"event":{"name":"tool.before","type":"tool","tool":"search"}},"finish_reason":null}]}

```

心跳与结束：

```
: ping

data: [DONE]

```

## 5. 与非流式错误信封的区别

- 平台业务接口（`/api/v1/...`）统一信封 `{code,message,data,requestId}`（见 `backend/app/api/errors.py:38-57` 的 `ok()` / `fail()`）。
- 面向 OpenAI 兼容的 `/v1/...` 外部接口不使用平台信封，错误为 `{"error": {...}}`（见 `errors.py` 中 `_OPENAI_ERROR_TYPES` 附近）。
- SSE 在运行期出错时通过 `error`/`timeout` 事件（`delta.event.type="error"`）下发，随后仍以 `[DONE]` 收尾。
