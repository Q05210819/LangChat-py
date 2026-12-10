import type { BaseEntity } from './_shared';

import { createCrudApi } from './_shared';

/**
 * 智能体实体。
 */
export interface AigcAgent extends BaseEntity {
  agentName?: string;
  avatar?: string;
  /** CHAT 对话应用；WORKFLOW/AGENTIC 需要工作流版本（M1 暂不支持创建）。 */
  appType?: 'AGENTIC' | 'CHAT' | 'WORKFLOW';
  workflowRevisionId?: string;
  defaultSuggestions?: string;
  description?: string;
  enableAutoSuggestion?: boolean;
  icon?: string;
  knowledgeIds?: string;
  mcpIds?: string;
  metaJson?: string;
  modelConfigJson?: string;
  reasoningModelId?: string;
  skillIds?: string;
  status?: string;
  systemPrompt?: string;
  tags?: string;
  /** PRIVATE 仅创建者可见；ORG 组织内共享。 */
  visibility?: 'ORG' | 'PRIVATE';
  welcomeMessage?: string;
}

export const agentApi = createCrudApi<AigcAgent>('/v1/aigc/agents');
