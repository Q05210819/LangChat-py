import type { BaseEntity } from './_shared';

import { requestClient } from '#/api/request';

import { createCrudApi } from './_shared';

/**
 * 知识库实体。
 */
export interface AigcKnowledge extends BaseEntity {
  coverUrl?: string;
  description?: string;
  maxResults?: number;
  minScore?: number;
  name?: string;
  tags?: string;
  vectorModelId?: string;
  vectorStoreId?: string;
  visibility?: string;
}

export interface RerankerConfig {
  mode: string;
  modelId?: null | string;
}

export interface RetrievalConfigDTO {
  profile: string;
  topK: number;
  rrfK: number;
  reranker: RerankerConfig;
}

export interface RetrievalConfigInput {
  profile: string;
  topK?: number;
  rrfK?: number;
  reranker?: RerankerConfig;
}

export interface ReparseInput {
  ocrProfile?: string;
  parserProfile?: string;
}

export interface ReparseResult {
  jobId: string;
  status: string;
}

export interface KnowledgeJobDTO {
  id: string;
  kind: string;
  status: string;
  progress: number;
  attempt: number;
  maxAttempts: number;
  error?: null | string;
  createTime: number;
  updateTime: number;
}

export const knowledgeApi = createCrudApi<AigcKnowledge>('/v1/aigc/knowledges');

export function getRetrievalConfig(knowledgeId: string) {
  return requestClient.get<RetrievalConfigDTO>(
    `/v1/aigc/knowledges/${knowledgeId}/retrieval-config`,
  );
}

export function updateRetrievalConfig(
  knowledgeId: string,
  payload: RetrievalConfigInput,
) {
  return requestClient.put<RetrievalConfigDTO>(
    `/v1/aigc/knowledges/${knowledgeId}/retrieval-config`,
    payload,
  );
}

export function reparseDoc(
  docId: string,
  payload: ReparseInput = {},
  knowledgeId?: string,
) {
  return requestClient.post<ReparseResult>(
    `/v1/aigc/docs/${docId}/reparse`,
    payload,
    { params: { knowledgeId } },
  );
}

export function getJob(jobId: string) {
  return requestClient.get<KnowledgeJobDTO>(`/v1/aigc/jobs/${jobId}`);
}