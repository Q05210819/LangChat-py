import { requestClient } from '#/api/request';

const basePath = '/v1/aigc';

export interface CostAlertDTO {
  id: string;
  organizationId: string;
  departmentId?: null | string;
  name: string;
  metric: string;
  threshold: number;
  windowKind: string;
  recipientUserIds: string[];
  enabled: boolean;
  creator?: null | string;
  createTime: number;
}

export interface CostAlertInput {
  departmentId?: string;
  name: string;
  metric: string;
  threshold: number;
  windowKind: string;
  recipientUserIds?: string[];
  enabled?: boolean;
}

export interface NotificationDTO {
  id: string;
  category: string;
  title: string;
  redactedBody: string;
  resourceKind?: null | string;
  resourceId?: null | string;
  readAt?: null | number;
  createTime: number;
  expiresAt?: null | number;
}

export interface NotificationListDTO {
  items: NotificationDTO[];
  nextCursor?: null | string;
}

export interface ContentCheckDTO {
  id: string;
  runId?: null | string;
  messageId?: null | string;
  policyId?: null | string;
  policyVersion?: null | number;
  direction: string;
  category: string;
  provider: string;
  rawScore?: null | number;
  calibratedScore?: null | number;
  action: string;
  status: string;
  contentHash: string;
  redactedExcerpt?: null | string;
  reviewedBy?: null | string;
  reviewedAt?: null | number;
  createTime: number;
}

export interface SecurityEventDTO {
  id: string;
  organizationId: string;
  departmentId?: null | string;
  actor?: null | string;
  resourceKind?: null | string;
  resourceId?: null | string;
  action: string;
  decision: string;
  requestId?: null | string;
  runId?: null | string;
  policyVersion?: null | string;
  metadata?: Record<string, any>;
  createTime: number;
}

export interface NotificationQuery {
  after?: string;
  limit?: number;
  unreadOnly?: boolean;
}

// -- cost alerts ----------------------------------------------------------------------

export function listCostAlerts() {
  return requestClient.get<CostAlertDTO[]>(`${basePath}/cost-alerts`);
}

export function createCostAlert(payload: CostAlertInput) {
  return requestClient.post<CostAlertDTO>(
    `${basePath}/cost-alerts`,
    payload,
  );
}

export function updateCostAlert(id: string, payload: CostAlertInput) {
  return requestClient.put<CostAlertDTO>(
    `${basePath}/cost-alerts/${id}`,
    payload,
  );
}

export function deleteCostAlert(id: string) {
  return requestClient.delete<boolean>(`${basePath}/cost-alerts/${id}`);
}

// -- notifications --------------------------------------------------------------------

export function listNotifications(params?: NotificationQuery) {
  return requestClient.get<NotificationListDTO>(
    `${basePath}/notifications`,
    { params },
  );
}

export function markNotificationRead(id: string) {
  return requestClient.post<NotificationDTO>(
    `${basePath}/notifications/${id}/read`,
    {},
  );
}

// -- content reviews ------------------------------------------------------------------

export function listContentReviews(params?: {
  category?: string;
  limit?: number;
  status?: string;
}) {
  return requestClient.get<ContentCheckDTO[]>(
    `${basePath}/content-reviews`,
    { params },
  );
}

export function decideContentReview(
  checkId: string,
  payload: { decision: string; note?: string },
) {
  return requestClient.post<ContentCheckDTO>(
    `${basePath}/content-reviews/${checkId}/decision`,
    payload,
  );
}

// -- security events ------------------------------------------------------------------

export function listSecurityEvents(params?: {
  action?: string;
  limit?: number;
  requestId?: string;
  runId?: string;
}) {
  return requestClient.get<SecurityEventDTO[]>(
    `${basePath}/security-events`,
    { params },
  );
}