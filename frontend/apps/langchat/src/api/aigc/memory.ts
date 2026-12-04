import { requestClient } from '#/api/request';

const basePath = '/v1/aigc';

export type MemoryScope = 'ORG' | 'PRIVATE';
export type MemoryKind = 'FACT' | 'PREFERENCE' | 'SUMMARY';

export interface MemoryDTO {
  id: string;
  ownerId: string;
  departmentId?: null | string;
  scope: MemoryScope;
  kind: MemoryKind;
  content: string;
  sourceMessageId?: null | string;
  confidence: number;
  status: string;
  expiresAt?: null | number;
  metadata?: Record<string, any>;
  createTime: number;
  updateTime: number;
}

export interface MemorySettingDTO {
  enabled: boolean;
  extractionEnabled: boolean;
  scope: MemoryScope;
  retentionDays: number;
  updateTime?: null | number;
}

export interface MemoryClearResult {
  deletedCount: number;
  cleanupJobId: string;
}

export interface MemoryDeleteResult {
  deleted: boolean;
  cleanupJobId: string;
}

export interface MemoryJobDTO {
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

export interface MemoryQuery {
  kind?: MemoryKind;
  scope?: MemoryScope;
  status?: string;
}

export function listMemories(params?: MemoryQuery) {
  return requestClient.get<MemoryDTO[]>(`${basePath}/memory`, { params });
}

export function getMemory(id: string) {
  return requestClient.get<MemoryDTO>(`${basePath}/memory/${id}`);
}

export function updateMemory(
  id: string,
  payload: { content?: string; status?: 'ACTIVE' | 'DISABLED' },
) {
  return requestClient.put<MemoryDTO>(`${basePath}/memory/${id}`, payload);
}

export function deleteMemory(id: string) {
  return requestClient.delete<MemoryDeleteResult>(`${basePath}/memory/${id}`);
}

export function confirmMemory(
  id: string,
  payload: { content?: string; kind?: MemoryKind; scope?: MemoryScope } = {},
) {
  return requestClient.post<MemoryDTO>(
    `${basePath}/memory/${id}/confirm`,
    payload,
  );
}

export function getMemorySettings() {
  return requestClient.get<MemorySettingDTO>(`${basePath}/memory/settings`);
}

export function updateMemorySettings(payload: Partial<MemorySettingDTO>) {
  return requestClient.put<MemorySettingDTO>(
    `${basePath}/memory/settings`,
    payload,
  );
}

export function clearMemories() {
  return requestClient.post<MemoryClearResult>(`${basePath}/memory/clear`, {});
}

export function getMemoryCleanupJob(jobId: string) {
  return requestClient.get<MemoryJobDTO>(
    `${basePath}/memory/cleanup-jobs/${jobId}`,
  );
}