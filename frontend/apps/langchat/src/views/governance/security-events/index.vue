<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { SecurityEventDTO } from '#/api/aigc/governance';

import { computed, h, onMounted, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { RefreshCcw } from '@vben/icons';
import { $t } from '@vben/locales';

import { NButton, NDataTable, NInput, NTag } from 'naive-ui';

import { listSecurityEvents } from '#/api/aigc/governance';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const items = ref<SecurityEventDTO[]>([]);
const actionFilter = ref('');
const runIdFilter = ref('');
const requestIdFilter = ref('');

function decisionTag(decision: string) {
  const type =
    decision === 'ALLOW' ? 'success' : decision === 'DENY' ? 'error' : 'warning';
  return h(
    NTag,
    { bordered: false, size: 'small', type },
    { default: () => decision },
  );
}

const columns = computed<DataTableColumns<SecurityEventDTO>>(() => [
  {
    key: 'createTime',
    title: $t('governance.securityEvents.columns.createdAt'),
    width: 130,
    render: (row) => formatRelativeTime(row.createTime),
  },
  {
    key: 'actor',
    title: $t('governance.securityEvents.columns.actor'),
    width: 140,
    render: (row) => row.actor || '-',
  },
  { key: 'action', title: $t('governance.securityEvents.columns.action'), minWidth: 180 },
  {
    key: 'decision',
    title: $t('governance.securityEvents.columns.decision'),
    width: 110,
    render: (row) => decisionTag(row.decision),
  },
  {
    key: 'resource',
    title: $t('governance.securityEvents.columns.resource'),
    minWidth: 180,
    ellipsis: { tooltip: true },
    render: (row) =>
      row.resourceKind ? `${row.resourceKind}${row.resourceId ? ` / ${row.resourceId}` : ''}` : '-',
  },
  {
    key: 'requestId',
    title: $t('governance.securityEvents.columns.requestId'),
    width: 180,
    ellipsis: { tooltip: true },
    render: (row) => row.requestId || '-',
  },
  {
    key: 'runId',
    title: $t('governance.securityEvents.columns.runId'),
    width: 180,
    ellipsis: { tooltip: true },
    render: (row) => row.runId || '-',
  },
]);

async function loadList() {
  loading.value = true;
  try {
    items.value = await listSecurityEvents({
      action: actionFilter.value.trim() || undefined,
      requestId: requestIdFilter.value.trim() || undefined,
      runId: runIdFilter.value.trim() || undefined,
    });
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    loading.value = false;
  }
}

onMounted(() => {
  void loadList();
});
</script>

<template>
  <Page>
    <div class="flex w-full flex-col gap-4">
      <div
        class="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 lg:flex-row lg:items-center lg:justify-between"
      >
        <div>
          <div class="text-lg font-semibold text-foreground">
            {{ $t('governance.securityEvents.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('governance.securityEvents.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NInput
            v-model:value="actionFilter"
            class="w-40"
            clearable
            :placeholder="$t('governance.securityEvents.columns.action')"
            @keyup.enter="loadList"
          />
          <NInput
            v-model:value="runIdFilter"
            class="w-40"
            clearable
            :placeholder="$t('governance.securityEvents.columns.runId')"
            @keyup.enter="loadList"
          />
          <NInput
            v-model:value="requestIdFilter"
            class="w-40"
            clearable
            :placeholder="$t('governance.securityEvents.columns.requestId')"
            @keyup.enter="loadList"
          />
          <NButton size="small" :loading="loading" @click="loadList">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
        </div>
      </div>

      <div class="rounded-xl border border-border bg-card p-4">
        <NDataTable
          :columns="columns"
          :data="items"
          :loading="loading"
          :row-key="(row: SecurityEventDTO) => row.id"
          :scroll-x="1200"
          size="small"
        />
      </div>
    </div>
  </Page>
</template>
