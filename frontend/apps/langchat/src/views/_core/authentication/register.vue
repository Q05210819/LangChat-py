<script lang="ts" setup>
import type { VbenFormSchema } from '@vben/common-ui';

import { computed, markRaw, ref } from 'vue';

import { LOGIN_PATH } from '@vben/constants';
import { AuthenticationRegister, z } from '@vben/common-ui';
import { $t } from '@vben/locales';
import { VbenButton } from '@vben-core/shadcn-ui';

import { useRouter } from 'vue-router';

import { notification } from '#/adapter/naive';
import {
  checkSlugApi,
  resendVerificationApi,
  signupApi,
} from '#/api';

import SlugField from './slug-field.vue';
import TurnstileWidget from './turnstile-widget.vue';

defineOptions({ name: 'Register' });

const router = useRouter();
const loading = ref(false);
const resent = ref(false);
const result = ref<null | { email: string; organizationSlug: string }>(null);

const turnstileSiteKey = (import.meta.env as Record<string, string | undefined>)
  .VITE_TURNSTILE_SITE_KEY;

const formSchema = computed((): VbenFormSchema[] => {
  const fields: VbenFormSchema[] = [
    {
      component: 'VbenInput',
      componentProps: { placeholder: '例如：Acme 团队' },
      fieldName: 'orgName',
      label: '组织名称',
      rules: z.string().min(1, { message: '请输入组织名称' }),
    },
    {
      component: markRaw(SlugField),
      fieldName: 'slug',
      label: '组织标识',
      rules: z
        .string()
        .min(3, { message: '组织标识至少 3 个字符' })
        .regex(/^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/, {
          message: '仅允许小写字母、数字与连字符',
        }),
    },
    {
      component: 'VbenInput',
      componentProps: { placeholder: $t('authentication.emailTip') },
      fieldName: 'email',
      label: $t('authentication.email'),
      rules: z
        .string()
        .email({ message: $t('authentication.emailValidErrorTip') }),
    },
    {
      component: 'VbenInputPassword',
      componentProps: { placeholder: '至少 12 位字符' },
      fieldName: 'password',
      label: $t('authentication.password'),
      rules: z.string().min(12, { message: '密码至少需要 12 个字符' }),
    },
    {
      component: 'VbenInputPassword',
      componentProps: { placeholder: $t('authentication.confirmPassword') },
      fieldName: 'confirmPassword',
      label: $t('authentication.confirmPassword'),
      rules: z.string().min(1, { message: $t('authentication.confirmPasswordTip') }),
    },
  ];
  if (turnstileSiteKey) {
    fields.push({
      component: markRaw(TurnstileWidget),
      fieldName: 'turnstileToken',
    });
  }
  return fields;
});

async function handleRegister(values: Record<string, any>) {
  if (values.password !== values.confirmPassword) {
    notification.error({ content: $t('authentication.confirmPasswordTip') });
    return;
  }
  const slug = String(values.slug ?? '')
    .trim()
    .toLowerCase();
  if (!slug) {
    return;
  }
  loading.value = true;
  try {
    // 提交前再核验一次标识可用性，避免检查与提交之间的竞态。
    try {
      const check = await checkSlugApi(slug);
      if (!check.available) {
        notification.error({ content: '该组织标识已被占用，请更换' });
        return;
      }
    } catch {
      // 检查接口失败不阻断注册，最终以服务端校验为准。
    }
    const created = await signupApi({
      email: String(values.email ?? '').trim(),
      orgName: String(values.orgName ?? '').trim(),
      password: String(values.password ?? ''),
      slug,
      turnstileToken: values.turnstileToken || undefined,
    });
    result.value = {
      email: created?.email || String(values.email ?? '').trim(),
      organizationSlug: created?.organizationSlug || slug,
    };
  } finally {
    loading.value = false;
  }
}

async function handleResend() {
  if (!result.value?.email) {
    return;
  }
  loading.value = true;
  try {
    await resendVerificationApi(result.value.email);
    resent.value = true;
    notification.success({ content: '验证邮件已重新发送' });
  } finally {
    loading.value = false;
  }
}
</script>

<template>
  <div>
    <AuthenticationRegister
      v-if="!result"
      :form-schema="formSchema"
      :loading="loading"
      :login-path="LOGIN_PATH"
      @submit="handleRegister"
    />

    <div v-else class="flex flex-col items-center gap-4 py-6 text-center">
      <h2 class="text-xl font-semibold">验证邮件已发送</h2>
      <p class="text-muted-foreground text-sm">
        我们已向
        <span class="font-medium">{{ result.email }}</span>
        发送验证邮件，请点击邮件中的链接完成邮箱验证后再登录。
      </p>
      <p class="text-muted-foreground text-sm">
        组织标识：<span class="font-mono">{{ result.organizationSlug }}</span>
      </p>
      <VbenButton :loading="loading" variant="outline" @click="handleResend">
        {{ resent ? '再次发送验证邮件' : '重新发送验证邮件' }}
      </VbenButton>
      <span class="vben-link text-sm font-normal" @click="router.push(LOGIN_PATH)">
        {{ $t('authentication.goToLogin') }}
      </span>
    </div>
  </div>
</template>
