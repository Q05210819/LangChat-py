<script lang="ts" setup>
import type { AigcAgent } from '#/api/aigc/agent';
import type { MarketAppType } from '#/api/aigc/market';

import { computed, onMounted, ref, watch } from 'vue';
import { useRouter } from 'vue-router';

import { Page } from '@vben/common-ui';
import { ArrowRight, Bot, Plus, Search } from '@vben/icons';
import { $t } from '@vben/locales';

import { NInput, NSpin } from 'naive-ui';

import { message } from '#/adapter/naive';
import { listMarketAgents } from '#/api/aigc/market';
import { useAigcLookups } from '#/views/shared/aigc/lookups';

import MarketCard from './card.vue';

const { loadLookups, lookups } = useAigcLookups({
  knowledges: true,
  models: true,
  skills: true,
});

const router = useRouter();
const loading = ref(false);
const keyword = ref('');
const items = ref<AigcAgent[]>([]);
const activeType = ref<MarketAppType>('CHAT');

const TABS: { labelKey: string; value: MarketAppType }[] = [
  { labelKey: 'market.tabChat', value: 'CHAT' },
  { labelKey: 'market.tabWorkflow', value: 'WORKFLOW' },
  { labelKey: 'market.tabAgentic', value: 'AGENTIC' },
];

// 每个应用类型对应一个真实可用的创建入口，不再使用“即将开放”占位。
const CREATE_TARGETS: Record<
  MarketAppType,
  { labelKey: string; path: string }
> = {
  AGENTIC: { labelKey: 'market.createAgenticApp', path: '/agents' },
  CHAT: { labelKey: 'market.createChatApp', path: '/prompts' },
  WORKFLOW: { labelKey: 'market.createWorkflowApp', path: '/workflows' },
};

const createTarget = computed(() => CREATE_TARGETS[activeType.value]);

const filteredAgents = computed(() => {
  const query = keyword.value.trim().toLowerCase();
  if (!query) {
    return items.value;
  }
  return items.value.filter((item) =>
    [item.agentName, item.description, item.tags]
      .map((value) => String(value ?? '').toLowerCase())
      .some((value) => value.includes(query)),
  );
});

async function loadList() {
  loading.value = true;
  try {
    items.value = await listMarketAgents({ appType: activeType.value });
  } finally {
    loading.value = false;
  }
}

function openRoute(path: string) {
  void router.push(path);
}

function enterMarketAgent(item: AigcAgent) {
  const id = String(item.id || '');
  if (!id) {
    message.error($t('market.missingId'));
    return;
  }
  void router.push(`/market/${id}/chat`);
}

watch(activeType, () => {
  void loadList();
});

async function initializePage() {
  await Promise.all([loadLookups(), loadList()]);
}

onMounted(() => {
  void initializePage();
});
</script>

<template>
  <Page>
    <div class="market-page flex flex-col gap-4">
      <section class="rounded-xl border border-border bg-card px-4 py-4 sm:px-5">
        <div
          class="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between"
        >
          <div class="flex flex-wrap items-center gap-2">
            <button
              v-for="tab in TABS"
              :key="tab.value"
              class="inline-flex h-8 cursor-pointer items-center rounded-lg border px-3 text-xs font-medium transition-colors"
              :class="
                activeType === tab.value
                  ? 'border-primary/30 bg-primary/10 text-primary'
                  : 'border-border bg-background/60 text-muted-foreground hover:text-foreground'
              "
              type="button"
              @click="activeType = tab.value"
            >
              {{ $t(tab.labelKey) }}
            </button>
            <span
              class="rounded-md bg-muted px-2 py-0.5 text-[10px] font-medium text-muted-foreground"
            >
              {{ $t('market.plazaCount', { count: items.length }) }}
            </span>
          </div>

          <div
            class="flex w-full flex-col gap-2 sm:flex-row sm:items-center lg:w-auto"
          >
            <NInput
              v-model:value="keyword"
              class="market-search w-full lg:w-[380px]"
              clearable
              :placeholder="$t('market.searchPlaceholder')"
            >
              <template #prefix>
                <Search class="size-4 text-muted-foreground" />
              </template>
            </NInput>
            <button
              class="inline-flex h-10 shrink-0 cursor-pointer items-center justify-center gap-1.5 rounded-lg bg-primary px-3.5 text-xs font-medium text-primary-foreground transition-opacity hover:opacity-90"
              type="button"
              @click="openRoute(createTarget.path)"
            >
              <Plus class="size-3.5" />
              {{ $t(createTarget.labelKey) }}
            </button>
          </div>
        </div>
      </section>

      <NSpin :show="loading" class="min-h-[420px] w-full">
        <div
          v-if="filteredAgents.length > 0"
          class="grid w-full gap-3 md:grid-cols-1 lg:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4"
        >
          <MarketCard
            v-for="item in filteredAgents"
            :key="item.id || item.agentName"
            :item="item"
            :knowledge-options="lookups.knowledges"
            :model-options="lookups.models"
            :skill-options="lookups.skills"
            @enter="enterMarketAgent"
          />
        </div>

        <section
          v-else-if="keyword.trim()"
          class="flex min-h-[280px] flex-col items-center justify-center rounded-xl border border-dashed border-border bg-card px-6 py-12 text-center"
        >
          <div
            class="flex size-12 items-center justify-center rounded-xl border border-border bg-muted/20 text-muted-foreground"
          >
            <Search class="size-5" />
          </div>
          <h3 class="mt-4 text-sm font-semibold text-foreground">
            {{ $t('market.noResults', { keyword: keyword.trim() }) }}
          </h3>
          <p class="mt-1 max-w-md text-xs leading-5 text-muted-foreground">
            {{ $t('market.noResultsHint') }}
          </p>
          <button
            class="mt-4 cursor-pointer text-xs font-medium text-primary hover:underline"
            type="button"
            @click="keyword = ''"
          >
            {{ $t('market.clearSearch') }}
          </button>
        </section>

        <section
          v-else
          class="market-empty relative flex min-h-[360px] items-center justify-center overflow-hidden rounded-xl border border-dashed border-border bg-card"
        >
          <div class="market-empty-grid pointer-events-none absolute inset-0"></div>
          <div
            class="relative flex max-w-2xl flex-col items-center px-6 py-12 text-center"
          >
            <div
              class="flex size-12 items-center justify-center rounded-xl border border-primary/20 bg-primary/10 text-primary"
            >
              <Bot class="size-5" />
            </div>
            <h3 class="mt-4 text-base font-semibold text-foreground">
              {{ $t('market.emptyTitle') }}
            </h3>
            <p class="mt-1.5 text-sm leading-6 text-muted-foreground">
              {{ $t('market.emptyHint') }}
            </p>
            <button
              class="mt-5 inline-flex h-9 cursor-pointer items-center gap-1.5 rounded-lg bg-primary px-3.5 text-xs font-medium text-primary-foreground transition-opacity hover:opacity-90"
              type="button"
              @click="openRoute(createTarget.path)"
            >
              {{ $t(createTarget.labelKey) }}
              <ArrowRight class="size-3.5" />
            </button>
          </div>
        </section>
      </NSpin>
    </div>
  </Page>
</template>

<style scoped>
.market-empty-grid {
  background-image:
    linear-gradient(hsl(var(--border) / 35%) 1px, transparent 1px),
    linear-gradient(90deg, hsl(var(--border) / 35%) 1px, transparent 1px);
  background-size: 32px 32px;
  mask-image: radial-gradient(circle at 82% 45%, black, transparent 68%);
  opacity: 0.5;
}

.market-search {
  height: 2.5rem;
  border-radius: 0.625rem;
}
</style>
