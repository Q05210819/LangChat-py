import type { AgentChatStreamEvent } from './chat';

import {
  getRequestClientAuthHeaders,
  requestClient,
  resolveRequestClientUrl,
} from '#/api/request';

import { consumeSse, parseChatStreamBlock } from './chat';

const basePath = '/v1/aigc';

export type WorkflowDefinition = Record<string, any>;

export interface WorkflowDTO {
  id: string;
  name: string;
  description?: null | string;
  status?: string;
  visibility?: string;
  currentRevisionId?: null | string;
  revisionNo?: null | number;
  definition?: null | WorkflowDefinition;
  creator?: null | string;
  updater?: null | string;
  createTime?: number;
  updateTime?: number;
}

export interface WorkflowInput {
  definition?: WorkflowDefinition;
  description?: null | string;
  name?: string;
  status?: string;
  visibility?: string;
}

export interface WorkflowRevisionDTO {
  id: string;
  workflowId: string;
  revisionNo: number;
  schemaVersion?: number;
  definition?: null | WorkflowDefinition;
  creator?: null | string;
  createTime?: number;
}

export interface WorkflowTemplateDTO extends Omit<WorkflowDTO, 'id'> {
  id: string;
  category?: null | string;
}

export interface WorkflowValidationIssue {
  path: string;
  code: string;
  message: string;
}

export interface WorkflowValidationDTO {
  valid: boolean;
  errors: WorkflowValidationIssue[];
}

export interface WorkflowRunDTO {
  id: string;
  status: string;
  workflowId?: null | string;
  workflowRevisionId?: null | string;
  step?: number;
  errorCode?: null | string;
  errorMessage?: null | string;
  checkpointTime?: null | number;
  createTime?: number;
  updateTime?: number;
}

export interface WorkflowRunEventDTO {
  schemaVersion?: number;
  runId: string;
  seq: number;
  eventId: string;
  createdAt: number;
  type: string;
  data?: Record<string, any>;
}

export interface WorkflowEventPageDTO {
  items: WorkflowRunEventDTO[];
  nextAfterSeq: number;
  hasMore: boolean;
  terminal: boolean;
  status: string;
}

export interface WorkflowTestRunInput {
  conversationId?: string;
  stream?: boolean;
  variables?: Record<string, any>;
}

export interface WorkflowRunResumeInput {
  approvalId?: string;
  decision?: 'APPROVE' | 'REJECT';
  idempotencyKey: string;
  values?: Record<string, any>;
}

// -- CRUD -----------------------------------------------------------------------------

export function listWorkflows() {
  return requestClient.get<WorkflowDTO[]>(`${basePath}/workflows`);
}

export function getWorkflow(id: string) {
  return requestClient.get<WorkflowDTO>(`${basePath}/workflows/${id}`);
}

export function createWorkflow(payload: WorkflowInput) {
  return requestClient.post<WorkflowDTO>(`${basePath}/workflows`, payload);
}

export function updateWorkflow(id: string, payload: WorkflowInput) {
  return requestClient.put<WorkflowDTO>(`${basePath}/workflows/${id}`, payload);
}

export function deleteWorkflow(id: string) {
  return requestClient.delete<boolean>(`${basePath}/workflows/${id}`);
}

export function listWorkflowRevisions(id: string) {
  return requestClient.get<WorkflowRevisionDTO[]>(
    `${basePath}/workflows/${id}/revisions`,
  );
}

export function getWorkflowRevision(id: string, revisionId: string) {
  return requestClient.get<WorkflowRevisionDTO>(
    `${basePath}/workflows/${id}/revisions/${revisionId}`,
  );
}

export function validateWorkflow(
  id: string,
  payload: { definition?: WorkflowDefinition; revisionId?: string } = {},
) {
  return requestClient.post<WorkflowValidationDTO>(
    `${basePath}/workflows/${id}/validate`,
    payload,
  );
}

export function publishWorkflow(id: string, revisionId: string) {
  return requestClient.post<WorkflowDTO>(
    `${basePath}/workflows/${id}/publish`,
    { revisionId },
  );
}

// -- templates ------------------------------------------------------------------------

export function listWorkflowTemplates() {
  return requestClient.get<WorkflowTemplateDTO[]>(
    `${basePath}/workflow-templates`,
  );
}

export function getWorkflowTemplate(id: string) {
  return requestClient.get<WorkflowTemplateDTO>(
    `${basePath}/workflow-templates/${id}`,
  );
}

export function createWorkflowFromTemplate(payload: {
  name?: string;
  templateRevisionId?: string;
  variables?: Record<string, any>;
}) {
  return requestClient.post<WorkflowDTO>(
    `${basePath}/workflows/from-template`,
    payload,
  );
}

// -- runs -----------------------------------------------------------------------------

export function getWorkflowRun(runId: string) {
  return requestClient.get<WorkflowRunDTO>(`${basePath}/runs/${runId}`);
}

export function listWorkflowRunEvents(
  runId: string,
  afterSeq = 0,
  limit = 100,
) {
  return requestClient.get<WorkflowEventPageDTO>(
    `${basePath}/runs/${runId}/events`,
    { params: { afterSeq, limit } },
  );
}

export function cancelWorkflowRun(runId: string) {
  return requestClient.post<boolean>(`${basePath}/runs/${runId}/cancel`, {});
}

/** 以 SSE 流式发起一次测试运行。 */
export async function testRunWorkflow(
  id: string,
  payload: WorkflowTestRunInput,
  onEvent: (event: AgentChatStreamEvent) => void,
  signal?: AbortSignal,
) {
  await streamRun(
    `${basePath}/workflows/${id}/test-runs`,
    { stream: true, ...payload },
    onEvent,
    signal,
  );
}

/** 以 SSE 流式恢复一次运行（审批 / 中断续跑）。 */
export async function resumeWorkflowRun(
  runId: string,
  payload: WorkflowRunResumeInput,
  onEvent: (event: AgentChatStreamEvent) => void,
  signal?: AbortSignal,
  afterSeq = 0,
) {
  await streamRun(
    `${basePath}/runs/${runId}/resume?stream=true&afterSeq=${afterSeq}`,
    payload,
    onEvent,
    signal,
  );
}

async function streamRun(
  path: string,
  body: Record<string, any>,
  onEvent: (event: AgentChatStreamEvent) => void,
  signal?: AbortSignal,
) {
  const response = await fetch(resolveRequestClientUrl(path), {
    body: JSON.stringify(body),
    headers: {
      ...getRequestClientAuthHeaders(),
      'Content-Type': 'application/json',
    },
    method: 'POST',
    signal,
  });
  if (!response.ok) {
    throw new Error((await response.text()) || '工作流运行失败');
  }
  if (!response.body) {
    throw new Error('工作流事件流为空');
  }
  await consumeSse(response, (block) => {
    const event = parseChatStreamBlock(block);
    if (event) {
      onEvent(event);
    }
  });
}
