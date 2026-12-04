import type { BaseEntity } from './_shared';

import { requestClient } from '#/api/request';

/**
 * 提示词变量类型。
 */
export type PromptVariableType =
  | 'BOOLEAN'
  | 'ENUM'
  | 'INTEGER'
  | 'NUMBER'
  | 'STRING';

export interface PromptVariable {
  name: string;
  type: PromptVariableType;
  required?: boolean;
  default?: unknown;
  enum?: string[];
}

export interface PromptTemplate extends BaseEntity {
  name: string;
  category?: string;
  visibility?: 'ORG' | 'PRIVATE';
  status?: string;
  currentRevisionId?: string;
  content?: string;
  variables?: PromptVariable[];
}

export interface PromptRevision extends BaseEntity {
  templateId: string;
  revisionNo: number;
  schemaVersion?: number;
  content: string;
  variables?: PromptVariable[];
}

export interface InstantiatePromptPayload {
  variables?: Record<string, unknown>;
  name?: string;
  appType?: string;
  visibility?: 'ORG' | 'PRIVATE';
}

const basePath = '/v1/aigc/prompts';

export function listPrompts() {
  return requestClient.get<PromptTemplate[]>(basePath);
}

export function getPrompt(id: string) {
  return requestClient.get<PromptTemplate>(`${basePath}/${id}`);
}

export function createPrompt(payload: Partial<PromptTemplate>) {
  return requestClient.post<PromptTemplate>(basePath, payload);
}

export function updatePrompt(id: string, payload: Partial<PromptTemplate>) {
  return requestClient.put<PromptTemplate>(`${basePath}/${id}`, payload);
}

export function deletePrompt(id: string) {
  return requestClient.delete<boolean>(`${basePath}/${id}`);
}

export function listPromptRevisions(id: string) {
  return requestClient.get<PromptRevision[]>(`${basePath}/${id}/revisions`);
}

export function instantiatePrompt(
  id: string,
  payload: InstantiatePromptPayload,
) {
  return requestClient.post<{ id: string }>(
    `${basePath}/${id}/instantiate`,
    payload,
  );
}
