<script lang="ts" setup>
import type { UploadCustomRequestOptions } from 'naive-ui';

import type { DataTableColumns } from 'naive-ui';

import type {
  WorkspaceDTO,
  WorkspaceFileDTO,
} from '#/api/aigc/workspace';

import { computed, h, onMounted, reactive, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { Plus, RefreshCcw, Upload } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDataTable,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NTag,
  NUpload,
} from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  createWorkspace,
  deleteWorkspaceFile,
  listWorkspaceFiles,
  listWorkspaces,
  uploadWorkspaceFile,
} from '#/api/aigc/workspace';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const loading = ref(false);
const filesLoading = ref(false);
const saving = ref(false);
const workspaces = ref<WorkspaceDTO[]>([]);
const files = ref<WorkspaceFileDTO[]>([]);
const selectedId = ref<null | string>(null);
const pathPrefix = ref('');
const showCreate = ref(false);
const createForm = reactive({ name: '' });

const selectedWorkspace = computed(
  () => workspaces.value.find((item) => item.id === selectedId.value) ?? null,
);

function formatSize(size: number) {
  if (!size) {
    return '0 B';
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

const columns = computed<DataTableColumns<WorkspaceFileDTO>>(() => [
  {
    key: 'name',
    title: $t('workspace.columns.name'),
    minWidth: 220,
    render: (row) =>
      h(
        'a',
        {
          class: 'text-primary hover:underline',
          href: row.url,
          rel: 'noopener',
          target: '_blank',
        },
        row.name,
      ),
  },
  {
    key: 'path',
    title: $t('workspace.columns.path'),
    ellipsis: { tooltip: true },
    minWidth: 200,
  },
  {
    key: 'kind',
    title: $t('workspace.columns.kind'),
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: 'primary' },
        { default: () => row.kind },
      ),
    width: 120,
  },
  {
    key: 'mediaType',
    title: $t('workspace.columns.mediaType'),
    ellipsis: { tooltip: true },
    width: 180,
  },
  {
    key: 'size',
    title: $t('workspace.columns.size'),
    render: (row) => formatSize(row.size),
    width: 110,
  },
  {
    key: 'createTime',
    title: $t('workspace.columns.createdAt'),
    render: (row) => formatRelativeTime(row.createTime),
    width: 130,
  },
  {
    key: 'actions',
    title: $t('workspace.columns.actions'),
    align: 'right',
    width: 110,
    render: (row) =>
      h(
        NButton,
        {
          size: 'tiny',
          type: 'error',
          secondary: true,
          onClick: () => onDeleteFile(row),
        },
        { default: () => $t('common.actions.delete') },
      ),
  },
]);

async function loadWorkspaces() {
  loading.value = true;
  try {
    workspaces.value = await listWorkspaces();
    if (!selectedId.value && workspaces.value.length > 0) {
      selectedId.value = workspaces.value[0]!.id;
      await loadFiles();
    }
  } finally {
    loading.value = false;
  }
}

async function loadFiles() {
  if (!selectedId.value) {
    files.value = [];
    return;
  }
  filesLoading.value = true;
  try {
    files.value = await listWorkspaceFiles(
      selectedId.value,
      pathPrefix.value.trim() || undefined,
    );
  } finally {
    filesLoading.value = false;
  }
}

function selectWorkspace(id: string) {
  selectedId.value = id;
  pathPrefix.value = '';
  void loadFiles();
}

function openCreate() {
  createForm.name = '';
  showCreate.value = true;
}

async function submitCreate() {
  if (!createForm.name.trim()) {
    message.warning($t('workspace.messages.nameRequired'));
    return;
  }
  saving.value = true;
  try {
    const created = await createWorkspace({ name: createForm.name.trim() });
    showCreate.value = false;
    message.success($t('workspace.messages.created'));
    await loadWorkspaces();
    if (created?.id) {
      selectWorkspace(created.id);
    }
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

async function customUpload(options: UploadCustomRequestOptions) {
  if (!selectedId.value) {
    options.onError();
    return;
  }
  const raw = options.file.file;
  if (!raw) {
    options.onError();
    return;
  }
  try {
    await uploadWorkspaceFile(selectedId.value, raw, {});
    options.onFinish();
    message.success($t('workspace.messages.uploaded'));
    await loadFiles();
  } catch {
    options.onError();
  }
}

function onDeleteFile(row: WorkspaceFileDTO) {
  dialog.warning({
    title: $t('workspace.deleteTitle'),
    content: $t('workspace.deleteConfirm', { name: row.name }),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      await deleteWorkspaceFile(row.workspaceId, row.id);
      message.success($t('workspace.messages.deleted'));
      await loadFiles();
    },
  });
}

onMounted(() => {
  void loadWorkspaces();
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
            {{ $t('workspace.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('workspace.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NButton size="small" type="primary" @click="openCreate">
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('workspace.create') }}
          </NButton>
          <NButton size="small" :loading="loading" @click="loadWorkspaces">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
        </div>
      </div>

      <div class="flex min-h-0 flex-1 gap-2 max-lg:flex-col">
        <div
          class="flex w-64 shrink-0 flex-col gap-2 rounded-xl border border-border bg-card p-2"
        >
          <div
            class="px-1 text-xs font-semibold uppercase text-muted-foreground"
          >
            {{ $t('workspace.listTitle') }}
          </div>
          <div
            v-if="workspaces.length === 0"
            class="px-2 py-6 text-center text-xs text-muted-foreground"
          >
            {{ $t('workspace.empty') }}
          </div>
          <button
            v-for="item in workspaces"
            :key="item.id"
            class="flex cursor-pointer items-center justify-between gap-2 rounded-lg border p-2 text-left transition-colors"
            :class="
              selectedId === item.id
                ? 'border-primary/40 bg-primary/10'
                : 'border-transparent hover:bg-muted/40'
            "
            type="button"
            @click="selectWorkspace(item.id)"
          >
            <div class="min-w-0">
              <div class="truncate text-sm font-medium text-foreground">
                {{ item.name }}
              </div>
              <div class="truncate text-[11px] text-muted-foreground">
                {{ item.status }}
              </div>
            </div>
          </button>
        </div>

        <div class="flex min-w-0 flex-1 flex-col gap-2">
          <div
            v-if="!selectedWorkspace"
            class="flex min-h-[320px] items-center justify-center rounded-xl border border-dashed border-border bg-card"
          >
            <NEmpty :description="$t('workspace.selectHint')" />
          </div>
          <template v-else>
            <div
              class="flex flex-wrap items-center gap-2 rounded-xl border border-border bg-card p-3"
            >
              <div class="mr-2 text-sm font-semibold text-foreground">
                {{ selectedWorkspace.name }}
              </div>
              <NInput
                v-model:value="pathPrefix"
                class="w-56"
                clearable
                :placeholder="$t('workspace.pathPlaceholder')"
                @keyup.enter="loadFiles"
              />
              <NButton size="small" secondary @click="loadFiles">
                <template #icon><RefreshCcw class="size-3.5" /></template>
                {{ $t('common.actions.refresh') }}
              </NButton>
              <NUpload
                class="ml-auto"
                :custom-request="customUpload"
                :show-file-list="false"
              >
                <NButton size="small" type="primary">
                  <template #icon><Upload class="size-3.5" /></template>
                  {{ $t('workspace.upload') }}
                </NButton>
              </NUpload>
            </div>
            <div class="rounded-xl border border-border bg-card p-3">
              <NDataTable
                :columns="columns"
                :data="files"
                :loading="filesLoading"
                :row-key="(row: WorkspaceFileDTO) => row.id"
                :scroll-x="1000"
                size="small"
              />
            </div>
          </template>
        </div>
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showCreate"
    preset="card"
    class="w-[480px] max-w-[92vw]"
    :title="$t('workspace.create')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('workspace.fields.name')" required>
        <NInput v-model:value="createForm.name" :maxlength="200" />
      </NFormItem>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showCreate = false">
          {{ $t('common.actions.cancel') }}
        </NButton>
        <NButton
          size="small"
          type="primary"
          :loading="saving"
          @click="submitCreate"
        >
          {{ $t('common.actions.create') }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>