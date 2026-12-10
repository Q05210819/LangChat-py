<script lang="ts" setup>
import type { BillingApi } from '#/api';

import { computed, onMounted, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { $t } from '@vben/locales';

import { NAlert, NButton, NEmpty, NProgress, NSpin, NTag } from 'naive-ui';

import { getBillingSubscriptionApi, getBillingUsageApi } from '#/api';

type TagType = 'default' | 'error' | 'info' | 'primary' | 'success' | 'warning';
type ProgressStatus = 'default' | 'error' | 'info' | 'success' | 'warning';

const STATUS_TAG: Record<string, TagType> = {
  ACTIVE: 'success',
  CANCELED: 'default',
  INCOMPLETE: 'warning',
  NONE: 'default',
  PAST_DUE: 'warning',
  SUSPENDED: 'error',
  TRIALING: 'info',
};

const STATUS_PROGRESS: Record<string, ProgressStatus> = {
  ACTIVE: 'success',
  CANCELED: 'default',
  INCOMPLETE: 'warning',
  NONE: 'default',
  PAST_DUE: 'warning',
  SUSPENDED: 'error',
  TRIALING: 'info',
};

const loading = ref(false);
const error = ref(false);
const subscription = ref<BillingApi.BillingSubscription | null>(null);
const usage = ref<BillingApi.BillingUsage | null>(null);

const status = computed(() => subscription.value?.status ?? 'NONE');
const statusTag = computed<TagType>(() => STATUS_TAG[status.value] ?? 'default');
const isSuspended = computed(() => status.value === 'SUSPENDED');
const isPastDue = computed(() => status.value === 'PAST_DUE');
const usageItems = computed(() => usage.value?.items ?? []);

function statusLabel(value: string): string {
  const key = `billing.statuses.${value}`;
  return $t(key);
}

function windowLabel(value: string): string {
  return $t(`billing.windows.${value}`);
}

function formatDate(ms: null | number | undefined): string {
  if (!ms) {
    return $t('billing.notAvailable');
  }
  return new Date(ms).toLocaleString();
}

function formatNumber(value: number): string {
  return new Intl.NumberFormat().format(value);
}

function formatLimit(item: BillingApi.BillingUsageItem): string {
  if (item.limit < 0) {
    return $t('billing.unlimited');
  }
  return formatNumber(item.limit);
}

function percent(item: BillingApi.BillingUsageItem): number {
  if (item.limit <= 0) {
    return 0;
  }
  return Math.min(100, Math.round((item.used / item.limit) * 100));
}

function progressStatus(item: BillingApi.BillingUsageItem): ProgressStatus {
  if (item.limit > 0 && item.used >= item.limit) {
    return 'error';
  }
  return STATUS_PROGRESS[status.value] ?? 'default';
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = false;
  try {
    const [subscriptionData, usageData] = await Promise.all([
      getBillingSubscriptionApi(),
      getBillingUsageApi(),
    ]);
    subscription.value = subscriptionData;
    usage.value = usageData;
  } catch {
    error.value = true;
  } finally {
    loading.value = false;
  }
}

onMounted(load);
</script>

<template>
  <Page>
    <NSpin :show="loading">
      <div class="flex flex-col gap-4">
        <div>
          <h2 class="text-lg font-semibold">{{ $t('billing.title') }}</h2>
          <p class="mt-1 text-sm text-muted-foreground">
            {{ $t('billing.subtitle') }}
          </p>
        </div>

        <NAlert v-if="error" type="error" :title="$t('billing.loadError')">
          <NButton size="small" @click="load">{{ $t('billing.retry') }}</NButton>
        </NAlert>

        <NAlert
          v-if="isSuspended"
          type="error"
          :title="$t('billing.suspended.title')"
        >
          {{ $t('billing.suspended.description') }}
        </NAlert>

        <NAlert
          v-else-if="isPastDue"
          type="warning"
          :title="$t('billing.pastDue.title')"
        >
          {{ $t('billing.pastDue.description') }}
        </NAlert>

        <section class="rounded-xl border border-border bg-card px-5 py-5">
          <div class="flex items-start justify-between gap-4">
            <div class="min-w-0">
              <p class="text-xs uppercase tracking-wide text-muted-foreground">
                {{ $t('billing.plan') }}
              </p>
              <p class="mt-1 truncate text-2xl font-semibold">
                {{ subscription?.plan?.name ?? $t('billing.statuses.NONE') }}
              </p>
              <p
                v-if="subscription?.plan?.code"
                class="mt-0.5 text-xs text-muted-foreground"
              >
                {{ subscription.plan.code }}
              </p>
            </div>
            <NTag :type="statusTag" round size="large">
              {{ statusLabel(status) }}
            </NTag>
          </div>

          <dl class="mt-5 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <div>
              <dt class="text-xs text-muted-foreground">
                {{ $t('billing.status') }}
              </dt>
              <dd class="mt-1 text-sm">{{ statusLabel(status) }}</dd>
            </div>
            <div>
              <dt class="text-xs text-muted-foreground">
                {{ $t('billing.currentPeriod') }}
              </dt>
              <dd class="mt-1 text-sm">
                {{ formatDate(subscription?.currentPeriodStart) }} —
                {{ formatDate(subscription?.currentPeriodEnd) }}
              </dd>
            </div>
            <div v-if="subscription?.trialEndsAt">
              <dt class="text-xs text-muted-foreground">
                {{ $t('billing.trialEndsAt') }}
              </dt>
              <dd class="mt-1 text-sm">
                {{ formatDate(subscription.trialEndsAt) }}
              </dd>
            </div>
            <div>
              <dt class="text-xs text-muted-foreground">
                {{ $t('billing.cancelAtPeriodEnd') }}
              </dt>
              <dd class="mt-1 text-sm">
                {{
                  subscription?.cancelAtPeriodEnd
                    ? $t('billing.yes')
                    : $t('billing.no')
                }}
              </dd>
            </div>
            <div>
              <dt class="text-xs text-muted-foreground">
                {{ $t('billing.seats') }}
              </dt>
              <dd class="mt-1 text-sm">
                {{ formatNumber(subscription?.seats ?? 0) }}
              </dd>
            </div>
          </dl>
        </section>

        <section class="rounded-xl border border-border bg-card px-5 py-5">
          <div class="flex items-center justify-between">
            <h3 class="text-base font-semibold">
              {{ $t('billing.usage.title') }}
            </h3>
            <span class="text-xs text-muted-foreground">
              {{ formatDate(usage?.periodStart) }} —
              {{ formatDate(usage?.periodEnd) }}
            </span>
          </div>

          <NEmpty
            v-if="usageItems.length === 0"
            class="py-8"
            :description="$t('billing.usage.empty')"
          />

          <ul v-else class="mt-4 flex flex-col gap-4">
            <li v-for="item in usageItems" :key="item.metric">
              <div class="flex items-center justify-between text-sm">
                <span class="font-medium">{{ item.label }}</span>
                <span class="text-muted-foreground">
                  {{ formatNumber(item.used) }} /
                  {{ formatLimit(item) }}
                  <span class="ml-2 rounded bg-muted px-1.5 py-0.5 text-xs">
                    {{ windowLabel(item.window) }}
                  </span>
                </span>
              </div>
              <NProgress
                class="mt-1.5"
                type="line"
                :percentage="percent(item)"
                :status="progressStatus(item)"
                :show-indicator="false"
                :height="8"
              />
            </li>
          </ul>
        </section>
      </div>
    </NSpin>
  </Page>
</template>
