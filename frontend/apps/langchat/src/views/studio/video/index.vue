<script lang="ts" setup>
import type { AigcModel } from '#/api/aigc/model';
import type { VideoTaskDTO } from '#/api/aigc/media';

import { computed, onMounted, onUnmounted, ref } from 'vue';

import { Page } from '@vben/common-ui';
import { Sparkles, Video } from '@vben/icons';
import { $t } from '@vben/locales';

import {
  NButton,
  NEmpty,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NProgress,
  NSelect,
  NTag,
} from 'naive-ui';

import { message } from '#/adapter/naive';
import { getVideoTask, submitVideoGeneration } from '#/api/aigc/media';
import { modelApi } from '#/api/aigc/model';
import ModelSelector from '#/components/ModelSelector/index.vue';

const models = ref<AigcModel[]>([]);
const submitting = ref(false);
const task = ref<null | VideoTaskDTO>(null);
let timer: ReturnType<typeof setTimeout> | null = null;

const form = ref({
  aspectRatio: '16:9',
  durationSeconds: 5,
  modelId: '',
  negativePrompt: '',
  prompt: '',
  resolution: '720p',
});

const aspectOptions = ['16:9', '9:16', '1:1', '4:3', '3:4'].map((value) => ({
  label: value,
  value,
}));

const resolutionOptions = computed(() => [
  { label: '480p', value: '480p' },
  { label: '720p', value: '720p' },
  { label: '1080p', value: '1080p' },
]);

const STATUS_TERMINAL = new Set(['SUCCEEDED', 'FAILED']);

function statusType(status: string) {
  if (status === 'SUCCEEDED') return 'success';
  if (status === 'FAILED') return 'error';
  if (status === 'RUNNING') return 'info';
  return 'default';
}

async function loadModels() {
  try {
    models.value = await modelApi.list();
  } catch {
    // 全局请求拦截器已提示错误。
  }
}

function stopPolling() {
  if (timer) {
    clearTimeout(timer);
    timer = null;
  }
}

async function pollTask(taskId: string) {
  try {
    const result = await getVideoTask(taskId);
    task.value = result;
    if (STATUS_TERMINAL.has(result.status)) {
      stopPolling();
      if (result.status === 'SUCCEEDED') {
        message.success($t('video.messages.succeeded'));
      } else {
        message.error($t('video.messages.failed', { code: result.errorCode || '' }));
      }
      return;
    }
  } catch {
    // 全局请求拦截器已提示错误。
    stopPolling();
    return;
  }
  timer = setTimeout(() => pollTask(taskId), 3000);
}

async function handleGenerate() {
  if (!form.value.modelId) {
    message.warning($t('video.messages.selectModel'));
    return;
  }
  if (!form.value.prompt.trim()) {
    message.warning($t('video.messages.promptRequired'));
    return;
  }
  stopPolling();
  submitting.value = true;
  task.value = null;
  try {
    const submission = await submitVideoGeneration({
      aspectRatio: form.value.aspectRatio,
      durationSeconds: form.value.durationSeconds,
      modelId: form.value.modelId,
      negativePrompt: form.value.negativePrompt.trim() || undefined,
      prompt: form.value.prompt.trim(),
      resolution: form.value.resolution,
    });
    task.value = {
      createTime: Date.now(),
      id: submission.taskId,
      model: '',
      progress: 0,
      provider: '',
      status: submission.status,
    };
    message.info($t('video.messages.submitted'));
    timer = setTimeout(() => pollTask(submission.taskId), 2000);
  } catch {
    // 全局请求拦截器已提示错误。
  } finally {
    submitting.value = false;
  }
}

onMounted(() => {
  void loadModels();
});

onUnmounted(() => {
  stopPolling();
});
</script>

<template>
  <Page>
    <div class="flex w-full flex-col gap-4 lg:flex-row">
      <div class="w-full rounded-xl border border-border bg-card p-4 lg:w-[380px]">
        <div class="text-lg font-semibold text-foreground">{{ $t('video.title') }}</div>
        <div class="mt-1 text-sm text-muted-foreground">{{ $t('video.description') }}</div>

        <NForm class="mt-4" label-placement="top">
          <NFormItem :label="$t('video.model')">
            <ModelSelector
              :allowed-types="['TEXT2VIDEO']"
              :config="{}"
              :model-entities="models"
              :model-id="form.modelId"
              @update:model-id="form.modelId = $event"
            />
          </NFormItem>
          <NFormItem :label="$t('video.prompt')">
            <NInput
              v-model:value="form.prompt"
              type="textarea"
              :autosize="{ minRows: 4, maxRows: 8 }"
              :placeholder="$t('video.promptPlaceholder')"
            />
          </NFormItem>
          <NFormItem :label="$t('video.negativePrompt')">
            <NInput
              v-model:value="form.negativePrompt"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 4 }"
              :placeholder="$t('video.negativePromptPlaceholder')"
            />
          </NFormItem>
          <div class="flex items-center gap-4">
            <NFormItem :label="$t('video.aspectRatio')" class="flex-1">
              <NSelect v-model:value="form.aspectRatio" :options="aspectOptions" />
            </NFormItem>
            <NFormItem :label="$t('video.resolution')" class="flex-1">
              <NSelect v-model:value="form.resolution" :options="resolutionOptions" />
            </NFormItem>
          </div>
          <NFormItem :label="$t('video.duration')">
            <NInputNumber v-model:value="form.durationSeconds" :min="1" :max="60" class="w-full" />
          </NFormItem>
          <NButton block type="primary" :loading="submitting" @click="handleGenerate">
            <template #icon><Sparkles class="size-4" /></template>
            {{ $t('video.generate') }}
          </NButton>
        </NForm>
      </div>

      <div class="flex min-h-[420px] w-full flex-1 flex-col gap-3 rounded-xl border border-border bg-card p-4">
        <div class="text-sm font-semibold text-foreground">{{ $t('video.resultTitle') }}</div>

        <div v-if="!task" class="flex flex-1 items-center justify-center">
          <NEmpty :description="$t('video.emptyResult')" />
        </div>

        <div v-else class="flex flex-1 flex-col gap-3">
          <div class="flex items-center gap-3">
            <NTag :type="statusType(task.status)" :bordered="false" size="small">
              {{ $t(`video.status.${task.status}`) }}
            </NTag>
            <span v-if="task.provider" class="text-xs text-muted-foreground">
              {{ task.provider }} · {{ task.model }}
            </span>
          </div>

          <NProgress
            :percentage="task.progress"
            :status="task.status === 'FAILED' ? 'error' : 'default'"
            :show-indicator="true"
          />

          <div class="flex flex-1 items-center justify-center rounded-lg bg-muted/30">
            <video
              v-if="task.status === 'SUCCEEDED' && task.url"
              :src="task.url"
              class="max-h-[560px] w-full rounded-lg"
              controls
            />
            <div
              v-else
              class="flex flex-col items-center gap-2 p-12 text-muted-foreground"
            >
              <Video class="size-12" />
              <span class="text-sm">
                {{
                  task.status === 'FAILED'
                    ? $t('video.messages.failed', { code: task.errorCode || '' })
                    : $t('video.messages.polling')
                }}
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </Page>
</template>
