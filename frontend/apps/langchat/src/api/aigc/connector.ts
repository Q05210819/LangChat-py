import { requestClient } from '#/api/request';

const basePath = '/v1/aigc';

export interface OpenApiOperationDTO {
  id: string;
  connectorId: string;
  operationKey: string;
  operationId?: null | string;
  httpMethod: string;
  path: string;
  toolName: string;
  schemaHash: string;
  inputSchema?: Record<string, any>;
  enabled: boolean;
  sideEffectClass: string;
  approvalRequired: boolean;
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface OpenApiConnectorDTO {
  id: string;
  name: string;
  baseUrl: string;
  spec?: Record<string, any>;
  specHash: string;
  credentialId?: null | string;
  timeoutSeconds: number;
  enabled: boolean;
  status: string;
  operations: OpenApiOperationDTO[];
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface OpenApiConnectorInput {
  name: string;
  baseUrl: string;
  spec: Record<string, any>;
  credential?: string;
  credentialId?: string;
  timeoutSeconds?: number;
  enabled?: boolean;
  status?: string;
}

export interface OpenApiOperationUpdate {
  approvalRequired?: boolean;
  enabled?: boolean;
  sideEffectClass?: 'READ' | 'WRITE';
  toolName?: string;
}

export interface OperationDiff {
  added: OpenApiOperationDTO[];
  removed: OpenApiOperationDTO[];
  changed: OpenApiOperationDTO[];
  unchanged: OpenApiOperationDTO[];
}

export interface DiscoveryResult {
  connectorId: string;
  specHash: string;
  diff: OperationDiff;
  operations: OpenApiOperationDTO[];
}

export interface ConnectorTestResult {
  ok: boolean;
  statusCode: number;
  elapsedMs: number;
  bodyPreview?: null | string;
}

export interface CustomToolDTO {
  id: string;
  name: string;
  description?: null | string;
  httpMethod: string;
  urlTemplate: string;
  parameters?: Record<string, any>;
  headerCredentialRefs?: Record<string, string>;
  timeoutSeconds: number;
  approvalRequired: boolean;
  enabled: boolean;
  toolName: string;
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface CustomToolInput {
  name: string;
  description?: string;
  httpMethod?: string;
  urlTemplate: string;
  parameters?: Record<string, any>;
  headerCredentials?: Record<string, string>;
  timeoutSeconds?: number;
  approvalRequired?: boolean;
  enabled?: boolean;
}

export interface A2ASkillDTO {
  id: string;
  name: string;
  description?: string;
  tags?: string[];
}

export interface A2APeerDTO {
  id: string;
  name: string;
  cardUrl: string;
  cardHash: string;
  protocolVersion: string;
  interfaceUrl: string;
  credentialId?: null | string;
  allowedSkills: string[];
  skills: A2ASkillDTO[];
  timeoutSeconds: number;
  enabled: boolean;
  status: string;
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface A2APeerInput {
  name: string;
  cardUrl: string;
  credential?: string;
  credentialId?: string;
  allowedSkills?: string[];
  timeoutSeconds?: number;
  enabled?: boolean;
}

export interface A2ADiscoveryResult {
  peerId: string;
  cardHash: string;
  protocolVersion: string;
  skills: A2ASkillDTO[];
  allowedSkills: string[];
}

// -- OpenAPI connectors ---------------------------------------------------------------

export function listOpenApiConnectors() {
  return requestClient.get<OpenApiConnectorDTO[]>(
    `${basePath}/connectors/openapi`,
  );
}

export function getOpenApiConnector(id: string) {
  return requestClient.get<OpenApiConnectorDTO>(
    `${basePath}/connectors/openapi/${id}`,
  );
}

export function createOpenApiConnector(payload: OpenApiConnectorInput) {
  return requestClient.post<OpenApiConnectorDTO>(
    `${basePath}/connectors/openapi`,
    payload,
  );
}

export function deleteOpenApiConnector(id: string) {
  return requestClient.delete<boolean>(`${basePath}/connectors/openapi/${id}`);
}

export function discoverOpenApiConnector(id: string) {
  return requestClient.post<DiscoveryResult>(
    `${basePath}/connectors/openapi/${id}/discover`,
    {},
  );
}

export function testOpenApiConnector(id: string, operationId?: string) {
  return requestClient.post<ConnectorTestResult>(
    `${basePath}/connectors/openapi/${id}/test`,
    {},
    { params: { operation_id: operationId } },
  );
}

export function updateOpenApiOperation(
  connectorId: string,
  operationKey: string,
  payload: OpenApiOperationUpdate,
) {
  return requestClient.put<OpenApiOperationDTO>(
    `${basePath}/connectors/openapi/${connectorId}/operations/${operationKey}`,
    payload,
  );
}

// -- custom tools ---------------------------------------------------------------------

export function listCustomTools() {
  return requestClient.get<CustomToolDTO[]>(`${basePath}/custom-tools`);
}

export function getCustomTool(id: string) {
  return requestClient.get<CustomToolDTO>(`${basePath}/custom-tools/${id}`);
}

export function createCustomTool(payload: CustomToolInput) {
  return requestClient.post<CustomToolDTO>(
    `${basePath}/custom-tools`,
    payload,
  );
}

export function updateCustomTool(id: string, payload: CustomToolInput) {
  return requestClient.put<CustomToolDTO>(
    `${basePath}/custom-tools/${id}`,
    payload,
  );
}

export function deleteCustomTool(id: string) {
  return requestClient.delete<boolean>(`${basePath}/custom-tools/${id}`);
}

// -- A2A peers ------------------------------------------------------------------------

export function listA2APeers() {
  return requestClient.get<A2APeerDTO[]>(`${basePath}/a2a/peers`);
}

export function getA2APeer(id: string) {
  return requestClient.get<A2APeerDTO>(`${basePath}/a2a/peers/${id}`);
}

export function createA2APeer(payload: A2APeerInput) {
  return requestClient.post<A2APeerDTO>(`${basePath}/a2a/peers`, payload);
}

export function discoverA2APeer(id: string) {
  return requestClient.post<A2ADiscoveryResult>(
    `${basePath}/a2a/peers/${id}/discover`,
    {},
  );
}

export function deleteA2APeer(id: string) {
  return requestClient.delete<boolean>(`${basePath}/a2a/peers/${id}`);
}