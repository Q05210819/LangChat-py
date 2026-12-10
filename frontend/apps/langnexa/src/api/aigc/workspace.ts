import { requestClient } from '#/api/request';

const basePath = '/v1/aigc';

export interface WorkspaceDTO {
  id: string;
  conversationId?: null | string;
  name: string;
  status: string;
  ownerId: string;
  departmentId?: null | string;
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface WorkspaceFileDTO {
  id: string;
  workspaceId: string;
  name: string;
  path: string;
  mediaType: string;
  size: number;
  kind: string;
  runId?: null | string;
  createdBy?: null | string;
  createTime: number;
  url: string;
}

export interface WorkspaceInput {
  conversationId?: string;
  name?: string;
}

export interface WorkspaceFileRefInput {
  fileId: string;
  path?: string;
  name?: string;
  kind?: string;
  runId?: string;
}

export function listWorkspaces() {
  return requestClient.get<WorkspaceDTO[]>(`${basePath}/workspaces`);
}

export function createWorkspace(payload: WorkspaceInput) {
  return requestClient.post<WorkspaceDTO>(`${basePath}/workspaces`, payload);
}

export function listWorkspaceFiles(workspaceId: string, pathPrefix?: string) {
  return requestClient.get<WorkspaceFileDTO[]>(
    `${basePath}/workspaces/${workspaceId}/files`,
    { params: { pathPrefix } },
  );
}

export function uploadWorkspaceFile(
  workspaceId: string,
  file: File,
  meta: { kind?: string; path?: string; runId?: string } = {},
) {
  const form = new FormData();
  form.append('file', file);
  if (meta.path) form.append('path', meta.path);
  if (meta.kind) form.append('kind', meta.kind);
  if (meta.runId) form.append('runId', meta.runId);
  return requestClient.post<WorkspaceFileDTO>(
    `${basePath}/workspaces/${workspaceId}/files`,
    form,
    { headers: { 'Content-Type': 'multipart/form-data' } },
  );
}

export function addWorkspaceFileRef(
  workspaceId: string,
  payload: WorkspaceFileRefInput,
) {
  return requestClient.post<WorkspaceFileDTO>(
    `${basePath}/workspaces/${workspaceId}/files`,
    payload,
  );
}

export function deleteWorkspaceFile(workspaceId: string, fileId: string) {
  return requestClient.delete<boolean>(
    `${basePath}/workspaces/${workspaceId}/files/${fileId}`,
  );
}