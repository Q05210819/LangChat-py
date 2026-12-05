<script lang="ts" setup>
import { onBeforeUnmount, onMounted, useTemplateRef } from 'vue';

/**
 * Cloudflare Turnstile 挂载组件。
 *
 * 只有配置了 `VITE_TURNSTILE_SITE_KEY` 时才渲染组件；未配置时保持空白，
 * 注册请求会以无 token 形式发出（后端在未配置 secret 时放行）。
 */
const model = defineModel<string>({ default: '' });

const siteKey = (import.meta.env as Record<string, string | undefined>)
  .VITE_TURNSTILE_SITE_KEY;

const container = useTemplateRef<HTMLDivElement>('container');
let widgetId: string | undefined;

function loadScript(): Promise<void> {
  return new Promise((resolve, reject) => {
    const existing = document.querySelector<HTMLScriptElement>(
      'script[data-turnstile]',
    );
    if (existing) {
      if ((window as any).turnstile) {
        resolve();
      } else {
        existing.addEventListener('load', () => resolve());
        existing.addEventListener('error', () =>
          reject(new Error('Turnstile script failed to load')),
        );
      }
      return;
    }
    const script = document.createElement('script');
    script.src =
      'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    script.async = true;
    script.defer = true;
    script.dataset.turnstile = 'true';
    script.addEventListener('load', () => resolve());
    script.addEventListener('error', () =>
      reject(new Error('Turnstile script failed to load')),
    );
    document.head.append(script);
  });
}

onMounted(async () => {
  if (!siteKey || !container.value) return;
  try {
    await loadScript();
    const turnstile = (window as any).turnstile;
    if (turnstile && container.value) {
      widgetId = turnstile.render(container.value, {
        sitekey: siteKey,
        callback: (token: string) => {
          model.value = token;
        },
        'expired-callback': () => {
          model.value = '';
        },
      });
    }
  } catch {
    // 加载失败不阻断注册；后端会在配置了 secret 时拒绝非法请求。
  }
});

onBeforeUnmount(() => {
  const turnstile = (window as any).turnstile;
  if (turnstile && widgetId) {
    try {
      turnstile.remove(widgetId);
    } catch {
      // ignore
    }
  }
});
</script>

<template>
  <div v-if="siteKey" ref="container" class="mt-2" />
</template>
