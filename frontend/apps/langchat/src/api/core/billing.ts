import { requestClient } from '#/api/request';

/**
 * 账单与订阅生命周期（SaaS Wave 4-E）。
 *
 * 后端只提供只读的租户接口：套餐变更与扣费通过支付供应商或运维 CLI 完成，
 * 租户侧仅能查看当前订阅与本期用量。SUSPENDED 状态仍可读取本页数据。
 */
export namespace BillingApi {
  /** 当前套餐信息 */
  export interface BillingPlan {
    code: string;
    features?: Record<string, unknown>;
    name: string;
  }

  /** 订阅概览 */
  export interface BillingSubscription {
    cancelAtPeriodEnd: boolean;
    currency: string;
    currentPeriodEnd: null | number;
    currentPeriodStart: null | number;
    /** 脱敏后的供应商引用，仅保留末 4 位 */
    externalRef: null | string;
    plan: BillingPlan | null;
    provider: null | string;
    seats: number;
    /** NONE / TRIALING / ACTIVE / PAST_DUE / SUSPENDED / CANCELED / INCOMPLETE */
    status: string;
    trialEndsAt: null | number;
  }

  /** 单项配额用量 */
  export interface BillingUsageItem {
    label: string;
    limit: number;
    metric: string;
    overagePolicy: string;
    used: number;
    window: string;
  }

  /** 本期用量 */
  export interface BillingUsage {
    currency: string;
    items: BillingUsageItem[];
    periodEnd: null | number;
    periodStart: null | number;
  }
}

/**
 * 获取当前组织的订阅信息
 */
export async function getBillingSubscriptionApi() {
  return requestClient.get<BillingApi.BillingSubscription>(
    '/v1/billing/subscription',
  );
}

/**
 * 获取当前组织本期的配额用量
 */
export async function getBillingUsageApi() {
  return requestClient.get<BillingApi.BillingUsage>('/v1/billing/usage');
}
