<script lang="ts" setup>
import type { DataTableColumns } from 'naive-ui';

import type {
  A2APeerDTO,
  CustomToolDTO,
  OpenApiConnectorDTO,
} from '#/api/aigc/connector';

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
  NInputNumber,
  NModal,
  NSelect,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
} from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  createA2APeer,
  createCustomTool,
  createOpenApiConnector,
  deleteA2APeer,
  deleteCustomTool,
  deleteOpenApiConnector,
  discoverA2APeer,
  discoverOpenApiConnector,
  listA2APeers,
  listCustomTools,
  listOpenApiConnectors,
  testOpenApiConnector,
  updateCustomTool,
} from '#/api/aigc/connector';
import { formatRelativeTime } from '#/views/shared/aigc/time';

type TabKey = 'a2a' | 'custom' | 'openapi';

const activeTab = ref<TabKey>('openapi');
const loading = ref(false);
const saving = ref(false);

const openapi = ref<OpenApiConnectorDTO[]>([]);
const customTools = ref<CustomToolDTO[]>([]);
const peers = ref<A2APeerDTO[]>([]);

const HTTP_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'].map((value) => ({
  label: value,
  value,
}));

const EMPTY_SPEC = JSON.stringify(
  { openapi: '3.0.0', info: { title: '', version: '1.0.0' }, paths: {} },
  null,
  2,
);

// -- OpenAPI connectors ---------------------------------------------------------------
const showOpenapi = ref(false);
const openapiForm = reactive({
  baseUrl: '',
  enabled: true,
  name: '',
  specText: EMPTY_SPEC,
  timeoutSeconds: 30,
});

const openapiColumns = computed<DataTableColumns<OpenApiConnectorDTO>>(() => [
  { key: 'name', title: $t('connectors.openapi.columns.name'), minWidth: 160 },
  {
    key: 'baseUrl',
    title: $t('connectors.openapi.columns.baseUrl'),
    ellipsis: { tooltip: true },
    minWidth: 200,
  },
  {
    key: 'operations',
    title: $t('connectors.openapi.columns.operations'),
    width: 100,
    render: (row) => row.operations?.length ?? 0,
  },
  {
    key: 'status',
    title: $t('connectors.openapi.columns.status'),
    width: 110,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.status === 'READY' ? 'success' : 'default' },
        { default: () => row.status },
      ),
  },
  {
    key: 'enabled',
    title: $t('connectors.columns.enabled'),
    width: 90,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? $t('connectors.values.on') : $t('connectors.values.off')) },
      ),
  },
  {
    key: 'createTime',
    title: $t('connectors.columns.updatedAt'),
    width: 130,
    render: (row) => formatRelativeTime(row.updateTime),
  },
  {
    key: 'actions',
    title: $t('connectors.columns.actions'),
    align: 'right',
    width: 260,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => onDiscoverOpenapi(row) },
          { default: () => $t('connectors.openapi.discover') },
        ),
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => onTestOpenapi(row) },
          { default: () => $t('connectors.openapi.test') },
        ),
        h(
          NButton,
          {
            size: 'tiny',
            secondary: true,
            type: 'error',
            onClick: () => onDelete('openapi', row),
          },
          { default: () => $t('common.actions.delete') },
        ),
      ]),
  },
]);

// -- custom tools ---------------------------------------------------------------------
const showCustom = ref(false);
const editingCustomId = ref<null | string>(null);
const customForm = reactive({
  approvalRequired: false,
  description: '',
  enabled: true,
  httpMethod: 'GET',
  name: '',
  parametersText: '{}',
  timeoutSeconds: 30,
  urlTemplate: '',
});

const customColumns = computed<DataTableColumns<CustomToolDTO>>(() => [
  { key: 'name', title: $t('connectors.custom.columns.name'), minWidth: 150 },
  { key: 'httpMethod', title: $t('connectors.custom.columns.method'), width: 100 },
  {
    key: 'urlTemplate',
    title: $t('connectors.custom.columns.url'),
    ellipsis: { tooltip: true },
    minWidth: 220,
  },
  { key: 'toolName', title: $t('connectors.custom.columns.toolName'), width: 150 },
  {
    key: 'approvalRequired',
    title: $t('connectors.custom.columns.approval'),
    width: 110,
    render: (row) =>
      row.approvalRequired
        ? h(NTag, { bordered: false, size: 'small', type: 'warning' }, { default: () => $t('connectors.values.yes') })
        : h('span', { class: 'text-muted-foreground' }, $t('connectors.values.no')),
  },
  {
    key: 'enabled',
    title: $t('connectors.columns.enabled'),
    width: 90,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? $t('connectors.values.on') : $t('connectors.values.off')) },
      ),
  },
  {
    key: 'actions',
    title: $t('connectors.columns.actions'),
    align: 'right',
    width: 160,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => openEditCustom(row) },
          { default: () => $t('common.actions.edit') },
        ),
        h(
          NButton,
          {
            size: 'tiny',
            secondary: true,
            type: 'error',
            onClick: () => onDelete('custom', row),
          },
          { default: () => $t('common.actions.delete') },
        ),
      ]),
  },
]);

// -- A2A peers ------------------------------------------------------------------------
const showA2a = ref(false);
const a2aForm = reactive({
  allowedSkills: [] as string[],
  cardUrl: '',
  enabled: true,
  name: '',
  timeoutSeconds: 30,
});

const a2aColumns = computed<DataTableColumns<A2APeerDTO>>(() => [
  { key: 'name', title: $t('connectors.a2a.columns.name'), minWidth: 150 },
  {
    key: 'cardUrl',
    title: $t('connectors.a2a.columns.cardUrl'),
    ellipsis: { tooltip: true },
    minWidth: 220,
  },
  { key: 'protocolVersion', title: $t('connectors.a2a.columns.protocol'), width: 120 },
  {
    key: 'skills',
    title: $t('connectors.a2a.columns.skills'),
    width: 140,
    render: (row) => `${row.allowedSkills?.length ?? 0} / ${row.skills?.length ?? 0}`,
  },
  {
    key: 'status',
    title: $t('connectors.a2a.columns.status'),
    width: 110,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.status === 'READY' ? 'success' : 'default' },
        { default: () => row.status },
      ),
  },
  {
    key: 'enabled',
    title: $t('connectors.columns.enabled'),
    width: 90,
    render: (row) =>
      h(
        NTag,
        { bordered: false, size: 'small', type: row.enabled ? 'success' : 'default' },
        { default: () => (row.enabled ? $t('connectors.values.on') : $t('connectors.values.off')) },
      ),
  },
  {
    key: 'actions',
    title: $t('connectors.columns.actions'),
    align: 'right',
    width: 180,
    render: (row) =>
      h('div', { class: 'flex items-center justify-end gap-1' }, [
        h(
          NButton,
          { size: 'tiny', secondary: true, onClick: () => onDiscoverA2a(row) },
          { default: () => $t('connectors.a2a.discover') },
        ),
        h(
          NButton,
          {
            size: 'tiny',
            secondary: true,
            type: 'error',
            onClick: () => onDelete('a2a', row),
          },
          { default: () => $t('common.actions.delete') },
        ),
      ]),
  },
]);

async function loadAll() {
  loading.value = true;
  try {
    const [openapiList, customList, peerList] = await Promise.all([
      listOpenApiConnectors(),
      listCustomTools(),
      listA2APeers(),
    ]);
    openapi.value = openapiList;
    customTools.value = customList;
    peers.value = peerList;
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    loading.value = false;
  }
}

function resetOpenapiForm() {
  openapiForm.name = '';
  openapiForm.baseUrl = '';
  openapiForm.specText = EMPTY_SPEC;
  openapiForm.timeoutSeconds = 30;
  openapiForm.enabled = true;
}

function openCreateOpenapi() {
  resetOpenapiForm();
  showOpenapi.value = true;
}

async function submitOpenapi() {
  if (!openapiForm.name.trim() || !openapiForm.baseUrl.trim()) {
    message.warning($t('connectors.messages.required'));
    return;
  }
  let spec: Record<string, any>;
  try {
    spec = JSON.parse(openapiForm.specText || '{}');
  } catch {
    message.error($t('connectors.messages.invalidJson'));
    return;
  }
  saving.value = true;
  try {
    await createOpenApiConnector({
      baseUrl: openapiForm.baseUrl.trim(),
      enabled: openapiForm.enabled,
      name: openapiForm.name.trim(),
      spec,
      timeoutSeconds: openapiForm.timeoutSeconds,
    });
    showOpenapi.value = false;
    message.success($t('connectors.messages.created'));
    await loadAll();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

async function onDiscoverOpenapi(row: OpenApiConnectorDTO) {
  try {
    const result = await discoverOpenApiConnector(row.id);
    message.success(
      $t('connectors.openapi.discoverResult', {
        added: result.diff.added.length,
        changed: result.diff.changed.length,
        removed: result.diff.removed.length,
      }),
    );
    await loadAll();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

async function onTestOpenapi(row: OpenApiConnectorDTO) {
  try {
    const result = await testOpenApiConnector(row.id);
    message.info(
      result.ok
        ? $t('connectors.openapi.testOk', { ms: result.elapsedMs, status: result.statusCode })
        : $t('connectors.openapi.testFail', { status: result.statusCode }),
    );
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

function resetCustomForm() {
  editingCustomId.value = null;
  customForm.name = '';
  customForm.description = '';
  customForm.httpMethod = 'GET';
  customForm.urlTemplate = '';
  customForm.parametersText = '{}';
  customForm.timeoutSeconds = 30;
  customForm.approvalRequired = false;
  customForm.enabled = true;
}

function openCreateCustom() {
  resetCustomForm();
  showCustom.value = true;
}

function openEditCustom(row: CustomToolDTO) {
  editingCustomId.value = row.id;
  customForm.name = row.name;
  customForm.description = row.description ?? '';
  customForm.httpMethod = row.httpMethod;
  customForm.urlTemplate = row.urlTemplate;
  customForm.parametersText = JSON.stringify(row.parameters ?? {}, null, 2);
  customForm.timeoutSeconds = row.timeoutSeconds;
  customForm.approvalRequired = row.approvalRequired;
  customForm.enabled = row.enabled;
  showCustom.value = true;
}

async function submitCustom() {
  if (!customForm.name.trim() || !customForm.urlTemplate.trim()) {
    message.warning($t('connectors.messages.required'));
    return;
  }
  let parameters: Record<string, any>;
  try {
    parameters = JSON.parse(customForm.parametersText || '{}');
  } catch {
    message.error($t('connectors.messages.invalidJson'));
    return;
  }
  const payload = {
    approvalRequired: customForm.approvalRequired,
    description: customForm.description.trim() || undefined,
    enabled: customForm.enabled,
    httpMethod: customForm.httpMethod,
    name: customForm.name.trim(),
    parameters,
    timeoutSeconds: customForm.timeoutSeconds,
    urlTemplate: customForm.urlTemplate.trim(),
  };
  saving.value = true;
  try {
    if (editingCustomId.value) {
      await updateCustomTool(editingCustomId.value, payload);
    } else {
      await createCustomTool(payload);
    }
    showCustom.value = false;
    message.success($t('connectors.messages.saved'));
    await loadAll();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

function resetA2aForm() {
  a2aForm.name = '';
  a2aForm.cardUrl = '';
  a2aForm.allowedSkills = [];
  a2aForm.timeoutSeconds = 30;
  a2aForm.enabled = true;
}

function openCreateA2a() {
  resetA2aForm();
  showA2a.value = true;
}

async function submitA2a() {
  if (!a2aForm.name.trim() || !a2aForm.cardUrl.trim()) {
    message.warning($t('connectors.messages.required'));
    return;
  }
  saving.value = true;
  try {
    await createA2APeer({
      allowedSkills: a2aForm.allowedSkills,
      cardUrl: a2aForm.cardUrl.trim(),
      enabled: a2aForm.enabled,
      name: a2aForm.name.trim(),
      timeoutSeconds: a2aForm.timeoutSeconds,
    });
    showA2a.value = false;
    message.success($t('connectors.messages.created'));
    await loadAll();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

async function onDiscoverA2a(row: A2APeerDTO) {
  try {
    const result = await discoverA2APeer(row.id);
    message.success(
      $t('connectors.a2a.discoverResult', {
        count: result.skills.length,
        protocol: result.protocolVersion,
      }),
    );
    await loadAll();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

function onDelete(kind: TabKey, row: { id: string; name: string }) {
  dialog.warning({
    title: $t('connectors.messages.deleteTitle'),
    content: $t('connectors.messages.deleteConfirm', { name: row.name }),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      if (kind === 'openapi') {
        await deleteOpenApiConnector(row.id);
      } else if (kind === 'custom') {
        await deleteCustomTool(row.id);
      } else {
        await deleteA2APeer(row.id);
      }
      message.success($t('connectors.messages.deleted'));
      await loadAll();
    },
  });
}

onMounted(() => {
  void loadAll();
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
            {{ $t('connectors.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('connectors.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NButton size="small" :loading="loading" @click="loadAll">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
          <NButton
            v-if="activeTab === 'openapi'"
            size="small"
            type="primary"
            @click="openCreateOpenapi"
          >
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('connectors.openapi.create') }}
          </NButton>
          <NButton
            v-else-if="activeTab === 'custom'"
            size="small"
            type="primary"
            @click="openCreateCustom"
          >
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('connectors.custom.create') }}
          </NButton>
          <NButton v-else size="small" type="primary" @click="openCreateA2a">
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('connectors.a2a.create') }}
          </NButton>
        </div>
      </div>

      <div class="rounded-xl border border-border bg-card p-4">
        <NTabs v-model:value="activeTab" type="line" animated>
          <NTabPane name="openapi" :tab="$t('connectors.openapi.tab')">
            <NDataTable
              :columns="openapiColumns"
              :data="openapi"
              :loading="loading"
              :row-key="(row: OpenApiConnectorDTO) => row.id"
              :scroll-x="1100"
              size="small"
            />
          </NTabPane>
          <NTabPane name="custom" :tab="$t('connectors.custom.tab')">
            <NDataTable
              :columns="customColumns"
              :data="customTools"
              :loading="loading"
              :row-key="(row: CustomToolDTO) => row.id"
              :scroll-x="1000"
              size="small"
            />
          </NTabPane>
          <NTabPane name="a2a" :tab="$t('connectors.a2a.tab')">
            <NDataTable
              :columns="a2aColumns"
              :data="peers"
              :loading="loading"
              :row-key="(row: A2APeerDTO) => row.id"
              :scroll-x="1000"
              size="small"
            />
          </NTabPane>
        </NTabs>
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showOpenapi"
    preset="card"
    class="w-[680px] max-w-[92vw]"
    :title="$t('connectors.openapi.create')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('connectors.openapi.columns.name')" required>
        <NInput v-model:value="openapiForm.name" :maxlength="120" />
      </NFormItem>
      <NFormItem :label="$t('connectors.openapi.columns.baseUrl')" required>
        <NInput v-model:value="openapiForm.baseUrl" placeholder="https://api.example.com" />
      </NFormItem>
      <NFormItem :label="$t('connectors.openapi.spec')">
        <NInput
          v-model:value="openapiForm.specText"
          type="textarea"
          class="font-mono"
          :autosize="{ minRows: 10, maxRows: 22 }"
        />
      </NFormItem>
      <div class="flex items-center gap-6">
        <NFormItem :label="$t('connectors.fields.timeout')">
          <NInputNumber v-model:value="openapiForm.timeoutSeconds" :min="1" :max="600" class="w-32" />
        </NFormItem>
        <NFormItem :label="$t('connectors.columns.enabled')">
          <NSwitch v-model:value="openapiForm.enabled" />
        </NFormItem>
      </div>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showOpenapi = false">{{ $t('common.actions.cancel') }}</NButton>
        <NButton size="small" type="primary" :loading="saving" @click="submitOpenapi">
          <template #icon><Check class="size-3.5" /></template>
          {{ $t('common.actions.save') }}
        </NButton>
      </div>
    </template>
  </NModal>

  <NModal
    v-model:show="showCustom"
    preset="card"
    class="w-[680px] max-w-[92vw]"
    :title="editingCustomId ? $t('common.actions.edit') : $t('connectors.custom.create')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('connectors.custom.columns.name')" required>
        <NInput v-model:value="customForm.name" :maxlength="120" />
      </NFormItem>
      <NFormItem :label="$t('connectors.custom.description')">
        <NInput v-model:value="customForm.description" type="textarea" :autosize="{ minRows: 2, maxRows: 4 }" />
      </NFormItem>
      <div class="flex items-center gap-4">
        <NFormItem :label="$t('connectors.custom.columns.method')">
          <NSelect v-model:value="customForm.httpMethod" :options="HTTP_METHODS" class="w-28" />
        </NFormItem>
        <NFormItem :label="$t('connectors.custom.columns.url')" class="flex-1" required>
          <NInput v-model:value="customForm.urlTemplate" placeholder="https://api.example.com/items/{id}" />
        </NFormItem>
      </div>
      <NFormItem :label="$t('connectors.custom.parameters')">
        <NInput
          v-model:value="customForm.parametersText"
          type="textarea"
          class="font-mono"
          :autosize="{ minRows: 5, maxRows: 14 }"
        />
      </NFormItem>
      <div class="flex flex-wrap items-center gap-6">
        <NFormItem :label="$t('connectors.fields.timeout')">
          <NInputNumber v-model:value="customForm.timeoutSeconds" :min="1" :max="600" class="w-32" />
        </NFormItem>
        <NFormItem :label="$t('connectors.custom.columns.approval')">
          <NSwitch v-model:value="customForm.approvalRequired" />
        </NFormItem>
        <NFormItem :label="$t('connectors.columns.enabled')">
          <NSwitch v-model:value="customForm.enabled" />
        </NFormItem>
      </div>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showCustom = false">{{ $t('common.actions.cancel') }}</NButton>
        <NButton size="small" type="primary" :loading="saving" @click="submitCustom">
          <template #icon><Check class="size-3.5" /></template>
          {{ $t('common.actions.save') }}
        </NButton>
      </div>
    </template>
  </NModal>

  <NModal
    v-model:show="showA2a"
    preset="card"
    class="w-[640px] max-w-[92vw]"
    :title="$t('connectors.a2a.create')"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('connectors.a2a.columns.name')" required>
        <NInput v-model:value="a2aForm.name" :maxlength="120" />
      </NFormItem>
      <NFormItem :label="$t('connectors.a2a.columns.cardUrl')" required>
        <NInput v-model:value="a2aForm.cardUrl" placeholder="https://peer.example.com/.well-known/agent.json" />
      </NFormItem>
      <NFormItem :label="$t('connectors.a2a.allowedSkills')">
        <NSelect
          v-model:value="a2aForm.allowedSkills"
          multiple
          filterable
          tag
          :options="[]"
          :placeholder="$t('connectors.a2a.allowedSkillsHint')"
        />
      </NFormItem>
      <div class="flex items-center gap-6">
        <NFormItem :label="$t('connectors.fields.timeout')">
          <NInputNumber v-model:value="a2aForm.timeoutSeconds" :min="1" :max="600" class="w-32" />
        </NFormItem>
        <NFormItem :label="$t('connectors.columns.enabled')">
          <NSwitch v-model:value="a2aForm.enabled" />
        </NFormItem>
      </div>
    </NForm>
    <template #footer>
      <div class="flex justify-end gap-2">
        <NButton size="small" @click="showA2a = false">{{ $t('common.actions.cancel') }}</NButton>
        <NButton size="small" type="primary" :loading="saving" @click="submitA2a">
          <template #icon><Check class="size-3.5" /></template>
          {{ $t('common.actions.save') }}
        </NButton>
      </div>
    </template>
  </NModal>
</template>
