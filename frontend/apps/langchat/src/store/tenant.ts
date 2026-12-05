import type { AuthApi } from '#/api';

import { ref } from 'vue';

import { defineStore } from 'pinia';

import {
  getOrganizationsApi,
  getUserInfoApi,
  switchOrganizationApi,
} from '#/api';
import { useUserStore } from '@vben/stores';

/**
 * 组织（租户）身份状态。
 *
 * - 登录成功时把当前组织 id 持久化到本 store，界面无需再依赖硬编码；
 * - 登录后按需拉取当前账号可切换的组织列表；
 * - 切换组织时同步更新当前组织并刷新用户信息（/me 会返回新的 tenantId）。
 */
export const useTenantStore = defineStore('tenant', () => {
  const userStore = useUserStore();

  const organizationId = ref<null | string>(null);
  const organizations = ref<AuthApi.OrganizationItem[]>([]);
  const loading = ref(false);
  const switching = ref(false);

  function setOrganizationId(id?: null | string) {
    organizationId.value = id ?? null;
  }

  function setOrganizations(list: AuthApi.OrganizationItem[]) {
    organizations.value = list;
    const current = list.find((item) => item.isCurrent);
    if (current) {
      organizationId.value = current.id;
    }
  }

  async function loadOrganizations() {
    loading.value = true;
    try {
      const list = await getOrganizationsApi();
      setOrganizations(list);
      return list;
    } finally {
      loading.value = false;
    }
  }

  async function switchOrganization(slug: string) {
    switching.value = true;
    try {
      const profile = await switchOrganizationApi(slug);
      if (profile?.tenantId) {
        organizationId.value = profile.tenantId;
        organizations.value = organizations.value.map((item) => ({
          ...item,
          isCurrent: item.id === profile.tenantId,
        }));
        // 切换后 /me 的 tenantId 已变化，刷新用户信息以同步描述等展示字段。
        userStore.setUserInfo(await getUserInfoApi());
      }
      return profile;
    } finally {
      switching.value = false;
    }
  }

  function $reset() {
    organizationId.value = null;
    organizations.value = [];
    loading.value = false;
    switching.value = false;
  }

  return {
    $reset,
    loadOrganizations,
    loading,
    organizationId,
    organizations,
    setOrganizationId,
    setOrganizations,
    switchOrganization,
    switching,
  };
});
