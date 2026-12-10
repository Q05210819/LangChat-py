<script lang="ts" setup>
import { computed } from 'vue';

import { Page } from '@vben/common-ui';
import { $t } from '@vben/locales';
import { preferences, usePreferences } from '@vben/preferences';

import LcCard from '#/components/LcCard/index.vue';
import { LANGCHAT_PRODUCT_NAME } from '#/constants/product';

import LangChatArchitecture from './components/langchat-architecture.vue';

const { isDark } = usePreferences();
const appName = computed(() => preferences.app.name);
const logoSrc = computed(() =>
  isDark.value && preferences.logo.sourceDark
    ? preferences.logo.sourceDark
    : preferences.logo.source,
);

const productHighlights = computed(() => [
  {
    description: $t('about.features.models.description'),
    label: $t('about.features.models.label'),
  },
  {
    description: $t('about.features.knowledge.description'),
    label: $t('about.features.knowledge.label'),
  },
  {
    description: $t('about.features.orchestration.description'),
    label: $t('about.features.orchestration.label'),
  },
  {
    description: $t('about.features.streaming.description'),
    label: $t('about.features.streaming.label'),
  },
]);

const techStacks = computed(() => [
  {
    label: $t('about.stack.frontend.label'),
    value: $t('about.stack.frontend.value'),
  },
  {
    label: $t('about.stack.backend.label'),
    value: $t('about.stack.backend.value'),
  },
  {
    label: $t('about.stack.runtime.label'),
    value: $t('about.stack.runtime.value'),
  },
  {
    label: $t('about.stack.storage.label'),
    value: $t('about.stack.storage.value'),
  },
]);
</script>

<template>
  <Page>
    <div class="flex flex-col gap-4">
      <section
        class="rounded-xl border border-border bg-card px-4 py-5 sm:px-6"
      >
        <div
          class="border-b border-border pb-5"
        >
          <div class="min-w-0">
            <div class="flex items-center gap-2.5">
              <div
                class="flex size-9 shrink-0 items-center justify-center overflow-hidden rounded-lg border border-primary/20 bg-primary/10"
              >
                <img
                  v-if="logoSrc"
                  :alt="appName"
                  :src="logoSrc"
                  class="size-6 object-contain"
                />
                <span v-else class="text-xs font-bold text-primary">LC</span>
              </div>
              <span class="text-xs font-medium text-muted-foreground">
                {{ appName }}
              </span>
            </div>
            <div class="mt-3 flex flex-wrap items-center gap-2">
              <h1 class="text-balance text-xl font-semibold text-foreground">
                {{
                  $t('about.hero.title', { name: LANGCHAT_PRODUCT_NAME })
                }}
              </h1>
            </div>
            <p
              class="mt-3 max-w-4xl text-pretty text-sm leading-6 text-muted-foreground"
            >
              {{ $t('about.hero.introFirst') }}
            </p>
            <p
              class="mt-1.5 max-w-4xl text-pretty text-xs leading-5 text-muted-foreground"
            >
              {{ $t('about.hero.introSecond') }}
            </p>
          </div>
        </div>

        <div class="mt-4 grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          <div
            v-for="item in productHighlights"
            :key="item.label"
            class="rounded-lg border border-border bg-background/60 px-3 py-2.5"
          >
            <div class="text-xs font-semibold text-foreground">
              {{ item.label }}
            </div>
            <div class="mt-1 text-[11px] leading-4 text-muted-foreground">
              {{ item.description }}
            </div>
          </div>
        </div>
      </section>

      <LcCard :hoverable="false" :show-icon="false">
        <template #header>
          <div>
            <div class="text-sm font-semibold text-foreground">
              {{ $t('about.architecture.title') }}
            </div>
            <div class="mt-1 text-xs font-normal text-muted-foreground">
              {{ $t('about.architecture.description') }}
            </div>
          </div>
        </template>
        <LangChatArchitecture />
      </LcCard>

      <LcCard :hoverable="false" :show-icon="false">
        <template #header>
          <div class="text-sm font-semibold text-foreground">
            {{ $t('about.stack.title') }}
          </div>
        </template>
        <div class="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          <div
            v-for="item in techStacks"
            :key="item.label"
            class="rounded-lg border border-border bg-muted/20 px-3 py-2.5"
          >
            <div class="text-xs font-medium text-foreground">
              {{ item.label }}
            </div>
            <div class="mt-1 text-xs leading-5 text-muted-foreground">
              {{ item.value }}
            </div>
          </div>
        </div>
      </LcCard>
    </div>
  </Page>
</template>
