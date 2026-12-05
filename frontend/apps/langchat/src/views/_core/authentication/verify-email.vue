<script lang="ts" setup>
import { computed, onMounted, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { $t } from '@vben/locales';
import { VbenButton, Input } from '@vben-core/shadcn-ui';

import { notification } from '#/adapter/naive';
import { resendVerificationApi, verifyEmailApi } from '#/api';

defineOptions({ name: 'VerifyEmail' });

const route = useRoute();
const router = useRouter();

type Status = 'error' | 'missing' | 'pending' | 'success';
const status = ref<Status>('pending');
const errorMsg = ref('');
const email = ref('');
const resending = ref(false);

const token = computed(() => {
  const raw = route.query.token;
  return Array.isArray(raw) ? raw[0] : raw;
});

async function verify() {
  if (!token.value) {
    status.value = 'missing';
    return;
  }
  status.value = 'pending';
  try {
    const verified = await verifyEmailApi(String(token.value));
    status.value = verified === false ? 'error' : 'success';
    if (status.value === 'error') {
      errorMsg.value = '验证链接无效或已过期，请重新获取验证邮件。';
    }
  } catch (error: any) {
    status.value = 'error';
    errorMsg.value =
      error?.response?.data?.message ||
      error?.message ||
      '验证失败，请稍后重试或重新获取验证邮件。';
  }
}

async function resend() {
  if (!email.value) {
    notification.error({ content: '请填写注册时使用的邮箱' });
    return;
  }
  resending.value = true;
  try {
    await resendVerificationApi(email.value.trim());
    notification.success({ content: '验证邮件已重新发送，请查收' });
  } finally {
    resending.value = false;
  }
}

onMounted(verify);
</script>

<template>
  <div class="mx-auto flex w-full max-w-md flex-col gap-5 py-8 text-center">
    <template v-if="status === 'pending'">
      <h2 class="text-xl font-semibold">正在验证邮箱…</h2>
      <p class="text-muted-foreground text-sm">请稍候，正在确认您的验证链接。</p>
    </template>

    <template v-else-if="status === 'success'">
      <h2 class="text-xl font-semibold text-emerald-600">邮箱验证成功</h2>
      <p class="text-muted-foreground text-sm">
        您的账号已激活，现在可以登录并使用组织工作区。
      </p>
      <VbenButton @click="router.push(LOGIN_PATH)">
        {{ $t('authentication.goToLogin') }}
      </VbenButton>
    </template>

    <template v-else-if="status === 'missing'">
      <h2 class="text-xl font-semibold">缺少验证信息</h2>
      <p class="text-muted-foreground text-sm">
        验证链接不完整，请从邮件中重新打开，或在下方申请重新发送。
      </p>
      <div class="flex flex-col gap-3 text-left">
        <Input
          v-model="email"
          :placeholder="$t('authentication.email')"
          type="email"
        />
        <VbenButton :loading="resending" @click="resend">
          重新发送验证邮件
        </VbenButton>
      </div>
      <span class="vben-link text-sm font-normal" @click="router.push(LOGIN_PATH)">
        {{ $t('authentication.goToLogin') }}
      </span>
    </template>

    <template v-else>
      <h2 class="text-xl font-semibold text-destructive">验证失败</h2>
      <p class="text-muted-foreground text-sm">{{ errorMsg }}</p>
      <div class="flex flex-col gap-3 text-left">
        <Input
          v-model="email"
          :placeholder="$t('authentication.email')"
          type="email"
        />
        <VbenButton :loading="resending" @click="resend">
          重新发送验证邮件
        </VbenButton>
      </div>
      <span class="vben-link text-sm font-normal" @click="router.push(LOGIN_PATH)">
        {{ $t('authentication.goToLogin') }}
      </span>
    </template>
  </div>
</template>
