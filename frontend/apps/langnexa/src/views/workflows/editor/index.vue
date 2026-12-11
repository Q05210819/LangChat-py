<script lang="ts" setup>
import type {
  WorkflowDefinition,
  WorkflowDTO,
  WorkflowValidationIssue,
} from '#/api/aigc/workflow';

import { computed, onMounted, reactive, ref, watch } from 'vue';

import { Page } from '@vben/common-ui';
import { Check, Minus, Plus, RefreshCcw, Save, Trash2 } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NDivider,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NTag,
} from 'naive-ui';

import { dialog, message } from '#/adapter/naive';
import {
  createWorkflow,
  deleteWorkflow,
  getWorkflow,
  listWorkflows,
  publishWorkflow,
  testRunWorkflow,
  updateWorkflow,
  validateWorkflow,
} from '#/api/aigc/workflow';
import { useAigcLookups } from '#/views/shared/aigc/lookups';

type NodeType =
  | 'approval'
  | 'condition'
  | 'end'
  | 'model'
  | 'retrieve'
  | 'start'
  | 'subAgent'
  | 'tool';

interface CanvasNode {
  config: Record<string, any>;
  id: string;
  label?: string;
  type: NodeType;
}

interface CanvasEdge {
  from: { nodeId: string; port: string };
  id: string;
  to: { nodeId: string; port: string };
}

interface Position {
  x: number;
  y: number;
}

const NODE_WIDTH = 190;
const NODE_HEIGHT = 88;
const CANVAS_MIN_WIDTH = 1400;
const CANVAS_MIN_HEIGHT = 860;
const ZOOM_MIN = 0.4;
const ZOOM_MAX = 1.6;
const ZOOM_STEP = 0.1;
const NODE_DRAG_MIME = 'application/x-langnexa-node';

const NODE_TYPES: { labelKey: string; value: NodeType }[] = [
  { labelKey: 'workflows.nodeType.model', value: 'model' },
  { labelKey: 'workflows.nodeType.retrieve', value: 'retrieve' },
  { labelKey: 'workflows.nodeType.tool', value: 'tool' },
  { labelKey: 'workflows.nodeType.condition', value: 'condition' },
  { labelKey: 'workflows.nodeType.subAgent', value: 'subAgent' },
  { labelKey: 'workflows.nodeType.approval', value: 'approval' },
  { labelKey: 'workflows.nodeType.end', value: 'end' },
];

const INPUT_PORTS: Record<NodeType, string[]> = {
  approval: ['input'],
  condition: ['input'],
  end: ['input'],
  model: ['input'],
  retrieve: ['input'],
  start: [],
  subAgent: ['input'],
  tool: ['input'],
};

const OUTPUT_PORTS: Record<NodeType, string[]> = {
  approval: ['approved', 'rejected'],
  condition: ['true', 'false'],
  end: [],
  model: ['result'],
  retrieve: ['hits'],
  start: ['main'],
  subAgent: ['result'],
  tool: ['result'],
};

const OPERATORS = [
  'eq',
  'ne',
  'gt',
  'gte',
  'lt',
  'lte',
  'in',
  'not_in',
  'contains',
  'is_null',
];

const JSON_KEYS = [
  'inputBindings',
  'outputSchema',
  'expression',
  'inputSchema',
  'retrievalProfile',
];

const { loadLookups, lookups } = useAigcLookups({ knowledges: true });

const loading = ref(false);
const saving = ref(false);
const running = ref(false);
const workflows = ref<WorkflowDTO[]>([]);
const selectedId = ref<null | string>(null);
const definition = ref<WorkflowDefinition>(emptyDefinition());
const positions = ref<Record<string, Position>>({});
const selectedNodeId = ref<null | string>(null);
const issues = ref<WorkflowValidationIssue[]>([]);
const runLog = ref<string[]>([]);
const showCreate = ref(false);
const createForm = reactive({ name: '', description: '' });

const canvasRef = ref<HTMLElement | null>(null);
const jsonBuffers = reactive<Record<string, string>>({});

const dragState = reactive<{
  grabX: number;
  grabY: number;
  nodeId: null | string;
}>({ nodeId: null, grabX: 0, grabY: 0 });

const pendingPort = ref<null | { nodeId: string; port: string }>(null);
const zoom = ref(1);

const nodes = computed<CanvasNode[]>(
  () => (definition.value?.nodes ?? []) as CanvasNode[],
);
const edges = computed<CanvasEdge[]>(
  () => (definition.value?.edges ?? []) as CanvasEdge[],
);
const variables = computed<any[]>(
  () => (definition.value?.variables ?? []) as any[],
);

const selectedWorkflow = computed(
  () => workflows.value.find((item) => item.id === selectedId.value) ?? null,
);

const selectedNode = computed<CanvasNode | null>(
  () => nodes.value.find((node) => node.id === selectedNodeId.value) ?? null,
);

const activeId = computed(() => selectedNode.value?.id ?? '');
const activeConfig = computed<Record<string, any>>(
  () => selectedNode.value?.config ?? {},
);
const activeExpression = computed<Record<string, any>>(
  () => (activeConfig.value.expression ?? {}) as Record<string, any>,
);

const canvasSize = computed(() => {
  let maxX = CANVAS_MIN_WIDTH;
  let maxY = CANVAS_MIN_HEIGHT;
  for (const pos of Object.values(positions.value)) {
    maxX = Math.max(maxX, pos.x + NODE_WIDTH + 240);
    maxY = Math.max(maxY, pos.y + NODE_HEIGHT + 240);
  }
  return { height: maxY, width: maxX };
});

const canvasScaledSize = computed(() => ({
  height: canvasSize.value.height * zoom.value,
  width: canvasSize.value.width * zoom.value,
}));

function clampZoom(value: number) {
  const rounded = Math.round(value * 100) / 100;
  return Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, rounded));
}

function zoomIn() {
  zoom.value = clampZoom(zoom.value + ZOOM_STEP);
}

function zoomOut() {
  zoom.value = clampZoom(zoom.value - ZOOM_STEP);
}

function resetZoom() {
  zoom.value = 1;
}

function onCanvasWheel(event: WheelEvent) {
  if (!event.ctrlKey && !event.metaKey) {
    return;
  }
  event.preventDefault();
  zoom.value = clampZoom(
    zoom.value + (event.deltaY > 0 ? -ZOOM_STEP : ZOOM_STEP),
  );
}

function canvasPoint(event: MouseEvent) {
  const el = canvasRef.value;
  if (!el) {
    return { x: 0, y: 0 };
  }
  const rect = el.getBoundingClientRect();
  return {
    x: (event.clientX - rect.left + el.scrollLeft) / zoom.value,
    y: (event.clientY - rect.top + el.scrollTop) / zoom.value,
  };
}

function onToolbarDragStart(event: DragEvent, type: NodeType) {
  if (!event.dataTransfer) {
    return;
  }
  event.dataTransfer.effectAllowed = 'copy';
  event.dataTransfer.setData(NODE_DRAG_MIME, type);
  event.dataTransfer.setData('text/plain', type);
}

function onCanvasDragOver(event: DragEvent) {
  if (
    event.dataTransfer &&
    Array.from(event.dataTransfer.types).includes(NODE_DRAG_MIME)
  ) {
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
  }
}

function onCanvasDrop(event: DragEvent) {
  const type = event.dataTransfer?.getData(NODE_DRAG_MIME) as NodeType;
  if (!NODE_TYPES.some((item) => item.value === type)) {
    return;
  }
  event.preventDefault();
  const point = canvasPoint(event);
  addNode(type, {
    x: Math.max(0, point.x - NODE_WIDTH / 2),
    y: Math.max(0, point.y - NODE_HEIGHT / 2),
  });
}

function emptyDefinition(): WorkflowDefinition {
  return {
    schemaVersion: 1,
    variables: [],
    nodes: [
      {
        id: 'start',
        type: 'start',
        label: $t('workflows.nodeType.start'),
        config: {},
      },
      {
        id: 'end',
        type: 'end',
        label: $t('workflows.nodeType.end'),
        config: { inputBinding: 'nodes.start.main' },
      },
    ],
    edges: [
      {
        id: 'edge_start_end',
        from: { nodeId: 'start', port: 'main' },
        to: { nodeId: 'end', port: 'input' },
      },
    ],
  };
}

function defaultConfig(type: NodeType): Record<string, any> {
  switch (type) {
    case 'end': {
      return { inputBinding: '' };
    }
    case 'model': {
      return { routeScene: 'default', prompt: '', inputBindings: {} };
    }
    case 'retrieve': {
      return { knowledgeIds: [], queryBinding: '', topK: 5 };
    }
    case 'tool': {
      return { toolId: '', inputBindings: {} };
    }
    case 'condition': {
      return { expression: { path: '', op: 'eq', value: '' } };
    }
    case 'subAgent': {
      return { agentRevisionId: '', inputBindings: {}, maxSteps: 10 };
    }
    case 'approval': {
      return {
        title: '',
        instructions: '',
        inputSchema: {},
        timeoutSeconds: 3600,
      };
    }
    default: {
      return {};
    }
  }
}

function labelKeyForType(type: NodeType) {
  const map: Record<NodeType, string> = {
    approval: 'workflows.nodeType.approval',
    condition: 'workflows.nodeType.condition',
    end: 'workflows.nodeType.end',
    model: 'workflows.nodeType.model',
    retrieve: 'workflows.nodeType.retrieve',
    start: 'workflows.nodeType.start',
    subAgent: 'workflows.nodeType.subAgent',
    tool: 'workflows.nodeType.tool',
  };
  return map[type];
}

function autoLayout(list: CanvasNode[]) {
  const next: Record<string, Position> = {};
  let index = 0;
  for (const node of list) {
    const existing = positions.value[node.id];
    if (existing) {
      next[node.id] = existing;
      continue;
    }
    if (node.type === 'start') {
      next[node.id] = { x: 60, y: 360 };
    } else if (node.type === 'end') {
      next[node.id] = { x: 900, y: 360 };
    } else {
      next[node.id] = { x: 360, y: 160 + index * 120 };
      index += 1;
    }
  }
  positions.value = next;
}

async function loadWorkflows() {
  loading.value = true;
  try {
    workflows.value = await listWorkflows();
  } finally {
    loading.value = false;
  }
}

async function selectWorkflow(id: string) {
  const dto = await getWorkflow(id);
  selectedId.value = id;
  definition.value = dto.definition ?? emptyDefinition();
  issues.value = [];
  runLog.value = [];
  selectedNodeId.value = null;
  positions.value = {};
  autoLayout(nodes.value);
}

function createNodeId(type: NodeType) {
  let suffix = 1;
  let id = `${type}_${suffix}`;
  const taken = new Set(nodes.value.map((node) => node.id));
  while (taken.has(id)) {
    suffix += 1;
    id = `${type}_${suffix}`;
  }
  return id;
}

function addNode(type: NodeType, at?: Position) {
  const id = createNodeId(type);
  const index = nodes.value.length;
  const node: CanvasNode = {
    id,
    type,
    label: $t(labelKeyForType(type)),
    config: defaultConfig(type),
  };
  (definition.value.nodes as CanvasNode[]).push(node);
  positions.value[id] = at ?? {
    x: 320 + (index % 4) * 60,
    y: 120 + (index % 6) * 70,
  };
  selectedNodeId.value = id;
}

function removeNode(id: string) {
  definition.value.nodes = nodes.value.filter((node) => node.id !== id);
  definition.value.edges = edges.value.filter(
    (edge) => edge.from.nodeId !== id && edge.to.nodeId !== id,
  );
  delete positions.value[id];
  if (selectedNodeId.value === id) {
    selectedNodeId.value = null;
  }
}

function onLabelInput(value: string) {
  if (selectedNode.value) {
    selectedNode.value.label = value;
  }
}

function beginConnect(nodeId: string, port: string) {
  pendingPort.value = { nodeId, port };
  message.info($t('workflows.canvas.pickTarget'));
}

function finishConnect(nodeId: string) {
  const pending = pendingPort.value;
  if (!pending) {
    return;
  }
  if (pending.nodeId === nodeId) {
    pendingPort.value = null;
    return;
  }
  const duplicate = edges.value.some(
    (edge) =>
      edge.from.nodeId === pending.nodeId &&
      edge.from.port === pending.port &&
      edge.to.nodeId === nodeId,
  );
  if (duplicate) {
    pendingPort.value = null;
    return;
  }
  const id = `edge_${pending.nodeId}_${pending.port}_${nodeId}_${Date.now().toString(36)}`;
  (definition.value.edges as CanvasEdge[]).push({
    id,
    from: { nodeId: pending.nodeId, port: pending.port },
    to: { nodeId, port: 'input' },
  });
  pendingPort.value = null;
}

function cancelConnect() {
  pendingPort.value = null;
}

function outputPortY(node: CanvasNode, port: string) {
  const pos = positions.value[node.id];
  const ports = OUTPUT_PORTS[node.type];
  if (!pos) {
    return 0;
  }
  const index = ports.indexOf(port);
  const step = NODE_HEIGHT / (ports.length + 1);
  return pos.y + step * (index + 1);
}

function edgePath(edge: CanvasEdge) {
  const from = positions.value[edge.from.nodeId];
  const to = positions.value[edge.to.nodeId];
  const sourceNode = nodes.value.find((node) => node.id === edge.from.nodeId);
  if (!from || !to || !sourceNode) {
    return '';
  }
  const x1 = from.x + NODE_WIDTH;
  const y1 = outputPortY(sourceNode, edge.from.port);
  const x2 = to.x;
  const y2 = to.y + NODE_HEIGHT / 2;
  const mid = Math.max(60, Math.abs(x2 - x1) / 2);
  return `M ${x1} ${y1} C ${x1 + mid} ${y1}, ${x2 - mid} ${y2}, ${x2} ${y2}`;
}

function onNodePointerDown(event: PointerEvent, nodeId: string) {
  if (event.button !== 0 || !canvasRef.value) {
    return;
  }
  if ((event.target as HTMLElement).closest('button')) {
    return;
  }
  const pos = positions.value[nodeId];
  if (!pos) {
    return;
  }
  selectedNodeId.value = nodeId;
  const point = canvasPoint(event);
  dragState.nodeId = nodeId;
  dragState.grabX = point.x - pos.x;
  dragState.grabY = point.y - pos.y;
  window.addEventListener('pointermove', onPointerMove);
  window.addEventListener('pointerup', onPointerUp);
  event.preventDefault();
}

function onPointerMove(event: PointerEvent) {
  if (!dragState.nodeId) {
    return;
  }
  const point = canvasPoint(event);
  positions.value[dragState.nodeId] = {
    x: Math.max(0, point.x - dragState.grabX),
    y: Math.max(0, point.y - dragState.grabY),
  };
}

function onPointerUp() {
  dragState.nodeId = null;
  window.removeEventListener('pointermove', onPointerMove);
  window.removeEventListener('pointerup', onPointerUp);
}

function bufferKey(id: string, key: string) {
  return `${id}:${key}`;
}

function refreshJsonBuffers(node: CanvasNode | null) {
  if (!node) {
    return;
  }
  for (const key of JSON_KEYS) {
    if (key in (node.config ?? {})) {
      jsonBuffers[bufferKey(node.id, key)] = JSON.stringify(
        node.config[key] ?? {},
        null,
        2,
      );
    }
  }
}

function jsonValue(config: Record<string, any>, id: string, key: string) {
  const k = bufferKey(id, key);
  return k in jsonBuffers
    ? jsonBuffers[k]
    : JSON.stringify(config?.[key] ?? {}, null, 2);
}

function onJsonInput(
  config: Record<string, any>,
  id: string,
  key: string,
  value: string,
) {
  jsonBuffers[bufferKey(id, key)] = value;
  try {
    config[key] = value.trim() === '' ? {} : JSON.parse(value);
  } catch {
    // 保留原始文本，等待用户修正为合法 JSON。
  }
}

watch(selectedNode, (node) => {
  refreshJsonBuffers(node);
});

async function save() {
  const workflow = selectedWorkflow.value;
  if (!workflow?.id) {
    return;
  }
  saving.value = true;
  try {
    await updateWorkflow(workflow.id, {
      name: workflow.name,
      description: workflow.description ?? undefined,
      definition: definition.value,
    });
    message.success($t('workflows.messages.saved'));
    await loadWorkflows();
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

async function validate() {
  const workflow = selectedWorkflow.value;
  if (!workflow?.id) {
    return;
  }
  issues.value = [];
  try {
    const result = await validateWorkflow(workflow.id, {
      definition: definition.value,
    });
    issues.value = result.errors ?? [];
    if (result.valid) {
      message.success($t('workflows.messages.valid'));
    }
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

async function publish() {
  const workflow = selectedWorkflow.value;
  if (!workflow?.id || !workflow.currentRevisionId) {
    message.warning($t('workflows.messages.saveFirst'));
    return;
  }
  try {
    await publishWorkflow(workflow.id, workflow.currentRevisionId);
    message.success($t('workflows.messages.published'));
    await loadWorkflows();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

async function runTest() {
  const workflow = selectedWorkflow.value;
  if (!workflow?.id) {
    return;
  }
  running.value = true;
  runLog.value = [];
  try {
    await testRunWorkflow(
      workflow.id,
      { stream: true, variables: {} },
      (event) => {
        const delta = (event.payload as any)?.choices?.[0]?.delta;
        const content = delta?.content ?? '';
        const detailEvent = delta?.event;
        const suffix = content
          ? String(content)
          : detailEvent?.message
            ? String(detailEvent.message)
            : detailEvent?.name
              ? String(detailEvent.name)
              : '';
        runLog.value.push(
          `[${event.eventType ?? 'event'}]${suffix ? ` ${suffix}` : ''}`,
        );
      },
    );
    message.success($t('workflows.messages.runFinished'));
  } catch (error) {
    message.error(
      $t('workflows.messages.runFailed', {
        message: (error as Error)?.message || $t('errors.unknown'),
      }),
    );
  } finally {
    running.value = false;
  }
}

function openCreate() {
  createForm.name = '';
  createForm.description = '';
  showCreate.value = true;
}

async function submitCreate() {
  if (!createForm.name.trim()) {
    message.warning($t('workflows.messages.nameRequired'));
    return;
  }
  saving.value = true;
  try {
    const created = await createWorkflow({
      name: createForm.name.trim(),
      description: createForm.description.trim() || undefined,
      definition: emptyDefinition(),
    });
    showCreate.value = false;
    message.success($t('workflows.messages.created'));
    await loadWorkflows();
    if (created?.id) {
      await selectWorkflow(created.id);
    }
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    saving.value = false;
  }
}

function confirmRemove(workflow: WorkflowDTO) {
  dialog.warning({
    title: $t('workflows.deleteTitle'),
    content: $t('workflows.deleteConfirm', { name: workflow.name }),
    positiveText: $t('common.actions.confirm'),
    negativeText: $t('common.actions.cancel'),
    onPositiveClick: async () => {
      if (!workflow.id) {
        return;
      }
      await deleteWorkflow(workflow.id);
      message.success($t('workflows.messages.deleted'));
      if (selectedId.value === workflow.id) {
        selectedId.value = null;
      }
      await loadWorkflows();
    },
  });
}

function knowledgeOptions() {
  return lookups.value.knowledges.map((item) => ({
    label: item.label,
    value: item.value,
  }));
}

onMounted(async () => {
  await Promise.all([loadLookups(), loadWorkflows()]);
});
</script>

<template>
  <Page>
    <div class="flex h-full min-h-full w-full flex-col gap-2">
      <div
        class="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 lg:flex-row lg:items-center lg:justify-between"
      >
        <div>
          <div class="text-lg font-semibold text-foreground">
            {{ $t('workflows.title') }}
          </div>
          <div class="mt-1 text-sm text-muted-foreground">
            {{ $t('workflows.description') }}
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <NButton size="small" type="primary" @click="openCreate">
            <template #icon><Plus class="size-3.5" /></template>
            {{ $t('workflows.create') }}
          </NButton>
          <NButton size="small" :loading="loading" @click="loadWorkflows">
            <template #icon><RefreshCcw class="size-3.5" /></template>
            {{ $t('common.actions.refresh') }}
          </NButton>
        </div>
      </div>

      <div class="flex min-h-0 flex-1 gap-2 max-lg:flex-col">
        <!-- 工作流列表 -->
        <div
          class="flex w-60 shrink-0 flex-col gap-2 overflow-y-auto rounded-xl border border-border bg-card p-2"
        >
          <div
            class="px-1 text-xs font-semibold uppercase text-muted-foreground"
          >
            {{ $t('workflows.listTitle') }}
          </div>
          <div
            v-if="workflows.length === 0"
            class="px-2 py-6 text-center text-xs text-muted-foreground"
          >
            {{ $t('workflows.empty') }}
          </div>
          <button
            v-for="item in workflows"
            :key="item.id"
            class="flex cursor-pointer flex-col gap-1 rounded-lg border p-2 text-left transition-colors"
            :class="
              selectedId === item.id
                ? 'border-primary/40 bg-primary/10'
                : 'border-transparent hover:bg-muted/40'
            "
            type="button"
            @click="selectWorkflow(item.id)"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="truncate text-sm font-medium text-foreground">
                {{ item.name }}
              </span>
              <NTag size="tiny" :bordered="false">
                {{ item.status ?? 'DRAFT' }}
              </NTag>
            </div>
            <div class="flex items-center justify-between">
              <span class="truncate text-[11px] text-muted-foreground">
                {{ item.description || $t('common.empty.noDescription') }}
              </span>
              <NButton
                size="tiny"
                quaternary
                type="error"
                @click.stop="confirmRemove(item)"
              >
                <template #icon><Trash2 class="size-3.5" /></template>
              </NButton>
            </div>
          </button>
        </div>

        <!-- 画布 -->
        <div
          class="relative min-h-[480px] flex-1 overflow-hidden rounded-xl border border-border bg-card"
        >
          <div
            v-if="!selectedWorkflow"
            class="flex h-full min-h-[440px] items-center justify-center"
          >
            <NEmpty :description="$t('workflows.selectHint')" />
          </div>
          <template v-else>
            <div
              class="absolute inset-x-0 top-0 z-10 flex flex-wrap items-center gap-1.5 border-b border-border bg-card/95 px-2 py-2 backdrop-blur"
            >
              <span
                v-for="nodeType in NODE_TYPES"
                :key="nodeType.value"
                class="inline-flex cursor-grab"
                draggable="true"
                @dragstart="onToolbarDragStart($event, nodeType.value)"
              >
                <NButton size="tiny" secondary @click="addNode(nodeType.value)">
                  <template #icon><Plus class="size-3" /></template>
                  {{ $t(nodeType.labelKey) }}
                </NButton>
              </span>
              <div class="ml-auto flex items-center gap-1.5">
                <NButton
                  size="tiny"
                  quaternary
                  :disabled="zoom <= ZOOM_MIN"
                  :title="$t('workflows.canvas.zoomOut')"
                  @click="zoomOut"
                >
                  <template #icon><Minus class="size-3.5" /></template>
                </NButton>
                <NButton
                  size="tiny"
                  quaternary
                  :title="$t('workflows.canvas.zoomReset')"
                  @click="resetZoom"
                >
                  {{ Math.round(zoom * 100) }}%
                </NButton>
                <NButton
                  size="tiny"
                  quaternary
                  :disabled="zoom >= ZOOM_MAX"
                  :title="$t('workflows.canvas.zoomIn')"
                  @click="zoomIn"
                >
                  <template #icon><Plus class="size-3.5" /></template>
                </NButton>
                <NButton size="tiny" @click="validate">
                  <template #icon><Check class="size-3.5" /></template>
                  {{ $t('workflows.validate') }}
                </NButton>
                <NButton
                  size="tiny"
                  type="primary"
                  :loading="saving"
                  @click="save"
                >
                  <template #icon><Save class="size-3.5" /></template>
                  {{ $t('common.actions.save') }}
                </NButton>
                <NButton size="tiny" @click="publish">
                  {{ $t('workflows.publish') }}
                </NButton>
                <NButton
                  size="tiny"
                  type="primary"
                  ghost
                  :loading="running"
                  @click="runTest"
                >
                  {{ $t('workflows.runTest') }}
                </NButton>
              </div>
            </div>

            <div
              ref="canvasRef"
              class="absolute bottom-0 left-0 right-0 top-[52px] overflow-auto"
              @click.self="cancelConnect"
              @dragover="onCanvasDragOver"
              @drop="onCanvasDrop"
              @wheel="onCanvasWheel"
            >
              <div
                class="relative"
                :style="{
                  height: `${canvasScaledSize.height}px`,
                  width: `${canvasScaledSize.width}px`,
                }"
              >
                <div
                  class="relative origin-top-left"
                  :style="{
                    height: `${canvasSize.height}px`,
                    width: `${canvasSize.width}px`,
                    transform: `scale(${zoom})`,
                  }"
                  @click.self="cancelConnect"
                >
                <svg
                  class="pointer-events-none absolute inset-0 text-primary/50"
                  :height="canvasSize.height"
                  :width="canvasSize.width"
                >
                  <path
                    v-for="edge in edges"
                    :key="edge.id"
                    :d="edgePath(edge)"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="2"
                  />
                </svg>

                <div
                  v-for="node in nodes"
                  :key="node.id"
                  class="absolute select-none rounded-lg border bg-card shadow-sm transition-shadow"
                  :class="
                    selectedNodeId === node.id
                      ? 'border-primary ring-2 ring-primary/30'
                      : 'border-border'
                  "
                  :style="{
                    height: `${NODE_HEIGHT}px`,
                    left: `${positions[node.id]?.x ?? 0}px`,
                    top: `${positions[node.id]?.y ?? 0}px`,
                    width: `${NODE_WIDTH}px`,
                  }"
                  @pointerdown="onNodePointerDown($event, node.id)"
                >
                  <div
                    class="flex cursor-move items-center justify-between gap-1 rounded-t-lg border-b border-border bg-muted/30 px-2 py-1.5"
                  >
                    <span
                      class="truncate text-xs font-semibold text-foreground"
                    >
                      {{ node.label || node.id }}
                    </span>
                    <span
                      class="rounded bg-primary/10 px-1 text-[10px] text-primary"
                    >
                      {{ node.type }}
                    </span>
                  </div>
                  <div class="px-2 py-1 text-[11px] text-muted-foreground">
                    <span class="font-mono">{{ node.id }}</span>
                  </div>

                  <!-- 输入端口 -->
                  <button
                    v-if="INPUT_PORTS[node.type].length > 0"
                    class="absolute -left-2 top-1/2 size-3.5 -translate-y-1/2 cursor-crosshair rounded-full border-2 border-primary bg-card"
                    :class="pendingPort ? 'ring-2 ring-primary/40' : ''"
                    type="button"
                    @click.stop="finishConnect(node.id)"
                  ></button>

                  <!-- 输出端口 -->
                  <button
                    v-for="port in OUTPUT_PORTS[node.type]"
                    :key="port"
                    class="absolute -right-2 size-3.5 cursor-crosshair rounded-full border-2 border-info bg-card"
                    :class="
                      pendingPort?.nodeId === node.id &&
                      pendingPort?.port === port
                        ? 'ring-2 ring-info/50'
                        : ''
                    "
                    :style="{ top: `${outputPortY(node, port)}px` }"
                    :title="port"
                    type="button"
                    @click.stop="beginConnect(node.id, port)"
                  ></button>
                </div>
              </div>
              </div>
            </div>
          </template>
        </div>

        <!-- 节点配置 -->
        <div
          class="flex w-80 shrink-0 flex-col gap-2 overflow-y-auto rounded-xl border border-border bg-card p-3"
        >
          <div class="flex items-center justify-between">
            <span
              class="text-xs font-semibold uppercase text-muted-foreground"
            >
              {{ $t('workflows.configTitle') }}
            </span>
            <NButton
              v-if="selectedNode && selectedNode.type !== 'start'"
              size="tiny"
              type="error"
              quaternary
              @click="removeNode(activeId)"
            >
              {{ $t('common.actions.delete') }}
            </NButton>
          </div>

          <NEmpty
            v-if="!selectedNode"
            :description="$t('workflows.nodeHint')"
            class="my-8"
          />

          <NForm v-else label-placement="top" size="small">
            <NFormItem :label="$t('workflows.fields.nodeId')">
              <span class="font-mono text-xs">{{ selectedNode?.id }}</span>
            </NFormItem>
            <NFormItem :label="$t('workflows.fields.label')">
              <NInput
                :value="selectedNode?.label ?? ''"
                @update:value="onLabelInput"
              />
            </NFormItem>

            <template v-if="selectedNode?.type === 'end'">
              <NFormItem :label="$t('workflows.fields.inputBinding')">
                <NInput
                  v-model:value="activeConfig.inputBinding"
                  placeholder="variables.x / nodes.start.main"
                />
              </NFormItem>
            </template>

            <template v-else-if="selectedNode?.type === 'model'">
              <NFormItem :label="$t('workflows.fields.routeScene')">
                <NInput v-model:value="activeConfig.routeScene" />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.prompt')">
                <NInput
                  v-model:value="activeConfig.prompt"
                  type="textarea"
                  :autosize="{ minRows: 3, maxRows: 8 }"
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.inputBindings')">
                <NInput
                  :value="jsonValue(activeConfig, activeId, 'inputBindings')"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 6 }"
                  @update:value="
                    onJsonInput(activeConfig, activeId, 'inputBindings', $event)
                  "
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.outputSchema')">
                <NInput
                  :value="jsonValue(activeConfig, activeId, 'outputSchema')"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 6 }"
                  @update:value="
                    onJsonInput(activeConfig, activeId, 'outputSchema', $event)
                  "
                />
              </NFormItem>
            </template>

            <template v-else-if="selectedNode?.type === 'retrieve'">
              <NFormItem :label="$t('workflows.fields.knowledgeIds')">
                <NSelect
                  v-model:value="activeConfig.knowledgeIds"
                  multiple
                  :options="knowledgeOptions()"
                  :placeholder="$t('common.placeholder.pleaseSelect')"
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.queryBinding')">
                <NInput
                  v-model:value="activeConfig.queryBinding"
                  placeholder="variables.query"
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.topK')">
                <NInputNumber
                  v-model:value="activeConfig.topK"
                  :min="1"
                  :max="50"
                />
              </NFormItem>
            </template>

            <template v-else-if="selectedNode?.type === 'tool'">
              <NFormItem :label="$t('workflows.fields.toolId')">
                <NInput v-model:value="activeConfig.toolId" />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.inputBindings')">
                <NInput
                  :value="jsonValue(activeConfig, activeId, 'inputBindings')"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 6 }"
                  @update:value="
                    onJsonInput(activeConfig, activeId, 'inputBindings', $event)
                  "
                />
              </NFormItem>
            </template>

            <template v-else-if="selectedNode?.type === 'condition'">
              <NFormItem :label="$t('workflows.fields.exprPath')">
                <NInput
                  v-model:value="activeExpression.path"
                  placeholder="variables.status"
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.exprOp')">
                <NSelect
                  v-model:value="activeExpression.op"
                  :options="OPERATORS.map((op) => ({ label: op, value: op }))"
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.exprValue')">
                <NInput
                  :value="
                    typeof activeExpression.value === 'string'
                      ? activeExpression.value
                      : JSON.stringify(activeExpression.value ?? '')
                  "
                  @update:value="activeExpression.value = $event"
                />
              </NFormItem>
            </template>

            <template v-else-if="selectedNode?.type === 'subAgent'">
              <NFormItem :label="$t('workflows.fields.agentRevisionId')">
                <NInput v-model:value="activeConfig.agentRevisionId" />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.maxSteps')">
                <NInputNumber
                  v-model:value="activeConfig.maxSteps"
                  :min="1"
                  :max="100"
                />
              </NFormItem>
            </template>

            <template v-else-if="selectedNode?.type === 'approval'">
              <NFormItem :label="$t('workflows.fields.approvalTitle')">
                <NInput v-model:value="activeConfig.title" />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.approvalInstructions')">
                <NInput
                  v-model:value="activeConfig.instructions"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 5 }"
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.inputSchema')">
                <NInput
                  :value="jsonValue(activeConfig, activeId, 'inputSchema')"
                  type="textarea"
                  :autosize="{ minRows: 2, maxRows: 6 }"
                  @update:value="
                    onJsonInput(activeConfig, activeId, 'inputSchema', $event)
                  "
                />
              </NFormItem>
              <NFormItem :label="$t('workflows.fields.timeoutSeconds')">
                <NInputNumber
                  v-model:value="activeConfig.timeoutSeconds"
                  :min="1"
                  :max="86400"
                />
              </NFormItem>
            </template>
          </NForm>

          <template v-if="variables.length > 0">
            <NDivider class="my-2" />
            <div class="text-xs font-semibold text-muted-foreground">
              {{ $t('workflows.fields.variables') }}
            </div>
            <div
              v-for="variable in variables"
              :key="variable.name"
              class="flex items-center justify-between text-xs"
            >
              <span class="font-mono">{{ variable.name }}</span>
              <NTag size="tiny" :bordered="false">{{ variable.type }}</NTag>
            </div>
          </template>
        </div>
      </div>

      <!-- 校验结果 / 运行日志 -->
      <div
        v-if="issues.length > 0 || runLog.length > 0"
        class="rounded-xl border border-border bg-card p-3"
      >
        <div v-if="issues.length > 0" class="flex flex-col gap-1">
          <div class="text-xs font-semibold text-error">
            {{ $t('workflows.issuesTitle', { count: issues.length }) }}
          </div>
          <div
            v-for="(issue, index) in issues"
            :key="`${issue.path}-${index}`"
            class="text-xs text-foreground"
          >
            <span class="font-mono text-error">{{ issue.path }}</span>
            · {{ issue.message }}
          </div>
        </div>
        <div v-if="runLog.length > 0" class="mt-2 flex flex-col gap-0.5">
          <div class="text-xs font-semibold text-muted-foreground">
            {{ $t('workflows.runLogTitle') }}
          </div>
          <div
            v-for="(line, index) in runLog"
            :key="index"
            class="font-mono text-[11px] text-muted-foreground"
          >
            {{ line }}
          </div>
        </div>
      </div>
    </div>
  </Page>

  <NModal
    v-model:show="showCreate"
    :title="$t('workflows.create')"
    preset="card"
    class="w-[520px] max-w-[92vw]"
    :mask-closable="false"
  >
    <NForm label-placement="top">
      <NFormItem :label="$t('workflows.fields.name')" required>
        <NInput v-model:value="createForm.name" :maxlength="200" />
      </NFormItem>
      <NFormItem :label="$t('workflows.fields.descriptionLabel')">
        <NInput
          v-model:value="createForm.description"
          type="textarea"
          :autosize="{ minRows: 2, maxRows: 5 }"
        />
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