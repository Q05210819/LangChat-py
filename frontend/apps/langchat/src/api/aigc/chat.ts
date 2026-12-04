import type { BaseEntity } from './_shared';

import { $t } from '@vben/locales';

import {
  getRequestClientAuthHeaders,
  requestClient,
  resolveRequestClientUrl,
} from '#/api/request';

export const CHAT_ROLE = {
  ASSISTANT: 'assistant',
  SYSTEM: 'system',
  TOOL: 'tool',
  USER: 'user',
} as const;

export const CHAT_STREAM_EVENT = {
  ANALYSIS_ECHART: 'analysis.echart',
  ANALYSIS_TABLE: 'analysis.table',
  APPROVAL_REQUIRED: 'approval.required',
  ARTIFACT_CREATED: 'artifact.created',
  DONE: 'done',
  ERROR: 'error',
  LOG_DELTA: 'log.delta',
  MEDIA_GENERATE: 'media.generate',
  MESSAGE_COMPLETED: 'message.completed',
  MESSAGE_DELTA: 'message.delta',
  MESSAGE_START: 'message.start',
  MESSAGE_STOP: 'message.stop',
  RAG_RETRIEVED: 'rag.retrieved',
  REVIEW_REQUIRED: 'review-required',
  RUN_COMPLETED: 'run.completed',
  RUN_FAILED: 'run.failed',
  RUN_INTERRUPTED: 'run.interrupted',
  RUN_RESUMED: 'run.resumed',
  TIMEOUT: 'timeout',
  TOOL_AFTER: 'tool.after',
  TOOL_BEFORE: 'tool.before',
  TOOL_ERROR: 'tool.error',
  TOOL_EXECUTED: 'tool.executed',
  WORKFLOW_NODE_COMPLETED: 'workflow.node.completed',
  WORKFLOW_NODE_STARTED: 'workflow.node.started',
} as const;

/** 事件流中可能出现的全部事件名联合。 */
export type ChatStreamEventType =
  (typeof CHAT_STREAM_EVENT)[keyof typeof CHAT_STREAM_EVENT];

/**
 * 会话实体。
 */
export interface AigcConversation extends BaseEntity {
  agentId?: string;
  shareId?: string;
  title?: string;
}

/**
 * 消息实体。
 */
export interface AigcMessage extends BaseEntity {
  agentId?: string;
  attachments?: string;
  chatId?: string;
  conversationId?: string;
  duration?: number;
  finishReason?: string;
  inputToken?: number;
  likes?: boolean;
  message?: string;
  model?: string;
  outputToken?: number;
  role?: string;
  traceInfo?: string;
  type?: string;
}

export interface AigcMessageEvent extends BaseEntity {
  agentId?: string;
  chatId?: string;
  conversationId?: string;
  eventIndex?: number;
  eventName?: string;
  eventStatus?: string;
  eventType?: string;
  messageId?: string;
  payloadJson?: string;
}

/**
 * 对话消息输入。
 */
export interface ChatCompletionMessage {
  content?: string;
  name?: string;
  role:
    | typeof CHAT_ROLE.ASSISTANT
    | typeof CHAT_ROLE.SYSTEM
    | typeof CHAT_ROLE.TOOL
    | typeof CHAT_ROLE.USER;
}

export interface ChatAttachment {
  contentType?: string;
  id?: string;
  name?: string;
  size?: number;
  url?: string;
}

/**
 * 对话完成请求。
 */
export interface ChatCompletionRequest {
  agentId?: string;
  attachments?: ChatAttachment[];
  conversationId?: string;
  messages: ChatCompletionMessage[];
  model?: string;
  stream?: boolean;
  temperature?: number;
  topP?: number;
}

/**
 * 会话列表查询。
 */
export interface ConversationQuery {
  agentId?: string;
  pageNo?: number;
  pageSize?: number;
}

export interface CreateConversationPayload {
  agentId: string;
  title?: string;
}

export interface MessageEventQuery {
  chatId?: string;
  conversationId?: string;
  messageId?: string;
}

/**
 * 流式事件对象。
 *
 * 说明：线上 SSE 帧本身不携带 seq / runId / eventId，`runId` 仅从分片 id 的
 * `chatcmpl-` 前缀解析，`seq` 只在 `GET /runs/{id}/events` 的 JSON 事件里出现，
 * 此处字段用于统一承载补拉事件与在线事件。
 */
export interface AgentChatStreamEvent {
  completionId?: string;
  conversationId?: string;
  created?: number;
  eventId?: string;
  eventType?: string;
  id?: string;
  payload?: OpenAiChatCompletionChunk | { marker: '[DONE]' };
  runId?: string;
  seq?: number;
}

/** 一次流请求中解析出的运行元信息（首次出现 runId 时上报）。 */
export interface ChatRunMeta {
  conversationId?: string;
  runId: string;
}

/** 一个已解析的 SSE 数据块。 */
export interface SseBlock {
  data: string;
  event?: string;
  id?: string;
}

export interface OpenAiDeltaEventPayload {
  chart_type?: string;
  code?: string;
  columns?: string[];
  detail?: Record<string, unknown>;
  failed?: boolean;
  finish_reason?: string;
  items?: KnowledgeReferenceItem[];
  message?: string;
  message_id?: string;
  name?: string;
  option?: Record<string, unknown>;
  phase?: string;
  request_id?: string;
  requestId?: string;
  result?: string;
  row_count?: number;
  rows?: Record<string, unknown>[];
  sql?: string;
  status?: string;
  tool_name?: string;
  toolName?: string;
  title?: string;
  type?: 'error' | 'log' | 'rag' | 'tool' | string;
  [key: string]: unknown;
}

/**
 * OpenAI 风格增量对象。
 */
export interface OpenAiChatCompletionDelta {
  content?: string;
  event?: OpenAiDeltaEventPayload;
  role?: string;
}

/**
 * OpenAI 风格选项对象。
 */
export interface OpenAiChatCompletionChoice {
  delta?: OpenAiChatCompletionDelta;
  finish_reason?: null | string;
  finishReason?: string;
  index?: number;
}

/**
 * OpenAI 风格流式分片。
 */
export interface OpenAiChatCompletionChunk {
  choices?: OpenAiChatCompletionChoice[];
  created?: number;
  id?: string;
  model?: string;
  object?: string;
}

/**
 * OpenAI 风格完成结果。
 */
export interface OpenAiChatCompletionResult {
  conversation_id?: string;
  conversationId?: string;
  finish_reason?: string;
  finishReason?: string;
  id?: string;
  message_id?: string;
  messageId?: string;
  model?: string;
  usage?: {
    completion_tokens?: number;
    completionTokens?: number;
    prompt_tokens?: number;
    promptTokens?: number;
    total_tokens?: number;
    totalTokens?: number;
  };
}

/**
 * 知识检索条目。
 */
export interface KnowledgeReferenceItem {
  content?: string;
  docsId?: string;
  docsName?: string;
  knowledgeId?: string;
  knowledgeName?: string;
  score?: number;
  segmentId?: string;
}

/**
 * Tool 执行结果。
 */
export interface ToolExecutionPayload {
  arguments?: string;
  failed?: boolean;
  request_id?: string;
  requestId?: string;
  result?: string;
  tool_name?: string;
  toolName?: string;
}

export interface StreamHandlers {
  onEvent?: (event: AgentChatStreamEvent) => void;
  onRunMeta?: (meta: ChatRunMeta) => void;
}

/**
 * 获取会话列表。
 */
export function listConversationApi(params?: ConversationQuery) {
  return requestClient.get<AigcConversation[]>('/v1/chat/conversations', {
    params,
  });
}

/**
 * 创建会话。
 */
export function createConversationApi(payload: CreateConversationPayload) {
  return requestClient.post<AigcConversation>('/v1/chat/conversations', payload);
}

/**
 * 获取会话消息列表。
 */
export function listConversationMessagesApi(conversationId: string) {
  return requestClient.get<AigcMessage[]>(
    `/v1/chat/conversations/${conversationId}/messages`,
  );
}

export function updateConversationApi(
  conversationId: string,
  payload: Partial<AigcConversation>,
) {
  return requestClient.put<boolean>(
    `/v1/chat/conversations/${conversationId}`,
    payload,
  );
}

export function removeConversationApi(conversationId: string) {
  return requestClient.delete<boolean>(`/v1/chat/conversations/${conversationId}`);
}

export function listMessageEventsApi(params?: MessageEventQuery) {
  return requestClient.get<AigcMessageEvent[]>('/v1/aigc/message-events', {
    params,
  });
}

/**
 * 提交一次对话请求。
 */
export function createChatCompletionApi(payload: ChatCompletionRequest) {
  return requestClient.post('/v1/chat/completions', payload);
}

/**
 * 以 SSE 方式发起对话流请求。
 */
export async function createChatCompletionStreamApi(
  payload: ChatCompletionRequest,
  handlers: StreamHandlers = {},
  signal?: AbortSignal,
) {
  const response = await fetch(
    resolveRequestClientUrl('/v1/chat/completions'),
    {
      body: JSON.stringify({
        ...payload,
        stream: true,
      }),
      headers: {
        ...getRequestClientAuthHeaders(),
        'Content-Type': 'application/json',
      },
      method: 'POST',
      signal,
    },
  );

  if (!response.ok) {
    const errorText = await response.text();
    throw new Error(
      errorText ||
        $t('chat.runtime.errors.apiRequestFailed', { status: response.status }),
    );
  }

  if (!response.body) {
    throw new Error($t('chat.runtime.errors.apiStreamEmpty'));
  }

  const emittedRunId = { value: '' };
  await consumeSse(response, (block) => {
    const event = parseChatStreamBlock(block);
    if (!event) {
      return;
    }
    handlers.onEvent?.(event);
    if (event.runId && emittedRunId.value !== event.runId) {
      emittedRunId.value = event.runId;
      handlers.onRunMeta?.({
        conversationId: event.conversationId,
        runId: event.runId,
      });
    }
  });
}

/**
 * 解析单个 SSE 数据块（以空行分隔）。遵循 SSE 规范：
 * - `data:` 多行以 `\n` 连接；
 * - 字段值去除一个前导空格；
 * - 以 `:` 开头的注释行忽略。
 */
export function parseSseBlock(block: string): SseBlock | null {
  const dataLines: string[] = [];
  let event: string | undefined;
  let id: string | undefined;

  for (const rawLine of block.split(/\r?\n/u)) {
    if (!rawLine || rawLine.startsWith(':')) {
      continue;
    }
    const sep = rawLine.indexOf(':');
    const field = sep === -1 ? rawLine : rawLine.slice(0, sep);
    let value = sep === -1 ? '' : rawLine.slice(sep + 1);
    if (value.startsWith(' ')) {
      value = value.slice(1);
    }
    switch (field) {
      case 'data': {
        dataLines.push(value);
        break;
      }
      case 'event': {
        event = value.trim();
        break;
      }
      case 'id': {
        id = value.trim();
        break;
      }
      default: {
        break;
      }
    }
  }

  if (dataLines.length === 0) {
    return null;
  }
  return { data: dataLines.join('\n'), event, id };
}

/**
 * 消费一个 SSE 响应的全部数据块，逐块回调（自动处理跨 chunk 的半包与结尾残包）。
 */
export async function consumeSse(
  response: Response,
  onBlock: (block: SseBlock) => void,
): Promise<void> {
  const reader = response.body?.getReader();
  if (!reader) {
    return;
  }
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const { done, value } = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
    const blocks = buffer.split(/\r?\n\r?\n/u);
    buffer = blocks.pop() || '';
    for (const block of blocks) {
      const parsed = parseSseBlock(block);
      if (parsed) {
        onBlock(parsed);
      }
    }
    if (done) {
      break;
    }
  }
  if (buffer.trim()) {
    const parsed = parseSseBlock(buffer);
    if (parsed) {
      onBlock(parsed);
    }
  }
}

/**
 * 将底层 SSE 数据块转换为统一的对话流事件。
 */
export function parseChatStreamBlock(
  block: SseBlock,
): AgentChatStreamEvent | null {
  const dataText = block.data.trim();
  if (!dataText) {
    return null;
  }
  if (dataText === '[DONE]') {
    return {
      created: Date.now(),
      eventType: CHAT_STREAM_EVENT.DONE,
      payload: { marker: '[DONE]' },
    };
  }
  let payload: OpenAiChatCompletionChunk;
  try {
    payload = JSON.parse(dataText) as OpenAiChatCompletionChunk;
  } catch {
    return null;
  }
  return toStreamEvent(payload, block.event, block.id);
}

/** 从 `chatcmpl-<runId>` 形式的分片 id 中解析运行 id。 */
export function extractRunId(id?: string): string | undefined {
  if (!id || !id.startsWith('chatcmpl-')) {
    return undefined;
  }
  const runId = id.slice('chatcmpl-'.length);
  return runId || undefined;
}

function toStreamEvent(
  payload: OpenAiChatCompletionChunk,
  sseEventName?: string,
  sseId?: string,
): AgentChatStreamEvent {
  const delta = payload.choices?.[0]?.delta;
  const deltaEvent = delta?.event;
  const inferredEventType = inferEventType(payload, sseEventName);
  const detail = deltaEvent?.detail || {};
  const detailConversationId = String(
    (detail as Record<string, unknown>).conversation_id ||
      (detail as Record<string, unknown>).conversationId ||
      '',
  );
  return {
    completionId: payload.id,
    conversationId: detailConversationId || undefined,
    created: payload.created,
    eventId: sseId,
    eventType: inferredEventType,
    id: buildStreamEventId(payload, inferredEventType, deltaEvent),
    payload,
    runId: extractRunId(payload.id),
  };
}

function inferEventType(
  payload: OpenAiChatCompletionChunk,
  sseEventName?: string,
) {
  if (sseEventName) {
    return sseEventName;
  }
  const choice = payload.choices?.[0];
  const delta = choice?.delta;
  const deltaEvent = delta?.event;
  const eventName = String(deltaEvent?.name || '');
  if (eventName) {
    return eventName;
  }
  if (delta?.content) {
    return CHAT_STREAM_EVENT.MESSAGE_DELTA;
  }
  if (delta?.role === CHAT_ROLE.ASSISTANT) {
    return CHAT_STREAM_EVENT.MESSAGE_START;
  }
  if (choice?.finish_reason || choice?.finishReason) {
    return CHAT_STREAM_EVENT.MESSAGE_STOP;
  }
  return CHAT_STREAM_EVENT.MESSAGE_DELTA;
}

function buildStreamEventId(
  payload: OpenAiChatCompletionChunk,
  eventType: string,
  deltaEvent?: OpenAiDeltaEventPayload,
) {
  const suffix = [
    String(deltaEvent?.request_id || deltaEvent?.requestId || ''),
    String(deltaEvent?.message_id || ''),
    String(deltaEvent?.phase || ''),
    String(deltaEvent?.tool_name || deltaEvent?.toolName || ''),
    String(payload.choices?.[0]?.delta?.content || '').slice(0, 16),
    String(
      payload.choices?.[0]?.finish_reason ||
        payload.choices?.[0]?.finishReason ||
        '',
    ),
    String(payload.created || ''),
  ]
    .filter(Boolean)
    .join(':');
  return [
    String(payload.id || 'chunk'),
    eventType,
    suffix || String(Math.random()).slice(2, 8),
  ].join(':');
}
