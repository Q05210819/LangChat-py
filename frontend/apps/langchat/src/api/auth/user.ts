import type { BaseEntity } from '#/api/aigc/_shared';

import { createCrudApi } from '#/api/aigc/_shared';
import { requestClient } from '#/api/request';

/**
 * 用户实体。
 */
export interface AigcUser extends BaseEntity {
  avatar?: string;
  deptId?: string;
  email?: string;
  password?: string;
  phone?: string;
  realName?: string;
  sex?: string;
  status?: number;
  username?: string;
}

/**
 * 用户角色关联实体。
 */
export interface AigcUserRole extends BaseEntity {
  roleId?: string;
  userId?: string;
}

/**
 * 组织邀请实体。
 */
export interface AigcInvitation {
  email: string;
  roleCode: string;
  status: string;
}

/**
 * 邀请创建入参（后端 DTO 通过 to_camel 别名输出，字段沿用 camelCase）。
 */
export interface AigcInvitationPayload {
  email: string;
  roleCode?: string;
}

export const userApi = {
  ...createCrudApi<AigcUser>('/v1/auth/users'),
  invite: (payload: AigcInvitationPayload) =>
    requestClient.post<AigcInvitation>('/v1/auth/invitations', payload),
};

export const userRoleApi = {
  create: (payload: Partial<AigcUserRole>) =>
    requestClient.post<boolean>('/v1/auth/user-roles', payload),
  list: () => requestClient.get<AigcUserRole[]>('/v1/auth/user-roles'),
  remove: (payload: Partial<AigcUserRole>) =>
    requestClient.delete<boolean>('/v1/auth/user-roles', {
      data: payload,
    } as any),
};
