<script lang="ts" setup>
import { computed, onMounted } from 'vue';

import { Building2, Check, ChevronsUpDown } from '@vben/icons';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@vben-core/shadcn-ui';

import { notification } from '#/adapter/naive';
import { useTenantStore } from '#/store';

/**
 * 组织切换器：展示当前组织，并允许切换账号所属的其他组织。
 * 切换成功后刷新页面，使权限、菜单等按新组织重新加载。
 */
const tenantStore = useTenantStore();

const current = computed(
  () => tenantStore.organizations.find((item) => item.isCurrent) ?? null,
);

const currentName = computed(() => current.value?.name || '当前组织');

onMounted(async () => {
  if (tenantStore.organizations.length === 0) {
    try {
      await tenantStore.loadOrganizations();
    } catch {
      // 拉取失败时静默，切换器仍显示占位文本。
    }
  }
});

async function handleSwitch(slug?: null | string) {
  if (!slug || tenantStore.switching) {
    return;
  }
  if (current.value?.slug === slug) {
    return;
  }
  try {
    await tenantStore.switchOrganization(slug);
    notification.success({ content: '已切换组织，正在刷新…' });
    window.location.reload();
  } catch (error: any) {
    notification.error({
      content:
        error?.response?.data?.message || error?.message || '切换组织失败',
    });
  }
}
</script>

<template>
  <DropdownMenu>
    <DropdownMenuTrigger as-child>
      <button
        type="button"
        class="mr-2 flex max-w-56 items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-accent"
      >
        <Building2 class="size-4 shrink-0 text-muted-foreground" />
        <span class="truncate font-medium">{{ currentName }}</span>
        <ChevronsUpDown class="size-3.5 shrink-0 text-muted-foreground" />
      </button>
    </DropdownMenuTrigger>
    <DropdownMenuContent class="min-w-60">
      <DropdownMenuLabel class="text-xs font-normal text-muted-foreground">
        切换组织
      </DropdownMenuLabel>
      <DropdownMenuSeparator />
      <DropdownMenuItem
        v-for="org in tenantStore.organizations"
        :key="org.id"
        class="flex cursor-pointer items-center"
        :class="{ 'opacity-50': !org.slug }"
        :disabled="!org.slug || tenantStore.switching"
        @click="handleSwitch(org.slug)"
      >
        <div class="min-w-0 flex-1">
          <div class="truncate text-sm font-medium">{{ org.name }}</div>
          <div v-if="org.slug" class="truncate text-xs text-muted-foreground">
            {{ org.slug }}
          </div>
        </div>
        <Check v-if="org.isCurrent" class="ml-2 size-4 text-emerald-600" />
      </DropdownMenuItem>
      <template v-if="tenantStore.organizations.length === 0">
        <div class="px-3 py-2 text-xs text-muted-foreground">
          没有可切换的组织
        </div>
      </template>
    </DropdownMenuContent>
  </DropdownMenu>
</template>
