<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { AigcDocs, KnowledgeIndexStatusResult } from '#/api/aigc/docs';
import type { AigcKnowledge } from '#/api/aigc/knowledge';

import { computed, h, onMounted, onUnmounted, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { RefreshCcw, Upload } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDataTable,
  NEmpty,
  NSelect,
  NTag,
} from 'naive-ui';

import { message } from '#/adapter/naive';
import { docsApi, getKnowledgeIndexStatusApi, indexKnowledgeApi } from '#/api/aigc/docs';
import { knowledgeApi, reparseDoc } from '#/api/aigc/knowledge';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const statusLoading = ref(false);
const indexing = ref(false);
const knowledges = ref<AigcKnowledge[]>([]);
const selectedId = ref<null | string>(null);
const status = ref<KnowledgeIndexStatusResult | null>(null);
const docs = ref<AigcDocs[]>([]);

let pollTimer: null | ReturnType<typeof setInterval> = null;

const knowledgeOptions = computed(() =>
  knowledges.value
    .filter((item) => item.id)
    .map((item) => ({ label: item.name || item.id!, value: item.id! })),
);

function formatSize(size?: number) {
  if (!size) {
    return '-';
  }
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = size;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

const columns = computed<DataTableColumns<AigcDocs>>(() => [
  {
    key: 'name',
    title: $t('knowledgeProcessing.columns.name'),
    ellipsis: { tooltip: true },
    minWidth: 220,
  },
  {
    key: 'ext',
    title: $t('knowledgeProcessing.columns.ext'),
    width: 90,
  },
  {
    key: 'size',
    title: $t('knowledgeProcessing.columns.size'),
    render: (row) => formatSize(row.size),
    width: 100,
  },
  {
    key: 'embedStatus',
    title: $t('knowledgeProcessing.columns.status'),
    render: (row) =>
      h(
        NTag,
        {
          bordered: false,
          size: 'small',
          type:
            row.embedStatus === 'FAILED'
              ? 'error'
              : row.embedStatus === 'COMPLETED'
                ? 'success'
                : 'default',
        },
        { default: () => row.embedStatus ?? String(row.indexingStatus ?? '-') },
      ),
    width: 120,
  },
  {
    key: 'embedError',
    title: $t('knowledgeProcessing.columns.error'),
    ellipsis: { tooltip: true },
    minWidth: 180,
    render: (row) => row.embedError || '-',
  },
  {
    key: 'updateTime',
    title: $t('knowledgeProcessing.columns.updatedAt'),
    render: (row) => formatRelativeTime(row.updateTime),
    width: 130,
  },
  {
    key: 'actions',
    title: $t('knowledgeProcessing.columns.actions'),
    align: 'right',
    width: 120,
    render: (row) =>
      h(
        NButton,
        {
          size: 'tiny',
          secondary: true,
          onClick: () => onReparse(row),
        },
        { default: () => $t('knowledgeProcessing.reparse') },
      ),
  },
]);

async function loadKnowledges() {
  loading.value = true;
  try {
    knowledges.value = await knowledgeApi.list();
    if (!selectedId.value && knowledges.value.length > 0) {
      selectedId.value = knowledges.value[0]!.id ?? null;
    }
    if (selectedId.value) {
      await loadStatus();
      await loadDocs();
    }
  } finally {
    loading.value = false;
  }
}

async function loadStatus() {
  if (!selectedId.value) {
    return;
  }
  statusLoading.value = true;
  try {
    status.value = await getKnowledgeIndexStatusApi(selectedId.value);
  } finally {
    statusLoading.value = false;
  }
}

async function loadDocs() {
  if (!selectedId.value) {
    docs.value = [];
    return;
  }
  docs.value = await docsApi.list({ knowledgeId: selectedId.value });
}

function selectKnowledge(value: string) {
  selectedId.value = value;
  status.value = null;
  stopPolling();
  void loadStatus();
  void loadDocs();
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function startPolling() {
  stopPolling();
  let attempts = 0;
  pollTimer = setInterval(async () => {
    attempts += 1;
    await loadStatus();
    if (status.value?.finished || attempts >= 90) {
      stopPolling();
      if (status.value?.finished) {
        message.success($t('knowledgeProcessing.messages.indexFinished'));
        await loadDocs();
      }
    }
  }, 2000);
}

async function startIndex() {
  if (!selectedId.value) {
    return;
  }
  indexing.value = true;
  try {
    const result = await indexKnowledgeApi(selectedId.value, {});
    message.success(
      $t('knowledgeProcessing.messages.indexSubmitted', {
        count: result.submittedCount ?? 0,
      }),
    );
    await loadStatus();
    if (!status.value?.finished) {
      startPolling();
    }
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    indexing.value = false;
  }
}

async function onReparse(row: AigcDocs) {
  if (!row.id) {
    return;
  }
  try {
    const result = await reparseDoc(row.id, {}, selectedId.value ?? undefined);
    message.success(
      $t('knowledgeProcessing.messages.reparseSubmitted', {
        jobId: result.jobId,
      }),
    );
    await loadDocs();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

onMounted(() => {
  void loadKnowledges();
});

onUnmounted(() => {
  stopPolling();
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
            {{ $t('knowledgeProcessing.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('knowledgeProcessing.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NSelect
            v-model:value="selectedId"
            class="w-56"
            :options="knowledgeOptions"
            :placeholder="$t('knowledgeProcessing.selectKnowledge')"
            @update:value="selectKnowledge"
          />
          <NButton size="small" :loading="statusLoading" @click="loadStatus">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton
            size="small"
            type="primary"
            :loading="indexing"
            :disabled="!selectedId"
            @click="startIndex"
          >
            <template #icon><Upload class="size-3.5" /></template>
            {{ $t('knowledgeProcessing.startIndex') }}
          </NButton>
        </div>
      </div>

      <div v-if="!selectedId" class="rounded-xl border border-dashed border-border bg-card p-10">
        <NEmpty :description="$t('knowledgeProcessing.selectHint')" />
      </div>

      <template v-else>
        <div class="rounded-xl border border-border bg-card p-4">
          <div class="mb-3 flex items-center justify-between">
            <span class="text-sm font-semibold text-foreground">
              {{ $t('knowledgeProcessing.statusTitle') }}
            </span>
            <NTag
              :bordered="false"
              size="small"
              :type="status?.finished ? 'success' : 'info'"
            >
              {{
                status?.finished
                  ? $t('knowledgeProcessing.finished')
                  : $t('knowledgeProcessing.processing')
              }}
            </NTag>
          </div>
          <div class="mb-2 h-2 w-full overflow-hidden rounded-full bg-muted">
            <div
              class="h-full rounded-full bg-primary transition-all"
              :style="{ width: `${status?.progressPercent ?? 0}%` }"
            ></div>
          </div>
          <div class="grid grid-cols-2 gap-3 text-xs text-muted-foreground sm:grid-cols-5">
            <span>{{ $t('knowledgeProcessing.metrics.total') }}: {{ status?.docsCount ?? 0 }}</span>
            <span>{{ $t('knowledgeProcessing.metrics.completed') }}: {{ status?.completedCount ?? 0 }}</span>
            <span>{{ $t('knowledgeProcessing.metrics.running') }}: {{ status?.runningCount ?? 0 }}</span>
            <span>{{ $t('knowledgeProcessing.metrics.pending') }}: {{ status?.pendingCount ?? 0 }}</span>
            <span class="text-error">{{ $t('knowledgeProcessing.metrics.failed') }}: {{ status?.failedCount ?? 0 }}</span>
          </div>
        </div>

        <div class="rounded-xl border border-border bg-card p-4">
          <div class="mb-3 flex items-center justify-between">
            <span class="text-sm font-semibold text-foreground">
              {{ $t('knowledgeProcessing.docsTitle') }}
            </span>
            <span class="text-xs text-muted-foreground">
              {{ $t('knowledgeProcessing.docCount', { count: docs.length }) }}
            </span>
          </div>
          <NDataTable
            :columns="columns"
            :data="docs"
            :loading="loading"
            :row-key="(row: AigcDocs) => row.id ?? ''"
            :scroll-x="900"
            size="small"
          />
        </div>
      </template>
    </div>
  </Page>
</template>