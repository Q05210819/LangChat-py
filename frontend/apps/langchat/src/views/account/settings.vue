<script lang="ts" setup>
import type { AccountApi } from '#/api';

import { computed, ref } from 'vue';
import { useRouter } from 'vue-router';

import { Page } from '@vben/common-ui';
import { $t } from '@vben/locales';

import {
  NAlert,
  NButton,
  NCheckbox,
  NModal,
  NSpin,
  NTag,
} from 'naive-ui';

import { message } from '#/adapter/naive';
import {
  accountErrorCode,
  accountErrorMessage,
  downloadAccountExportApi,
  processAccountRequestApi,
  submitAccountRequestApi,
} from '#/api';
import { useAuthStore } from '#/store';

type BlockedCode = '' | 'ORGANIZATION_DELETE_REQUIRED' | 'OWNER_TRANSFER_REQUIRED';

const router = useRouter();
const authStore = useAuthStore();

const exportBusy = ref(false);
const exportTicket = ref<AccountApi.DataSubjectRequestState | null>(null);
const exportError = ref('');

const showDelete = ref(false);
const deleteAcknowledged = ref(false);
const deleteBusy = ref(false);
const deleteBlocked = ref<BlockedCode>('');
const deleteBlockedMessage = ref('');

const canConfirmDelete = computed(
  () => deleteAcknowledged.value && !deleteBusy.value,
);

function statusTagType(
  status: AccountApi.DataSubjectRequestStatus,
): 'default' | 'error' | 'info' | 'success' | 'warning' {
  switch (status) {
    case 'completed': {
      return 'success';
    }
    case 'in_progress': {
      return 'info';
    }
    case 'rejected': {
      return 'error';
    }
    default: {
      return 'default';
    }
  }
}

function formatTime(value?: null | number): string {
  return value ? new Date(value).toLocaleString() : '—';
}

function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}

async function handleExport(): Promise<void> {
  exportBusy.value = true;
  exportError.value = '';
  try {
    // 走完整的 DSAR 流程：受理票据 -> 一次性下载令牌 -> 流式导出。
    const ticket = await submitAccountRequestApi({ type: 'export' });
    const processed = await processAccountRequestApi(ticket.requestId);
    if (!processed.downloadToken) {
      throw new Error($t('account.export.tokenMissing'));
    }
    const file = await downloadAccountExportApi(
      processed.requestId,
      processed.downloadToken,
    );
    saveBlob(file.blob, file.filename);
    exportTicket.value = processed;
    message.success($t('account.export.success'));
  } catch (error) {
    exportError.value =
      accountErrorMessage(error) || $t('account.export.failed');
  } finally {
    exportBusy.value = false;
  }
}

async function handleDelete(): Promise<void> {
  deleteBusy.value = true;
  deleteBlocked.value = '';
  deleteBlockedMessage.value = '';
  try {
    const ticket = await submitAccountRequestApi({ type: 'erase' });
    await processAccountRequestApi(ticket.requestId);
    showDelete.value = false;
    message.success($t('account.delete.success'));
    // 删除后本账户的所有会话都被吊销，不能在当前页继续操作。
    await authStore.logout(false);
  } catch (error) {
    const code = accountErrorCode(error);
    if (
      code === 'OWNER_TRANSFER_REQUIRED' ||
      code === 'ORGANIZATION_DELETE_REQUIRED'
    ) {
      deleteBlocked.value = code;
      deleteBlockedMessage.value =
        accountErrorMessage(error) || $t(`account.delete.blocked.${code}`);
      showDelete.value = false;
    } else {
      message.error(
        accountErrorMessage(error) || $t('account.delete.failed'),
      );
    }
  } finally {
    deleteBusy.value = false;
  }
}

function openDelete(): void {
  deleteAcknowledged.value = false;
  deleteBlocked.value = '';
  showDelete.value = true;
}
</script>

<template>
  <Page>
    <div class="flex flex-col gap-5">
      <header>
        <h2 class="text-lg font-semibold">{{ $t('account.title') }}</h2>
        <p class="mt-1 text-sm text-muted-foreground">
          {{ $t('account.subtitle') }}
        </p>
      </header>

      <!-- 导出我的数据 -->
      <section class="rounded-xl border border-border bg-card px-5 py-5">
        <h3 class="text-base font-semibold">{{ $t('account.export.title') }}</h3>
        <p class="mt-1 text-sm text-muted-foreground">
          {{ $t('account.export.description') }}
        </p>

        <NAlert
          v-if="exportError"
          class="mt-4"
          :title="$t('account.export.failed')"
          type="error"
        >
          {{ exportError }}
        </NAlert>

        <div class="mt-4 flex flex-wrap items-center gap-3">
          <NButton :loading="exportBusy" type="primary" @click="handleExport">
            {{ $t('account.export.action') }}
          </NButton>
          <span class="text-xs text-muted-foreground">
            {{ $t('account.export.hint') }}
          </span>
        </div>

        <dl
          v-if="exportTicket"
          class="mt-5 grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-4"
        >
          <div>
            <dt class="text-xs text-muted-foreground">
              {{ $t('account.request.id') }}
            </dt>
            <dd class="mt-1 break-all">{{ exportTicket.requestId }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted-foreground">
              {{ $t('account.request.status') }}
            </dt>
            <dd class="mt-1">
              <NTag :type="statusTagType(exportTicket.status)" size="small">
                {{ $t(`account.status.${exportTicket.status}`) }}
              </NTag>
            </dd>
          </div>
          <div>
            <dt class="text-xs text-muted-foreground">
              {{ $t('account.request.requestedAt') }}
            </dt>
            <dd class="mt-1">{{ formatTime(exportTicket.requestedAt) }}</dd>
          </div>
          <div>
            <dt class="text-xs text-muted-foreground">
              {{ $t('account.request.completedAt') }}
            </dt>
            <dd class="mt-1">{{ formatTime(exportTicket.completedAt) }}</dd>
          </div>
        </dl>
      </section>

      <!-- 删除我的账户 -->
      <section class="rounded-xl border border-red-200 bg-card px-5 py-5">
        <h3 class="text-base font-semibold text-red-600">
          {{ $t('account.delete.title') }}
        </h3>
        <p class="mt-1 text-sm text-muted-foreground">
          {{ $t('account.delete.description') }}
        </p>

        <NAlert
          v-if="deleteBlocked"
          class="mt-4"
          :title="$t('account.delete.blocked.title')"
          type="warning"
        >
          <p>{{ deleteBlockedMessage }}</p>
          <p class="mt-2">{{ $t(`account.delete.blocked.${deleteBlocked}`) }}</p>
          <NButton
            v-if="deleteBlocked === 'OWNER_TRANSFER_REQUIRED'"
            class="mt-3"
            size="small"
            @click="router.push('/permissions/users')"
          >
            {{ $t('account.delete.blocked.goMembers') }}
          </NButton>
        </NAlert>

        <div class="mt-4">
          <NButton type="error" @click="openDelete">
            {{ $t('account.delete.action') }}
          </NButton>
        </div>
      </section>
    </div>

    <NModal
      v-model:show="showDelete"
      :mask-closable="!deleteBusy"
      :title="$t('account.delete.confirmTitle')"
      class="max-w-lg"
      preset="card"
    >
      <NSpin :show="deleteBusy">
        <p class="text-sm">{{ $t('account.delete.confirmBody') }}</p>
        <ul class="mt-3 list-disc pl-5 text-sm text-muted-foreground">
          <li>{{ $t('account.delete.confirmPointContent') }}</li>
          <li>{{ $t('account.delete.confirmPointOwner') }}</li>
          <li>{{ $t('account.delete.confirmPointAudit') }}</li>
        </ul>
        <NCheckbox
          v-model:checked="deleteAcknowledged"
          class="mt-4"
          :label="$t('account.delete.acknowledge')"
        />
      </NSpin>
      <template #footer>
        <div class="flex justify-end gap-2">
          <NButton :disabled="deleteBusy" @click="showDelete = false">
            {{ $t('account.delete.cancel') }}
          </NButton>
          <NButton
            :disabled="!canConfirmDelete"
            :loading="deleteBusy"
            type="error"
            @click="handleDelete"
          >
            {{ $t('account.delete.confirm') }}
          </NButton>
        </div>
      </template>
    </NModal>
  </Page>
</template>