<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { DepartmentDTO } from '#/api/aigc/department';

import { computed, h, onMounted, reactive, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { Check, Plus, RefreshCcw } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDataTable,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NTag,
} from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  createDepartment,
  deleteDepartment,
  listDepartments,
  updateDepartment,
} from '#/api/aigc/department';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const saving = ref(false);
const items = ref<DepartmentDTO[]>([]);

const showEdit = ref(false);
const editingId = ref<null | string>(null);
const form = reactive<{
  code: string;
  name: string;
  parentId: null | string;
  status: number;
}>({
  code: '',
  name: '',
  parentId: null,
  status: 1,
});

const nameMap = computed(() => {
  const map = new Map<string, string>();
  for (const item of items.value) {
    map.set(item.id, item.name);
  }
  return map;
});

const parentOptions = computed(() =>
  items.value
    .filter((item) => item.id !== editingId.value)
    .map((item) => ({ label: item.name, value: item.id })),
);

const columns = computed<DataTableColumns<DepartmentDTO>>(() => [
  { key: 'name', title: $t('departments.columns.name'), minWidth: 180 },
  {
    key: 'code',
    title: $t('departments.columns.code'),
    width: 140,
    render: (row) => row.code || '-',
  },
  {
    key: 'parentId',
    title: $t('departments.columns.parent'),
    width: 160,
    render: (row) =>
      row.parentId ? (nameMap.value.get(row.parentId) ?? row.parentId) : '-',
  },
  {
    key: 'status',
    title: $t('departments.columns.status'),
    width: 110,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.status === 1 ? 'success' : 'default' },
        { default: () => (row.status === 1 ? $t('departments.status.enabled') : $t('departments.status.disabled')) },
      ),
  },
  {
    key: 'createTime',
    title: $t('departments.columns.createdAt'),
    width: 130,
    render: (row) => formatRelativeTime(row.createTime),
  },
  {
    key: 'actions',
    title: $t('departments.columns.actions'),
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
          { size: 'tiny', secondary: true, type: 'error', onClick: () => onDelete(row) },
          { default: () => $t('common.actions.delete') },
        ),
      ]),
  },
]);

async function loadList() {
  loading.value = true;
  try {
    items.value = await listDepartments();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    loading.value = false;
  }
}

function resetForm() {
  editingId.value = null;
  form.name = '';
  form.code = '';
  form.parentId = null;
  form.status = 1;
}

function openCreate() {
  resetForm();
  showEdit.value = true;
}

function openEdit(row: DepartmentDTO) {
  editingId.value = row.id;
  form.name = row.name;
  form.code = row.code ?? '';
  form.parentId = row.parentId ?? null;
  form.status = row.status;
  showEdit.value = true;
}

async function submit() {
  if (!form.name.trim()) {
    message.warning($t('departments.messages.required'));
    return;
  }
  saving.value = true;
  try {
    const payload = {
      code: form.code.trim() || undefined,
      name: form.name.trim(),
      parentId: form.parentId ?? undefined,
      status: form.status,
    };
    if (editingId.value) {
      await updateDepartment(editingId.value, payload);
    } else {
      await createDepartment(payload);
    }
    showEdit.value = false;
    message.success($t('departments.messages.saved'));
    await loadList();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

function onDelete(row: DepartmentDTO) {
  dialog.warning({
    title: $t('departments.messages.deleteTitle'),
    content: $t('departments.messages.deleteConfirm', { name: row.name }),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      await deleteDepartment(row.id);
      message.success($t('departments.messages.deleted'));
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
            {{ $t('departments.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('departments.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NButton size="small" :loading="loading" @click="loadList">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton size="small" type="primary" @click="openCreate">
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('departments.create') }}
          </NButton>
        </div>
      </div>

      <div class="rounded-xl border border-border bg-card p-4">
        <NDataTable
          :columns="columns"
          :data="items"
          :loading="loading"
          :row-key="(row: DepartmentDTO) => row.id"
          :scroll-x="900"
          size="small"
        />
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showEdit"
    preset="card"
    class="w-[540px] max-w-[92vw]"
    :title="editingId ? $t('common.actions.edit') : $t('departments.create')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('departments.columns.name')" required>
        <NInput v-model:value="form.name" :maxlength="120" />
      </NFormItem>
      <NFormItem :label="$t('departments.columns.code')">
        <NInput v-model:value="form.code" :maxlength="64" />
      </NFormItem>
      <NFormItem :label="$t('departments.columns.parent')">
        <NSelect
          v-model:value="form.parentId"
          clearable
          :options="parentOptions"
          :placeholder="$t('departments.parentPlaceholder')"
        />
      </NFormItem>
      <NFormItem :label="$t('departments.columns.status')">
        <NSelect
          v-model:value="form.status"
          :options="[
            { label: $t('departments.status.enabled'), value: 1 },
            { label: $t('departments.status.disabled'), value: 0 },
          ]"
        />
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
