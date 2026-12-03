<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type {
  MemoryDTO,
  MemoryKind,
  MemoryScope,
  MemorySettingDTO,
} from '#/api/aigc/memory';

import { computed, h, onMounted, reactive, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { Check, RefreshCcw, Trash2 } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDataTable,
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
  clearMemories,
  confirmMemory,
  deleteMemory,
  getMemorySettings,
  listMemories,
  updateMemory,
  updateMemorySettings,
} from '#/api/aigc/memory';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const KINDS: MemoryKind[] = ['FACT', 'PREFERENCE', 'SUMMARY'];
const SCOPES: MemoryScope[] = ['ORG', 'PRIVATE'];

const kindOptions = computed(() =>
  KINDS.map((value) => ({
    label: $t(`memory.kind.${value.toLowerCase()}`),
    value,
  })),
);
const scopeOptions = computed(() =>
  SCOPES.map((value) => ({
    label: $t(`memory.scope.${value.toLowerCase()}`),
    value,
  })),
);
const statusOptions = computed(() => [
  { label: $t('memory.status.active'), value: 'ACTIVE' },
  { label: $t('memory.status.disabled'), value: 'DISABLED' },
]);

const loading = ref(false);
const savingSettings = ref(false);
const savingEdit = ref(false);
const items = ref<MemoryDTO[]>([]);
const settings = reactive<MemorySettingDTO>({
  enabled: true,
  extractionEnabled: true,
  scope: 'PRIVATE',
  retentionDays: 180,
});

const filters = reactive<{
  kind: MemoryKind | null;
  scope: MemoryScope | null;
  status: null | string;
}>({ kind: null, scope: null, status: null });

const showEdit = ref(false);
const editingId = ref<null | string>(null);
const editForm = reactive({ content: '', status: 'ACTIVE' as 'ACTIVE' | 'DISABLED' });

async function loadSettings() {
  const data = await getMemorySettings();
  Object.assign(settings, data);
}

async function loadList() {
  loading.value = true;
  try {
    items.value = await listMemories({
      kind: filters.kind ?? undefined,
      scope: filters.scope ?? undefined,
      status: filters.status ?? undefined,
    });
  } finally {
    loading.value = false;
  }
}

async function saveSettings() {
  savingSettings.value = true;
  try {
    const updated = await updateMemorySettings({
      enabled: settings.enabled,
      extractionEnabled: settings.extractionEnabled,
      scope: settings.scope,
      retentionDays: settings.retentionDays,
    });
    Object.assign(settings, updated);
    message.success($t('memory.messages.settingsSaved'));
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    savingSettings.value = false;
  }
}

function statusTag(status: string) {
  return h(
    NTag,
    { bordered: false, size: 'small', type: status === 'ACTIVE' ? 'success' : 'default' },
    { default: () => status },
  );
}

function scopeTag(scope: MemoryScope) {
  return h(
    NTag,
    { bordered: false, size: 'small', type: scope === 'ORG' ? 'info' : 'default' },
    { default: () => $t(`memory.scope.${scope.toLowerCase()}`) },
  );
}

function kindTag(kind: MemoryKind) {
  return h(
    NTag,
    { bordered: false, size: 'small', type: 'primary' },
    { default: () => $t(`memory.kind.${kind.toLowerCase()}`) },
  );
}

const columns = computed<DataTableColumns<MemoryDTO>>(() => [
  {
    key: 'content',
    title: $t('memory.columns.content'),
    ellipsis: { tooltip: true },
    minWidth: 260,
  },
  {
    key: 'kind',
    title: $t('memory.columns.kind'),
    render: (row) => kindTag(row.kind),
    width: 110,
  },
  {
    key: 'scope',
    title: $t('memory.columns.scope'),
    render: (row) => scopeTag(row.scope),
    width: 100,
  },
  {
    key: 'confidence',
    title: $t('memory.columns.confidence'),
    render: (row) => `${Math.round((row.confidence ?? 0) * 100)}%`,
    width: 100,
  },
  {
    key: 'status',
    title: $t('memory.columns.status'),
    render: (row) => statusTag(row.status),
    width: 110,
  },
  {
    key: 'updateTime',
    title: $t('memory.columns.updatedAt'),
    render: (row) => formatRelativeTime(row.updateTime),
    width: 130,
  },
  {
    key: 'actions',
    title: $t('memory.columns.actions'),
    align: 'right',
    width: 220,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        row.status === 'ACTIVE'
          ? null
          : h(
              NButton,
              {
                size: 'tiny',
                type: 'primary',
                secondary: true,
                onClick: () => onConfirm(row),
              },
              { default: () => $t('memory.actions.confirm') },
            ),
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openEdit(row) },
          { default: () => $t('common.actions.edit') },
        ),
        h(
          NButton,
          {
            size: 'tiny',
            type: 'error',
            secondary: true,
            onClick: () => onDelete(row),
          },
          { default: () => $t('common.actions.delete') },
        ),
      ]),
  },
]);

async function onConfirm(row: MemoryDTO) {
  await confirmMemory(row.id, {});
  message.success($t('memory.messages.confirmed'));
  await loadList();
}

function openEdit(row: MemoryDTO) {
  editingId.value = row.id;
  editForm.content = row.content;
  editForm.status = row.status === 'DISABLED' ? 'DISABLED' : 'ACTIVE';
  showEdit.value = true;
}

async function submitEdit() {
  if (!editingId.value) {
    return;
  }
  if (!editForm.content.trim()) {
    message.warning($t('memory.messages.contentRequired'));
    return;
  }
  savingEdit.value = true;
  try {
    await updateMemory(editingId.value, {
      content: editForm.content.trim(),
      status: editForm.status,
    });
    showEdit.value = false;
    message.success($t('memory.messages.updated'));
    await loadList();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    savingEdit.value = false;
  }
}

function onDelete(row: MemoryDTO) {
  dialog.warning({
    title: $t('memory.deleteTitle'),
    content: $t('memory.deleteConfirm'),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      await deleteMemory(row.id);
      message.success($t('memory.messages.deleted'));
      await loadList();
    },
  });
}

function onClearAll() {
  dialog.warning({
    title: $t('memory.clearTitle'),
    content: $t('memory.clearConfirm'),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      const result = await clearMemories();
      message.success(
        $t('memory.messages.cleared', { count: result.deletedCount }),
      );
      await loadList();
    },
  });
}

async function initialize() {
  await Promise.all([loadSettings(), loadList()]);
}

onMounted(() => {
  void initialize();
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
            {{ $t('memory.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('memory.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NButton size="small" :loading="loading" @click="loadList">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton size="small" type="error" secondary @click="onClearAll">
            <template #icon><Trash2 class="size-3.5" /></template>
            {{ $t('memory.clearAll') }}
          </NButton>
        </div>
      </div>

      <div class="rounded-xl border border-border bg-card p-4">
        <div class="mb-3 text-sm font-semibold text-foreground">
          {{ $t('memory.settingsTitle') }}
        </div>
        <div class="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
          <NFormItem :label="$t('memory.fields.enabled')" class="!mb-0">
            <NSwitch v-model:value="settings.enabled" />
          </NFormItem>
          <NFormItem :label="$t('memory.fields.extractionEnabled')" class="!mb-0">
            <NSwitch v-model:value="settings.extractionEnabled" />
          </NFormItem>
          <NFormItem :label="$t('memory.fields.scope')" class="!mb-0">
            <NSelect v-model:value="settings.scope" :options="scopeOptions" />
          </NFormItem>
          <NFormItem :label="$t('memory.fields.retentionDays')" class="!mb-0">
            <NInputNumber
              v-model:value="settings.retentionDays"
              :min="1"
              :max="3650"
            />
          </NFormItem>
        </div>
        <div class="mt-3 flex justify-end">
          <NButton
            size="small"
            type="primary"
            :loading="savingSettings"
            @click="saveSettings"
          >
            <template #icon><Check class="size-3.5" /></template>
            {{ $t('common.actions.save') }}
          </NButton>
        </div>
      </div>

      <div class="rounded-xl border border-border bg-card p-4">
        <div class="mb-3 flex flex-wrap items-center gap-2">
          <NSelect
            v-model:value="filters.kind"
            class="w-40"
            clearable
            :options="kindOptions"
            :placeholder="$t('memory.columns.kind')"
            @update:value="loadList"
          />
          <NSelect
            v-model:value="filters.scope"
            class="w-40"
            clearable
            :options="scopeOptions"
            :placeholder="$t('memory.columns.scope')"
            @update:value="loadList"
          />
          <NSelect
            v-model:value="filters.status"
            class="w-40"
            clearable
            :options="statusOptions"
            :placeholder="$t('memory.columns.status')"
            @update:value="loadList"
          />
          <span class="ml-auto text-xs text-muted-foreground">
            {{ $t('memory.count', { count: items.length }) }}
          </span>
        </div>
        <NDataTable
          :columns="columns"
          :data="items"
          :loading="loading"
          :row-key="(row: MemoryDTO) => row.id"
          :scroll-x="1000"
          size="small"
        />
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showEdit"
    preset="card"
    class="w-[560px] max-w-[92vw]"
    :title="$t('memory.editTitle')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('memory.columns.content')" required>
        <NInput
          v-model:value="editForm.content"
          type="textarea"
          :autosize="{ minRows: 4, maxRows: 10 }"
        />
      </NFormItem>
      <NFormItem :label="$t('memory.columns.status')">
        <NSelect v-model:value="editForm.status" :options="statusOptions" />
      </NFormItem>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showEdit = false">
          {{ $t('common.actions.cancel') }}
        </NButton>
        <NButton
          size="small"
          type="primary"
          :loading="savingEdit"
          @click="submitEdit"
        >
          {{ $t('common.actions.save') }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>