<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type { SemanticModelDTO } from '#/api/aigc/analysis';
import type { AigcDatasource } from '#/api/aigc/datasource';

import { computed, h, onMounted, reactive, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { Check, Plus, RefreshCcw } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDataTable,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NModal,
  NSelect,
  NTag,
} from 'naive-ui';

import { message } from '#/adapter/naive';
import {
  addSemanticModelRevision,
  createSemanticModel,
  listSemanticModels,
  validateSemanticModel,
} from '#/api/aigc/analysis';
import { listDataSources } from '#/api/aigc/datasource';
import { formatRelativeTime } from '#/views/shared/aigc/time';

const DEFAULT_DEFINITION = JSON.stringify(
  { version: 1, metrics: [], dimensions: [] },
  null,
  2,
);

const loading = ref(false);
const saving = ref(false);
const datasources = ref<AigcDatasource[]>([]);
const selectedDatasourceId = ref<null | string>(null);
const models = ref<SemanticModelDTO[]>([]);
const validationErrors = ref<string[]>([]);

const showEdit = ref(false);
const editingId = ref<null | string>(null);
const form = reactive({ name: '', definitionText: DEFAULT_DEFINITION });

const datasourceOptions = computed(() =>
  datasources.value
    .filter((item) => item.id)
    .map((item) => ({ label: item.name || item.id!, value: item.id! })),
);

const columns = computed<DataTableColumns<SemanticModelDTO>>(() => [
  {
    key: 'name',
    title: $t('analysis.semantic.columns.name'),
    minWidth: 200,
  },
  {
    key: 'status',
    title: $t('analysis.semantic.columns.status'),
    render: (row) =>
      h(
        NTag,
        {
          bordered: false,
          size: 'small',
          type: row.status === 'PUBLISHED' ? 'success' : 'default',
        },
        { default: () => row.status },
      ),
    width: 120,
  },
  {
    key: 'revisionNo',
    title: $t('analysis.semantic.columns.revision'),
    render: (row) => `#${row.revisionNo ?? '-'}`,
    width: 90,
  },
  {
    key: 'updateTime',
    title: $t('analysis.semantic.columns.updatedAt'),
    render: (row) => formatRelativeTime(row.updateTime),
    width: 130,
  },
  {
    key: 'actions',
    title: $t('analysis.semantic.columns.actions'),
    align: 'right',
    width: 180,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => onValidate(row) },
          { default: () => $t('analysis.semantic.validate') },
        ),
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openEdit(row) },
          { default: () => $t('common.actions.edit') },
        ),
      ]),
  },
]);

async function loadDatasources() {
  datasources.value = await listDataSources();
  if (!selectedDatasourceId.value && datasources.value.length > 0) {
    selectedDatasourceId.value = datasources.value[0]!.id ?? null;
  }
  if (selectedDatasourceId.value) {
    await loadModels();
  }
}

async function loadModels() {
  if (!selectedDatasourceId.value) {
    models.value = [];
    return;
  }
  loading.value = true;
  try {
    models.value = await listSemanticModels(selectedDatasourceId.value);
  } finally {
    loading.value = false;
  }
}

function selectDatasource(value: string) {
  selectedDatasourceId.value = value;
  validationErrors.value = [];
  void loadModels();
}

async function onValidate(row: SemanticModelDTO) {
  if (!selectedDatasourceId.value) {
    return;
  }
  try {
    const result = await validateSemanticModel(
      selectedDatasourceId.value,
      row.id,
      row.definition ?? undefined,
    );
    validationErrors.value = result.errors ?? [];
    if (result.valid) {
      message.success($t('analysis.semantic.messages.valid'));
    } else {
      message.error(
        $t('analysis.semantic.messages.invalid', {
          count: result.errors.length,
        }),
      );
    }
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

function openCreate() {
  editingId.value = null;
  form.name = '';
  form.definitionText = DEFAULT_DEFINITION;
  showEdit.value = true;
}

function openEdit(row: SemanticModelDTO) {
  editingId.value = row.id;
  form.name = row.name;
  form.definitionText = JSON.stringify(row.definition ?? {}, null, 2);
  showEdit.value = true;
}

async function submit() {
  if (!selectedDatasourceId.value) {
    return;
  }
  if (!form.name.trim()) {
    message.warning($t('analysis.semantic.messages.nameRequired'));
    return;
  }
  let definition: Record<string, any>;
  try {
    definition = JSON.parse(form.definitionText || '{}');
  } catch {
    message.error($t('analysis.semantic.messages.invalidJson'));
    return;
  }
  saving.value = true;
  try {
    if (editingId.value) {
      await addSemanticModelRevision(
        selectedDatasourceId.value,
        editingId.value,
        { name: form.name.trim(), definition },
      );
    } else {
      await createSemanticModel(selectedDatasourceId.value, {
        name: form.name.trim(),
        definition,
      });
    }
    showEdit.value = false;
    message.success($t('analysis.semantic.messages.saved'));
    await loadModels();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  void loadDatasources();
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
            {{ $t('analysis.semantic.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('analysis.semantic.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NSelect
            v-model:value="selectedDatasourceId"
            class="w-56"
            :options="datasourceOptions"
            :placeholder="$t('analysis.semantic.selectDatasource')"
            @update:value="selectDatasource"
          />
          <NButton size="small" :loading="loading" @click="loadModels">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton
            size="small"
            type="primary"
            :disabled="!selectedDatasourceId"
            @click="openCreate"
          >
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('analysis.semantic.create') }}
          </NButton>
        </div>
      </div>

      <div
        v-if="validationErrors.length > 0"
        class="rounded-xl border border-error/40 bg-error/5 p-3"
      >
        <div class="mb-1 text-xs font-semibold text-error">
          {{ $t('analysis.semantic.validationTitle') }}
        </div>
        <div
          v-for="(err, index) in validationErrors"
          :key="index"
          class="text-xs text-foreground"
        >
          · {{ err }}
        </div>
      </div>

      <div v-if="!selectedDatasourceId" class="rounded-xl border border-dashed border-border bg-card p-10">
        <NEmpty :description="$t('analysis.semantic.selectHint')" />
      </div>

      <div v-else class="rounded-xl border border-border bg-card p-4">
        <NDataTable
          :columns="columns"
          :data="models"
          :loading="loading"
          :row-key="(row: SemanticModelDTO) => row.id"
          :scroll-x="800"
          size="small"
        />
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showEdit"
    preset="card"
    class="w-[640px] max-w-[92vw]"
    :title="
      editingId
        ? $t('analysis.semantic.editTitle')
        : $t('analysis.semantic.create')
    "
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('analysis.semantic.columns.name')" required>
        <NInput v-model:value="form.name" :maxlength="120" />
      </NFormItem>
      <NFormItem :label="$t('analysis.semantic.definition')">
        <NInput
          v-model:value="form.definitionText"
          type="textarea"
          class="font-mono"
          :autosize="{ minRows: 10, maxRows: 22 }"
        />
      </NFormItem>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showEdit = false">
          {{ $t('common.actions.cancel') }}
        </NButton>
        <NButton size="small" type="primary" :loading="saving" @click="submit">
          <template #icon><Check class="size-3.5" /></template>
          {{ $t('common.actions.save') }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>