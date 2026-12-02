<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type {
  PromptRevision,
  PromptTemplate,
  PromptVariable,
} from '#/api/aigc/prompt';

import { computed, h, onMounted, reactive, ref } from 'vue';
import { useRouter } from 'vue-router';

import { Page } from '@vben/common-ui';
import { Plus, RefreshCcw } from '@vben/icons';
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
  NSpace,
  NSpin,
  NSwitch,
  NTag,
} from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  createPrompt,
  deletePrompt,
  instantiatePrompt,
  listPromptRevisions,
  listPrompts,
  updatePrompt,
} from '#/api/aigc/prompt';
import { formatRelativeTime } from '#/views/shared/aigc/time';

type VariableType = PromptVariable['type'];

interface EditableVariable {
  name: string;
  type: VariableType;
  required: boolean;
  defaultValue: string;
  enumText: string;
}

const VARIABLE_TYPES: VariableType[] = [
  'STRING',
  'INTEGER',
  'NUMBER',
  'BOOLEAN',
  'ENUM',
];

const VARIABLE_TYPE_OPTIONS = VARIABLE_TYPES.map((value) => ({
  label: value,
  value,
}));

const VISIBILITY_OPTIONS = [
  { label: $t('prompts.visibilityPrivate'), value: 'PRIVATE' },
  { label: $t('prompts.visibilityOrg'), value: 'ORG' },
];

const router = useRouter();

const loading = ref(false);
const saving = ref(false);
const items = ref<PromptTemplate[]>([]);

const showEdit = ref(false);
const editingId = ref<null | string>(null);
const form = reactive<{
  category: string;
  content: string;
  name: string;
  variables: EditableVariable[];
  visibility: 'ORG' | 'PRIVATE';
}>({
  name: '',
  category: '',
  visibility: 'PRIVATE',
  content: '',
  variables: [],
});

const showRevisions = ref(false);
const revisionsLoading = ref(false);
const revisions = ref<PromptRevision[]>([]);

const showInstantiate = ref(false);
const instantiateTarget = ref<null | PromptTemplate>(null);
const instantiateForm = reactive<{
  name: string;
  values: Record<string, any>;
  visibility: 'ORG' | 'PRIVATE';
}>({
  name: '',
  visibility: 'PRIVATE',
  values: {},
});

const instantiateVariables = computed<PromptVariable[]>(
  () => instantiateTarget.value?.variables ?? [],
);

const editTitle = computed(() =>
  editingId.value ? $t('prompts.editTitle') : $t('prompts.createTitle'),
);

function rowKey(row: PromptTemplate) {
  return row.id ?? row.name;
}

function statusType(status?: string) {
  switch (status) {
    case 'DISABLED': {
      return 'error' as const;
    }
    case 'ENABLED':
    case 'PUBLISHED': {
      return 'success' as const;
    }
    default: {
      return 'default' as const;
    }
  }
}

async function loadList() {
  loading.value = true;
  try {
    items.value = await listPrompts();
  } finally {
    loading.value = false;
  }
}

function resetForm(template?: PromptTemplate) {
  editingId.value = template?.id ?? null;
  form.name = template?.name ?? '';
  form.category = template?.category ?? '';
  form.visibility = template?.visibility === 'ORG' ? 'ORG' : 'PRIVATE';
  form.content = template?.content ?? '';
  form.variables = (template?.variables ?? []).map((variable) => ({
    name: variable.name,
    type: variable.type,
    required: Boolean(variable.required),
    defaultValue:
      variable.default === null || variable.default === undefined
        ? ''
        : String(variable.default),
    enumText: (variable.enum ?? []).join(', '),
  }));
}

function openCreate() {
  resetForm();
  showEdit.value = true;
}

function openEdit(template: PromptTemplate) {
  resetForm(template);
  showEdit.value = true;
}

function addVariable() {
  form.variables.push({
    name: '',
    type: 'STRING',
    required: false,
    defaultValue: '',
    enumText: '',
  });
}

function removeVariable(index: number) {
  form.variables.splice(index, 1);
}

function buildVariables(): PromptVariable[] {
  return form.variables
    .filter((variable) => variable.name.trim())
    .map((variable) => {
      const result: PromptVariable = {
        name: variable.name.trim(),
        type: variable.type,
        required: variable.required,
      };
      if (variable.type === 'ENUM') {
        result.enum = variable.enumText
          .split(',')
          .map((value) => value.trim())
          .filter(Boolean);
      }
      const raw = variable.defaultValue.trim();
      if (raw !== '') {
        switch (variable.type) {
          case 'BOOLEAN': {
            result.default = raw === 'true';
            break;
          }
          case 'INTEGER': {
            result.default = Number.parseInt(raw, 10);
            break;
          }
          case 'NUMBER': {
            result.default = Number(raw);
            break;
          }
          default: {
            result.default = raw;
          }
        }
      }
      return result;
    });
}

async function submitForm() {
  if (!form.name.trim()) {
    message.warning($t('prompts.nameRequired'));
    return;
  }
  if (!form.content.trim()) {
    message.warning($t('prompts.contentRequired'));
    return;
  }
  saving.value = true;
  try {
    const payload = {
      name: form.name.trim(),
      category: form.category.trim() || undefined,
      visibility: form.visibility,
      content: form.content,
      variables: buildVariables(),
    };
    if (editingId.value) {
      await updatePrompt(editingId.value, payload);
      message.success($t('prompts.saveSuccess'));
    } else {
      await createPrompt(payload);
      message.success($t('prompts.createSuccess'));
    }
    showEdit.value = false;
    await loadList();
  } catch {
    // Errors are surfaced by the global request interceptor.
  } finally {
    saving.value = false;
  }
}

function confirmRemove(template: PromptTemplate) {
  dialog.warning({
    title: $t('prompts.deleteTitle'),
    content: $t('prompts.deleteConfirm', { name: template.name }),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      if (!template.id) {
        return;
      }
      await deletePrompt(template.id);
      message.success($t('prompts.deleteSuccess'));
      await loadList();
    },
  });
}

async function openRevisions(template: PromptTemplate) {
  if (!template.id) {
    return;
  }
  showRevisions.value = true;
  revisionsLoading.value = true;
  revisions.value = [];
  try {
    revisions.value = await listPromptRevisions(template.id);
  } finally {
    revisionsLoading.value = false;
  }
}

function openInstantiate(template: PromptTemplate) {
  instantiateTarget.value = template;
  instantiateForm.name = `${template.name}应用`;
  instantiateForm.visibility = 'PRIVATE';
  const values: Record<string, any> = {};
  for (const variable of template.variables ?? []) {
    if (variable.default !== null && variable.default !== undefined) {
      values[variable.name] = variable.default as boolean | number | string;
    } else if (variable.type === 'BOOLEAN') {
      values[variable.name] = false;
    }
  }
  instantiateForm.values = values;
  showInstantiate.value = true;
}

async function submitInstantiate() {
  const template = instantiateTarget.value;
  if (!template?.id) {
    return;
  }
  saving.value = true;
  try {
    await instantiatePrompt(template.id, {
      name: instantiateForm.name.trim() || undefined,
      visibility: instantiateForm.visibility,
      variables: instantiateForm.values,
    });
    message.success($t('prompts.instantiateSuccess'));
    showInstantiate.value = false;
    void router.push('/agents');
  } catch {
    // Errors are surfaced by the global request interceptor.
  } finally {
    saving.value = false;
  }
}

const columns = computed<DataTableColumns<PromptTemplate>>(() => [
  {
    key: 'name',
    title: $t('prompts.columnName'),
    minWidth: 200,
    render(row) {
      return h('div', { class: 'flex flex-col' }, [
        h('span', { class: 'font-medium text-foreground' }, row.name),
        row.category
          ? h(
              'span',
              { class: 'text-xs text-muted-foreground' },
              row.category,
            )
          : null,
      ]);
    },
  },
  {
    key: 'variables',
    title: $t('prompts.columnVariables'),
    width: 120,
    render(row) {
      return h(
        NTag,
        { size: 'small', bordered: false },
        { default: () => String((row.variables ?? []).length) },
      );
    },
  },
  {
    key: 'visibility',
    title: $t('prompts.columnVisibility'),
    width: 120,
    render(row) {
      return h(
        NTag,
        { size: 'small', type: row.visibility === 'ORG' ? 'info' : 'default' },
        {
          default: () =>
            row.visibility === 'ORG'
              ? $t('prompts.visibilityOrg')
              : $t('prompts.visibilityPrivate'),
        },
      );
    },
  },
  {
    key: 'status',
    title: $t('prompts.columnStatus'),
    width: 110,
    render(row) {
      return h(
        NTag,
        { size: 'small', type: statusType(row.status) },
        { default: () => row.status ?? 'DRAFT' },
      );
    },
  },
  {
    key: 'updateTime',
    title: $t('prompts.columnUpdateTime'),
    width: 180,
    render(row) {
      return formatRelativeTime(row.updateTime);
    },
  },
  {
    key: 'actions',
    title: $t('prompts.columnActions'),
    width: 280,
    render(row) {
      return h(
        NSpace,
        { size: 4, wrap: false },
        {
          default: () => [
            h(
              NButton,
              { size: 'tiny', onClick: () => openEdit(row) },
              { default: () => $t('common.actions.edit') },
            ),
            h(
              NButton,
              { size: 'tiny', onClick: () => void openRevisions(row) },
              { default: () => $t('prompts.revisions') },
            ),
            h(
              NButton,
              { size: 'tiny', type: 'primary', onClick: () => openInstantiate(row) },
              { default: () => $t('prompts.instantiate') },
            ),
            h(
              NButton,
              { size: 'tiny', type: 'error', onClick: () => confirmRemove(row) },
              { default: () => $t('common.actions.delete') },
            ),
          ],
        },
      );
    },
  },
]);

onMounted(() => {
  void loadList();
});
</script>

<template>
  <Page>
    <div class="flex flex-col gap-4">
      <section
        class="flex flex-col gap-3 rounded-xl border border-border bg-card px-5 py-4 sm:flex-row sm:items-center sm:justify-between"
      >
        <div>
          <h1 class="text-lg font-semibold text-foreground">
            {{ $t('prompts.title') }}
          </h1>
          <p class="mt-1 text-sm text-muted-foreground">
            {{ $t('prompts.description') }}
          </p>
        </div>
        <div class="flex items-center gap-2">
          <NButton :loading="loading" size="small" @click="loadList">
            <template #icon>
              <RefreshCcw class="size-3.5" />
            </template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton size="small" type="primary" @click="openCreate">
            <template #icon>
              <Plus class="size-3.5" />
            </template>
            {{ $t('prompts.create') }}
          </NButton>
        </div>
      </section>

      <section class="rounded-xl border border-border bg-card p-3">
        <NDataTable
          v-if="items.length > 0"
          :columns="columns"
          :data="items"
          :loading="loading"
          :row-key="rowKey"
          :scroll-x="960"
        />
        <div
          v-else
          class="flex min-h-[280px] flex-col items-center justify-center gap-3"
        >
          <NEmpty :description="$t('prompts.empty')" />
          <NButton size="small" type="primary" @click="openCreate">
            {{ $t('prompts.create') }}
          </NButton>
        </div>
      </section>
    </div>

    <!-- 新建 / 编辑模板 -->
    <NModal
      v-model:show="showEdit"
      :title="editTitle"
      preset="card"
      class="w-[720px] max-w-[92vw]"
      :mask-closable="false"
    >
      <NForm label-placement="top">
        <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <NFormItem :label="$t('prompts.fieldName')" required>
            <NInput
              v-model:value="form.name"
              :maxlength="200"
              :placeholder="$t('prompts.fieldNamePlaceholder')"
            />
          </NFormItem>
          <NFormItem :label="$t('prompts.fieldCategory')">
            <NInput
              v-model:value="form.category"
              :maxlength="100"
              :placeholder="$t('prompts.fieldCategoryPlaceholder')"
            />
          </NFormItem>
          <NFormItem :label="$t('prompts.fieldVisibility')">
            <NSelect
              v-model:value="form.visibility"
              :options="VISIBILITY_OPTIONS"
            />
          </NFormItem>
        </div>

        <NFormItem :label="$t('prompts.fieldContent')" required>
          <NInput
            v-model:value="form.content"
            type="textarea"
            :autosize="{ minRows: 6, maxRows: 16 }"
            :placeholder="$t('prompts.fieldContentPlaceholder')"
          />
        </NFormItem>
        <p class="-mt-2 mb-3 text-xs text-muted-foreground">
          {{ $t('prompts.contentHint') }}
        </p>

        <div class="mb-2 flex items-center justify-between">
          <span class="text-sm font-medium text-foreground">
            {{ $t('prompts.fieldVariables') }}
          </span>
          <NButton size="tiny" @click="addVariable">
            {{ $t('prompts.addVariable') }}
          </NButton>
        </div>

        <div
          v-if="form.variables.length === 0"
          class="rounded-lg border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground"
        >
          {{ $t('prompts.noVariables') }}
        </div>

        <div v-else class="flex flex-col gap-2">
          <div
            v-for="(variable, index) in form.variables"
            :key="index"
            class="grid grid-cols-1 items-end gap-2 rounded-lg border border-border p-2 sm:grid-cols-[1.4fr_1fr_auto_1.2fr_1.2fr_auto]"
          >
            <NInput
              v-model:value="variable.name"
              size="small"
              :placeholder="$t('prompts.variableName')"
            />
            <NSelect
              v-model:value="variable.type"
              size="small"
              :options="VARIABLE_TYPE_OPTIONS"
            />
            <div class="flex items-center gap-1 px-1">
              <NSwitch v-model:value="variable.required" size="small" />
              <span class="text-xs text-muted-foreground">
                {{ $t('prompts.required') }}
              </span>
            </div>
            <NInput
              v-if="variable.type === 'ENUM'"
              v-model:value="variable.enumText"
              size="small"
              :placeholder="$t('prompts.enumPlaceholder')"
            />
            <NInput
              v-else
              v-model:value="variable.defaultValue"
              size="small"
              :placeholder="$t('prompts.defaultPlaceholder')"
            />
            <NButton size="tiny" type="error" quaternary @click="removeVariable(index)">
              {{ $t('common.actions.delete') }}
            </NButton>
          </div>
        </div>
      </NForm>

      <template #footer>
        <div class="flex justify-end gap-2">
          <NButton size="small" @click="showEdit = false">
            {{ $t('common.actions.cancel') }}
          </NButton>
          <NButton size="small" type="primary" :loading="saving" @click="submitForm">
            {{ $t('common.actions.save') }}
          </NButton>
        </div>
      </template>
    </NModal>

    <!-- 版本历史 -->
    <NModal
      v-model:show="showRevisions"
      :title="$t('prompts.revisionsTitle')"
      preset="card"
      class="w-[640px] max-w-[92vw]"
    >
      <NSpin :show="revisionsLoading">
        <div v-if="revisions.length > 0" class="flex flex-col gap-2">
          <div
            v-for="revision in revisions"
            :key="revision.id"
            class="rounded-lg border border-border p-3"
          >
            <div class="mb-2 flex items-center justify-between text-xs text-muted-foreground">
              <span>v{{ revision.revisionNo }}</span>
              <span>{{ formatRelativeTime(revision.createTime) }}</span>
            </div>
            <pre class="whitespace-pre-wrap break-words text-xs text-foreground">{{ revision.content }}</pre>
          </div>
        </div>
        <NEmpty v-else :description="$t('prompts.noRevisions')" />
      </NSpin>
    </NModal>

    <!-- 从模板创建应用 -->
    <NModal
      v-model:show="showInstantiate"
      :title="$t('prompts.instantiateTitle')"
      preset="card"
      class="w-[560px] max-w-[92vw]"
      :mask-closable="false"
    >
      <NForm label-placement="top">
        <NFormItem :label="$t('prompts.fieldName')">
          <NInput v-model:value="instantiateForm.name" :maxlength="255" />
        </NFormItem>
        <NFormItem :label="$t('prompts.fieldVisibility')">
          <NSelect
            v-model:value="instantiateForm.visibility"
            :options="VISIBILITY_OPTIONS"
          />
        </NFormItem>

        <NFormItem
          v-for="variable in instantiateVariables"
          :key="variable.name"
          :label="variable.name"
          :required="variable.required"
        >
          <NSelect
            v-if="variable.type === 'ENUM'"
            v-model:value="instantiateForm.values[variable.name]"
            :options="(variable.enum ?? []).map((item) => ({ label: item, value: item }))"
          />
          <NSwitch
            v-else-if="variable.type === 'BOOLEAN'"
            v-model:value="instantiateForm.values[variable.name]"
          />
          <NInput
            v-else
            v-model:value="instantiateForm.values[variable.name]"
            :placeholder="variable.type"
          />
        </NFormItem>
      </NForm>

      <template #footer>
        <div class="flex justify-end gap-2">
          <NButton size="small" @click="showInstantiate = false">
            {{ $t('common.actions.cancel') }}
          </NButton>
          <NButton size="small" type="primary" :loading="saving" @click="submitInstantiate">
            {{ $t('prompts.instantiate') }}
          </NButton>
        </div>
      </template>
    </NModal>
  </Page>
</template>
