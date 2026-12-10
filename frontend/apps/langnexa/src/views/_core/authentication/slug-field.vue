<script lang="ts" setup>
import { ref } from 'vue';

import { Input } from '@vben-core/shadcn-ui';

import { useDebounceFn } from '@vueuse/core';

import { checkSlugApi } from '#/api';

/**
 * 组织标识输入框：内置 debounce 可用性检查。
 * 作为 VbenForm 的自定义字段，通过 defineModel 参与表单取值。
 */
const model = defineModel<string>({ default: '' });

type SlugStatus = 'available' | 'checking' | 'idle' | 'invalid' | 'taken';
const status = ref<SlugStatus>('idle');

const SLUG_PATTERN = /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/;

const runCheck = useDebounceFn(async (value: string) => {
  if (!value) {
    status.value = 'idle';
    return;
  }
  if (value.length < 3 || !SLUG_PATTERN.test(value)) {
    status.value = 'invalid';
    return;
  }
  status.value = 'checking';
  try {
    const result = await checkSlugApi(value);
    status.value = result.available ? 'available' : 'taken';
  } catch {
    status.value = 'idle';
  }
}, 350);

function handleInput(event: Event) {
  const value = (event.target as HTMLInputElement).value
    .toLowerCase()
    .replace(/[^a-z0-9-]/g, '');
  model.value = value;
  runCheck(value);
}

const statusText = {
  available: '✓ 该标识可用',
  checking: '检查中…',
  idle: '仅允许小写字母、数字与连字符',
  invalid: '至少 3 个字符，且以字母或数字开头/结尾',
  taken: '✕ 该标识已被占用',
} as const;

const statusClass = {
  available: 'text-emerald-600',
  checking: 'text-muted-foreground',
  idle: 'text-muted-foreground',
  invalid: 'text-destructive',
  taken: 'text-destructive',
} as const;
</script>

<template>
  <div class="w-full">
    <Input
      :model-value="model"
      placeholder="例如：acme-team"
      autocomplete="off"
      @input="handleInput"
    />
    <p class="mt-1 text-xs" :class="statusClass[status]">
      {{ statusText[status] }}
    </p>
  </div>
</template>
