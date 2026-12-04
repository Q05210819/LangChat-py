<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { ContentCheckDTO } from '#/api/aigc/governance';

import { computed, h, onMounted, reactive, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { RefreshCcw } from '@vben/icons';
import { $t } from '@vben/locales';

import { NButton, NDataTable, NForm, NFormItem, NInput, NModal, NSelect, NTag } from 'naive-ui';

import { message } from '#/adapter/naive';
import {
  decideContentReview,
  listContentReviews,
} from '#/api/aigc/governance';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const items = ref<ContentCheckDTO[]>([]);
const statusFilter = ref('PENDING_REVIEW');
const categoryFilter = ref<null | string>(null);

const showReject = ref(false);
const rejectingId = ref<null | string>(null);
const rejectForm = reactive({ note: '' });

const STATUS_OPTIONS = ['PENDING_REVIEW', 'APPROVED', 'REJECTED', 'BLOCKED', 'PASS'].map(
  (value) => ({
    label: $t(`governance.contentReviews.status.${value}`),
    value,
  }),
);

function statusTag(status: string) {
  const type =
    status === 'APPROVED' || status === 'PASS'
      ? 'success'
      : status === 'REJECTED' || status === 'BLOCKED'
        ? 'error'
        : 'warning';
  return h(
    NTag,
    { bordered: false, size: 'small', type },
    { default: () => $t(`governance.contentReviews.status.${status}`) },
  );
}

const columns = computed<DataTableColumns<ContentCheckDTO>>(() => [
  {
    key: 'createTime',
    title: $t('governance.contentReviews.columns.createdAt'),
    width: 130,
    render: (row) => formatRelativeTime(row.createTime),
  },
  { key: 'category', title: $t('governance.contentReviews.columns.category'), width: 120 },
  { key: 'direction', title: $t('governance.contentReviews.columns.direction'), width: 110 },
  { key: 'provider', title: $t('governance.contentReviews.columns.provider'), width: 120 },
  {
    key: 'score',
    title: $t('governance.contentReviews.columns.score'),
    width: 100,
    render: (row) => (row.calibratedScore ?? row.rawScore ?? '-').toString(),
  },
  { key: 'action', title: $t('governance.contentReviews.columns.action'), width: 100 },
  {
    key: 'status',
    title: $t('governance.contentReviews.columns.status'),
    width: 120,
    render: (row) => statusTag(row.status),
  },
  {
    key: 'redactedExcerpt',
    title: $t('governance.contentReviews.columns.excerpt'),
    ellipsis: { tooltip: true },
    minWidth: 220,
    render: (row) => row.redactedExcerpt || '-',
  },
  {
    key: 'actions',
    title: $t('governance.common.actions'),
    align: 'right',
    width: 170,
    render: (row) =>
      row.status === 'PENDING_REVIEW'
        ? h('div', { class: 'flex items-center justify-end gap-1' }, [
            h(
              NButton,
              { size: 'tiny', type: 'primary', secondary: true, onClick: () => onApprove(row) },
              { default: () => $t('governance.contentReviews.approve') },
            ),
            h(
              NButton,
              { size: 'tiny', type: 'error', secondary: true, onClick: () => openReject(row) },
              { default: () => $t('governance.contentReviews.reject') },
            ),
          ])
        : h('span', { class: 'text-xs text-muted-foreground' }, row.reviewedBy || '-'),
  },
]);

async function loadList() {
  loading.value = true;
  try {
    items.value = await listContentReviews({
      category: categoryFilter.value ?? undefined,
      status: statusFilter.value || undefined,
    });
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    loading.value = false;
  }
}

async function onApprove(row: ContentCheckDTO) {
  try {
    await decideContentReview(row.id, { decision: 'APPROVE' });
    message.success($t('governance.contentReviews.messages.approved'));
    await loadList();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

function openReject(row: ContentCheckDTO) {
  rejectingId.value = row.id;
  rejectForm.note = '';
  showReject.value = true;
}

async function submitReject() {
  if (!rejectingId.value) {
    return;
  }
  try {
    await decideContentReview(rejectingId.value, {
      decision: 'REJECT',
      note: rejectForm.note.trim() || undefined,
    });
    showReject.value = false;
    message.success($t('governance.contentReviews.messages.rejected'));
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
            {{ $t('governance.contentReviews.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('governance.contentReviews.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NSelect
            v-model:value="statusFilter"
            class="w-40"
            :options="STATUS_OPTIONS"
            @update:value="loadList"
          />
          <NInput
            v-model:value="categoryFilter"
            class="w-40"
            clearable
            :placeholder="$t('governance.contentReviews.columns.category')"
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
          :row-key="(row: ContentCheckDTO) => row.id"
          :scroll-x="1200"
          size="small"
        />
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showReject"
    preset="card"
    class="w-[520px] max-w-[92vw]"
    :title="$t('governance.contentReviews.rejectTitle')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('governance.contentReviews.note')">
        <NInput
          v-model:value="rejectForm.note"
          type="textarea"
          :autosize="{ minRows: 3, maxRows: 6 }"
        />
      </NFormItem>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showReject = false">{{ $t('common.actions.cancel') }}</NButton>
        <NButton size="small" type="error" @click="submitReject">
          {{ $t('governance.contentReviews.reject') }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>
