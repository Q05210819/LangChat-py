import { requestClient } from '#/api/request';

const datasourcePath = '/v1/datasources';
const reviewsPath = '/v1/query-reviews';

export interface SemanticModelDTO {
  id: string;
  datasourceId: string;
  name: string;
  status: string;
  currentRevisionId?: null | string;
  revisionNo?: null | number;
  definitionHash?: null | string;
  definition?: Record<string, any>;
  creator?: null | string;
  updater?: null | string;
  createTime: number;
  updateTime: number;
}

export interface SemanticValidationResult {
  valid: boolean;
  errors: string[];
}

export interface QueryReviewDTO {
  id: string;
  datasourceId: string;
  status: string;
  risk: string;
  riskReasons: string[];
  sqlTemplate: string;
  sqlHash: string;
  approvedHash: string;
  requesterId?: null | string;
  approverId?: null | string;
  semanticRevisionId?: null | string;
  decisionNote?: null | string;
  policyVersion?: null | string;
  expiry?: null | number;
  bindParamSummary?: Record<string, any>;
  createTime: number;
  updateTime: number;
}

export interface QueryPrepareInput {
  sql?: string;
  question?: string;
  tableNames?: string[];
  modelId?: string;
  semanticModelId?: string;
  bindParams?: Record<string, any>;
  reviewRequired?: boolean;
  idempotencyScope?: string;
}

export interface QueryExecutionResult {
  executionId: string;
  status: string;
  reused: boolean;
  result?: {
    columns: string[];
    rows: Record<string, any>[];
    rowCount: number;
    truncated: boolean;
  };
}

// -- semantic models ------------------------------------------------------------------

export function listSemanticModels(datasourceId: string) {
  return requestClient.get<SemanticModelDTO[]>(
    `${datasourcePath}/${datasourceId}/semantic-models`,
  );
}

export function createSemanticModel(
  datasourceId: string,
  payload: { name: string; definition: Record<string, any> },
) {
  return requestClient.post<SemanticModelDTO>(
    `${datasourcePath}/${datasourceId}/semantic-models`,
    payload,
  );
}

export function addSemanticModelRevision(
  datasourceId: string,
  modelId: string,
  payload: { name?: string; definition: Record<string, any> },
) {
  return requestClient.put<SemanticModelDTO>(
    `${datasourcePath}/${datasourceId}/semantic-models/${modelId}`,
    payload,
  );
}

export function validateSemanticModel(
  datasourceId: string,
  modelId: string,
  definition?: Record<string, any>,
) {
  return requestClient.post<SemanticValidationResult>(
    `${datasourcePath}/${datasourceId}/semantic-models/${modelId}/validate`,
    { definition },
  );
}

// -- query review ---------------------------------------------------------------------

export function prepareQuery(datasourceId: string, payload: QueryPrepareInput) {
  return requestClient.post<QueryReviewDTO>(
    `${datasourcePath}/${datasourceId}/query/prepare`,
    payload,
  );
}

export function listQueryReviews(status?: string) {
  return requestClient.get<QueryReviewDTO[]>(reviewsPath, {
    params: { status },
  });
}

export function getQueryReview(id: string) {
  return requestClient.get<QueryReviewDTO>(`${reviewsPath}/${id}`);
}

export function approveQueryReview(
  id: string,
  payload: { approvedHash: string; decisionNote?: string },
) {
  return requestClient.post<QueryReviewDTO>(
    `${reviewsPath}/${id}/approve`,
    payload,
  );
}

export function rejectQueryReview(id: string, decisionNote?: string) {
  return requestClient.post<QueryReviewDTO>(`${reviewsPath}/${id}/reject`, {
    decisionNote,
  });
}

export function executeQueryReview(id: string, idempotencyKey: string) {
  return requestClient.post<QueryExecutionResult>(
    `${reviewsPath}/${id}/execute`,
    { idempotencyKey },
  );
}