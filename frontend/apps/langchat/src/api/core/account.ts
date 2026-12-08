import {
  getRequestClientAuthHeaders,
  requestClient,
  resolveRequestClientUrl,
} from '#/api/request';

export namespace AccountApi {
  export type DataSubjectRequestType = 'erase' | 'export';
  export type DataSubjectRequestStatus =
    | 'completed'
    | 'in_progress'
    | 'pending'
    | 'rejected';

  export interface DataSubjectRequestState {
    completedAt?: null | number;
    downloadAvailable: boolean;
    downloadToken?: string;
    expiresAt?: null | number;
    note?: null | string;
    organizationId: string;
    requestId: string;
    requestedAt: number;
    status: DataSubjectRequestStatus;
    type: DataSubjectRequestType;
  }

  export interface DownloadResult {
    blob: Blob;
    filename: string;
  }
}

/**
 * 提交一次数据主体请求（导出 / 删除）。
 */
export async function submitAccountRequestApi(data: {
  note?: string;
  type: AccountApi.DataSubjectRequestType;
}) {
  return requestClient.post<AccountApi.DataSubjectRequestState>(
    '/v1/account/requests',
    data,
  );
}

/**
 * 处理数据主体请求。导出请求会一次性返回下载令牌。
 */
export async function processAccountRequestApi(requestId: string) {
  return requestClient.post<AccountApi.DataSubjectRequestState>(
    `/v1/account/requests/${requestId}/process`,
  );
}

/**
 * 查询数据主体请求状态。
 */
export async function getAccountRequestApi(requestId: string) {
  return requestClient.get<AccountApi.DataSubjectRequestState>(
    `/v1/account/requests/${requestId}`,
  );
}

/**
 * 用一次性令牌下载账户导出数据（NDJSON）。
 *
 * 走原生 fetch 而不是 requestClient：响应体是文件流，不能经过平台响应拦截器。
 */
export async function downloadAccountExportApi(
  requestId: string,
  token: string,
): Promise<AccountApi.DownloadResult> {
  const url = `${resolveRequestClientUrl(
    `/v1/account/requests/${requestId}/download`,
  )}?token=${encodeURIComponent(token)}`;
  const response = await fetch(url, {
    headers: {
      ...getRequestClientAuthHeaders(),
      Accept: 'application/x-ndjson',
    },
  });
  if (!response.ok) {
    let code = '';
    let text = '';
    try {
      const body = (await response.json()) as {
        code?: string;
        message?: string;
      };
      code = body.code ?? '';
      text = body.message ?? '';
    } catch {
      // Non-JSON failures keep the status text below.
    }
    const error = new Error(text || `导出下载失败 (${response.status})`);
    Object.assign(error, { code, status: response.status });
    throw error;
  }
  return {
    blob: await response.blob(),
    filename: `langchat-account-export-${requestId}.ndjson`,
  };
}

/**
 * 从请求客户端的错误中取出平台错误码。
 */
export function accountErrorCode(error: unknown): string {
  const response = (
    error as undefined | { response?: { data?: { code?: string } } }
  )?.response;
  return response?.data?.code ?? (error as { code?: string })?.code ?? '';
}

/**
 * 从请求客户端的错误中取出平台错误消息。
 */
export function accountErrorMessage(error: unknown): string {
  const response = (
    error as undefined | { response?: { data?: { message?: string } } }
  )?.response;
  return (
    response?.data?.message ??
    (error as { message?: string })?.message ??
    ''
  );
}