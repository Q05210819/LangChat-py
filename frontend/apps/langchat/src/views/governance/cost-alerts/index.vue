<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { CostAlertDTO } from '#/api/aigc/governance';

import { computed, h, onMounted, reactive, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { Check, Plus, RefreshCcw } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDataTable,
  NDynamicTags,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSwitch,
  NTag,
} from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  createCostAlert,
  deleteCostAlert,
  listCostAlerts,
  updateCostAlert,
} from '#/api/aigc/governance';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const saving = ref(false);
const items = ref<CostAlertDTO[]>([]);

const showEdit = ref(false);
const editingId = ref<null | string>(null);
const form = reactive({
  enabled: true,
  metric: 'TOKEN',
  name: '',
  recipientUserIds: [] as string[],
  threshold: 0,
  windowKind: 'DAY',
});

const metricOptions = computed(() => [
  { label: $t('governance.costAlerts.metric.TOKEN'), value: 'TOKEN' },
  { label: $t('governance.costAlerts.metric.AMOUNT'), value: 'AMOUNT' },
]);

const windowOptions = computed(() => [
  { label: $t('governance.costAlerts.window.DAY'), value: 'DAY' },
  { label: $t('governance.costAlerts.window.MONTH'), value: 'MONTH' },
  { label: $t('governance.costAlerts.window.TOTAL'), value: 'TOTAL' },
]);

const columns = computed<DataTableColumns<CostAlertDTO>>(() => [
  { key: 'name', title: $t('governance.costAlerts.columns.name'), minWidth: 160 },
  {
    key: 'metric',
    title: $t('governance.costAlerts.columns.metric'),
    width: 110,
    render: (row) => $t(`governance.costAlerts.metric.${row.metric}`),
  },
  {
    key: 'threshold',
    title: $t('governance.costAlerts.columns.threshold'),
    width: 120,
  },
  {
    key: 'windowKind',
    title: $t('governance.costAlerts.columns.window'),
    width: 110,
    render: (row) => $t(`governance.costAlerts.window.${row.windowKind}`),
  },
  {
    key: 'recipientUserIds',
    title: $t('governance.costAlerts.columns.recipients'),
    width: 110,
    render: (row) => row.recipientUserIds?.length ?? 0,
  },
  {
    key: 'enabled',
    title: $t('governance.common.enabled'),
    width: 90,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? $t('governance.common.on') : $t('governance.common.off')) },
      ),
  },
  {
    key: 'createTime',
    title: $t('governance.common.createdAt'),
    width: 130,
    render: (row) => formatRelativeTime(row.createTime),
  },
  {
    key: 'actions',
    title: $t('governance.common.actions'),
    align: 'right',
    width: 160,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openEdit(row) },
          { default: () => $t('common.actions.edit') },
        ),
        h(
          NButton,
          {
            size: 'tiny',
            secondary: true,
            type: 'error',
            onClick: () => onDelete(row),
          },
          { default: () => $t('common.actions.delete') },
        ),
      ]),
  },
]);

async function loadList() {
  loading.value = true;
  try {
    items.value = await listCostAlerts();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    loading.value = false;
  }
}

function resetForm() {
  editingId.value = null;
  form.name = '';
  form.metric = 'TOKEN';
  form.threshold = 0;
  form.windowKind = 'DAY';
  form.recipientUserIds = [];
  form.enabled = true;
}

function openCreate() {
  resetForm();
  showEdit.value = true;
}

function openEdit(row: CostAlertDTO) {
  editingId.value = row.id;
  form.name = row.name;
  form.metric = row.metric;
  form.threshold = row.threshold;
  form.windowKind = row.windowKind;
  form.recipientUserIds = [...(row.recipientUserIds ?? [])];
  form.enabled = row.enabled;
  showEdit.value = true;
}

async function submit() {
  if (!form.name.trim()) {
    message.warning($t('governance.messages.required'));
    return;
  }
  const payload = {
    enabled: form.enabled,
    metric: form.metric,
    name: form.name.trim(),
    recipientUserIds: form.recipientUserIds,
    threshold: form.threshold,
    windowKind: form.windowKind,
  };
  saving.value = true;
  try {
    if (editingId.value) {
      await updateCostAlert(editingId.value, payload);
    } else {
      await createCostAlert(payload);
    }
    showEdit.value = false;
    message.success($t('governance.messages.saved'));
    await loadList();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

function onDelete(row: CostAlertDTO) {
  dialog.warning({
    title: $t('governance.messages.deleteTitle'),
    content: $t('governance.messages.deleteConfirm', { name: row.name }),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      await deleteCostAlert(row.id);
      message.success($t('governance.messages.deleted'));
      await loadList();
    },
  });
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
            {{ $t('governance.costAlerts.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('governance.costAlerts.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NButton size="small" :loading="loading" @click="loadList">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton size="small" type="primary" @click="openCreate">
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('governance.costAlerts.create') }}
          </NButton>
        </div>
      </div>

      <div class="rounded-xl border border-border bg-card p-4">
        <NDataTable
          :columns="columns"
          :data="items"
          :loading="loading"
          :row-key="(row: CostAlertDTO) => row.id"
          :scroll-x="960"
          size="small"
        />
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showEdit"
    preset="card"
    class="w-[560px] max-w-[92vw]"
    :title="editingId ? $t('common.actions.edit') : $t('governance.costAlerts.create')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('governance.costAlerts.columns.name')" required>
        <NInput v-model:value="form.name" :maxlength="120" />
      </NFormItem>
      <div class="flex items-center gap-4">
        <NFormItem :label="$t('governance.costAlerts.columns.metric')" class="flex-1">
          <NSelect v-model:value="form.metric" :options="metricOptions" />
        </NFormItem>
        <NFormItem :label="$t('governance.costAlerts.columns.window')" class="flex-1">
          <NSelect v-model:value="form.windowKind" :options="windowOptions" />
        </NFormItem>
      </div>
      <NFormItem :label="$t('governance.costAlerts.columns.threshold')">
        <NInputNumber v-model:value="form.threshold" :min="0" class="w-full" />
      </NFormItem>
      <NFormItem :label="$t('governance.costAlerts.columns.recipients')">
        <NDynamicTags v-model:value="form.recipientUserIds" />
      </NFormItem>
      <NFormItem :label="$t('governance.common.enabled')">
        <NSwitch v-model:value="form.enabled" />
      </NFormItem>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showEdit = false">{{ $t('common.actions.cancel') }}</NButton>
        <NButton size="small" type="primary" :loading="saving" @click="submit">
          <template #icon><Check class="size-3.5" /></template>
          {{ $t('common.actions.save') }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>
