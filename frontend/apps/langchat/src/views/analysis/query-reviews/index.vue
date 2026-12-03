<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { QueryReviewDTO } from '#/api/aigc/analysis';

import { computed, h, onMounted, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { RefreshCcw } from '@vben/icons';
import { $t } from '@vben/locales';

import { NButton, NDataTable, NSelect, NTag } from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  approveQueryReview,
  executeQueryReview,
  listQueryReviews,
  rejectQueryReview,
} from '#/api/aigc/analysis';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const items = ref<QueryReviewDTO[]>([]);
const statusFilter = ref<null | string>(null);

const STATUS_OPTIONS = computed(() =>
  ['PENDING', 'APPROVED', 'REJECTED', 'EXPIRED', 'EXECUTED'].map((value) => ({
    label: $t(`analysis.reviews.status.${value.toLowerCase()}`),
    value,
  })),
);

function statusTag(status: string) {
  const type =
    status === 'APPROVED'
      ? 'success'
      : status === 'REJECTED'
        ? 'error'
        : status === 'PENDING'
          ? 'warning'
          : 'default';
  return h(
    NTag,
    { bordered: false, size: 'small', type },
    { default: () => $t(`analysis.reviews.status.${status.toLowerCase()}`) },
  );
}

function riskTag(risk: string) {
  const type = risk === 'HIGH' ? 'error' : risk === 'MEDIUM' ? 'warning' : 'default';
  return h(
    NTag,
    { bordered: false, size: 'small', type },
    { default: () => risk },
  );
}

const columns = computed<DataTableColumns<QueryReviewDTO>>(() => [
  {
    key: 'sqlTemplate',
    title: $t('analysis.reviews.columns.sql'),
    ellipsis: { tooltip: true },
    minWidth: 280,
    render: (row) =>
      h(
        'code',
        { class: 'text-xs text-foreground' },
        row.sqlTemplate || row.sqlHash,
      ),
  },
  {
    key: 'risk',
    title: $t('analysis.reviews.columns.risk'),
    render: (row) => riskTag(row.risk),
    width: 110,
  },
  {
    key: 'riskReasons',
    title: $t('analysis.reviews.columns.riskReasons'),
    ellipsis: { tooltip: true },
    minWidth: 180,
    render: (row) => (row.riskReasons ?? []).join('; ') || '-',
  },
  {
    key: 'status',
    title: $t('analysis.reviews.columns.status'),
    render: (row) => statusTag(row.status),
    width: 120,
  },
  {
    key: 'createTime',
    title: $t('analysis.reviews.columns.createdAt'),
    render: (row) => formatRelativeTime(row.createTime),
    width: 130,
  },
  {
    key: 'actions',
    title: $t('analysis.reviews.columns.actions'),
    align: 'right',
    width: 230,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        row.status === 'PENDING'
          ? h(
              NButton,
              {
                size: 'tiny',
                type: 'primary',
                secondary: true,
                onClick: () => onApprove(row),
              },
              { default: () => $t('analysis.reviews.approve') },
            )
          : null,
        row.status === 'PENDING'
          ? h(
              NButton,
              {
                size: 'tiny',
                type: 'error',
                secondary: true,
                onClick: () => onReject(row),
              },
              { default: () => $t('analysis.reviews.reject') },
            )
          : null,
        row.status === 'APPROVED'
          ? h(
              NButton,
              {
                size: 'tiny',
                type: 'info',
                secondary: true,
                onClick: () => onExecute(row),
              },
              { default: () => $t('analysis.reviews.execute') },
            )
          : null,
      ]),
  },
]);

async function loadList() {
  loading.value = true;
  try {
    items.value = await listQueryReviews(statusFilter.value ?? undefined);
  } finally {
    loading.value = false;
  }
}

async function onApprove(row: QueryReviewDTO) {
  try {
    await approveQueryReview(row.id, { approvedHash: row.sqlHash });
    message.success($t('analysis.reviews.messages.approved'));
    await loadList();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

function onReject(row: QueryReviewDTO) {
  dialog.warning({
    title: $t('analysis.reviews.rejectTitle'),
    content: $t('analysis.reviews.rejectConfirm'),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      await rejectQueryReview(row.id);
      message.success($t('analysis.reviews.messages.rejected'));
      await loadList();
    },
  });
}

async function onExecute(row: QueryReviewDTO) {
  try {
    const result = await executeQueryReview(
      row.id,
      globalThis.crypto?.randomUUID?.() ?? `${Date.now()}`,
    );
    message.success(
      $t('analysis.reviews.messages.executed', {
        count: result.result?.rowCount ?? 0,
        status: result.status,
      }),
    );
    await loadList();
  } catch {
    // 全局请求拦截器已提示错误。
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
            {{ $t('analysis.reviews.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('analysis.reviews.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NSelect
            v-model:value="statusFilter"
            class="w-44"
            clearable
            :options="STATUS_OPTIONS"
            :placeholder="$t('analysis.reviews.columns.status')"
            @update:value="loadList"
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
          :row-key="(row: QueryReviewDTO) => row.id"
          :scroll-x="1100"
          size="small"
        />
      </div>
    </div>
  </Page>
</template>