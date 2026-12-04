import type { AgentChatStreamEvent } from './chat';

import { $t } from '@vben/locales';

import {
  getRequestClientAuthHeaders,
  requestClient,
  resolveRequestClientUrl,
} from '#/api/request';

import { consumeSse, parseChatStreamBlock } from './chat';

export interface DataAnalysisTableItem {
  columnCount: number;
  comment?: string;
  name: string;
  sourceName: string;
}

export interface DataAnalysisCatalogItem {
  datasourceId: string;
  datasourceName: string;
  dbType: string;
  tables: DataAnalysisTableItem[];
}

export interface DataAnalysisRequest {
  conversationId?: string;
  datasourceId: string;
  modelId?: string;
  question: string;
  tableNames: string[];
}

export function listDataAnalysisCatalog() {
  return requestClient.get<DataAnalysisCatalogItem[]>(
    '/v1/core/data-analysis/catalog',
  );
}

export async function streamDataAnalysis(
  payload: DataAnalysisRequest,
  onEvent: (event: AgentChatStreamEvent) => void,
  signal?: AbortSignal,
) {
  const response = await fetch(
    resolveRequestClientUrl('/v1/core/data-analysis/chat/stream'),
    {
      body: JSON.stringify(payload),
      headers: {
        ...getRequestClientAuthHeaders(),
        'Content-Type': 'application/json',
      },
      method: 'POST',
      signal,
    },
  );
  if (!response.ok) {
    throw new Error(
      (await response.text()) || $t('dataAnalysis.messages.apiRequestFailed'),
    );
  }
  if (!response.body) {
    throw new Error($t('dataAnalysis.messages.apiStreamEmpty'));
  }
  await consumeSse(response, (block) => {
    const event = parseChatStreamBlock(block);
    if (event) {
      onEvent(event);
    }
  });
}
