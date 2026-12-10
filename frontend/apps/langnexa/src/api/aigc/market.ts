import type { AigcAgent } from './agent';

import { requestClient } from '#/api/request';

export type MarketAppType = 'AGENTIC' | 'CHAT' | 'WORKFLOW';

export interface MarketAgentQuery {
  appType?: MarketAppType;
}

/**
 * 市场仅返回已发布且当前用户可见的应用；appType 省略时返回全部类型。
 */
export function listMarketAgents(params?: MarketAgentQuery) {
  return requestClient.get<AigcAgent[]>('/v1/market/agents', { params });
}

export interface AgentUsageDTO {
  id: string;
  name: string;
  callCount: number;
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
  errorCount: number;
  lastCallTime?: number;
}

export interface AgentStats {
  agentId: string;
  windowDays: number;
  callCount: number;
  totalTokens: number;
  errorCount: number;
  apiKeys: AgentUsageDTO[];
}

export function getAgentStats(agentId: string, windowDays?: number) {
  return requestClient.get<AgentStats>(`/v1/market/agents/${agentId}/stats`, {
    params: windowDays ? { windowDays } : undefined,
  });
}
