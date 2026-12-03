import { requestClient } from '#/api/request';

const path = '/v1/departments';
const authPath = '/v1/auth';

export interface DepartmentDTO {
  id: string;
  name: string;
  code?: null | string;
  parentId?: null | string;
  status: number;
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface DepartmentNode {
  id: string;
  name: string;
  code?: null | string;
  parentId?: null | string;
  status: number;
  children: DepartmentNode[];
}

export interface DepartmentInput {
  name?: string;
  code?: string;
  parentId?: string;
  status?: number;
}

export interface UserDepartmentsDTO {
  userId: string;
  departmentIds: string[];
  primaryId?: null | string;
}

export interface DataScopeDTO {
  resourceKind: string;
  scopeType: string;
  customScope?: null | Record<string, any>;
}

export const RESOURCE_KINDS = [
  'agent',
  'knowledge',
  'file',
  'prompt',
  'datasource',
  'conversation',
  'mcp',
  'skill',
] as const;

export function listDepartments() {
  return requestClient.get<DepartmentDTO[]>(path);
}

export function getDepartmentTree() {
  return requestClient.get<DepartmentNode[]>(`${path}/tree`);
}

export function getDepartment(id: string) {
  return requestClient.get<DepartmentDTO>(`${path}/${id}`);
}

export function createDepartment(payload: DepartmentInput) {
  return requestClient.post<DepartmentDTO>(path, payload);
}

export function updateDepartment(id: string, payload: DepartmentInput) {
  return requestClient.put<DepartmentDTO>(`${path}/${id}`, payload);
}

export function deleteDepartment(id: string) {
  return requestClient.delete<boolean>(`${path}/${id}`);
}

export function getUserDepartments(userId: string) {
  return requestClient.get<UserDepartmentsDTO>(
    `${authPath}/users/${userId}/departments`,
  );
}

export function setUserDepartments(
  userId: string,
  payload: { departmentIds: string[]; primaryId?: string },
) {
  return requestClient.put<boolean>(
    `${authPath}/users/${userId}/departments`,
    payload,
  );
}

export function getRoleDataScopes(roleId: string) {
  return requestClient.get<DataScopeDTO[]>(
    `${authPath}/roles/${roleId}/data-scopes`,
  );
}

export function setRoleDataScopes(roleId: string, payload: DataScopeDTO[]) {
  return requestClient.put<boolean>(
    `${authPath}/roles/${roleId}/data-scopes`,
    payload,
  );
}