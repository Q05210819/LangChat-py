import { baseRequestClient, requestClient } from '#/api/request';

export namespace AuthApi {
  /** 登录接口参数 */
  export interface LoginParams {
    organizationSlug?: string;
    password?: string;
    username?: string;
  }

  /** 登录接口返回值 */
  export interface LoginResult {
    accessToken: string;
    displayName?: string;
    organizationId?: string;
    tokenName: string;
    userId?: string;
    username?: string;
  }

  export interface BackendAuthCurrentUserResponse {
    displayName?: string;
    permissions?: string[];
    roles?: string[];
    tenantId?: string;
    userId: string;
    username: string;
  }

  export interface BackendAuthLoginResponse extends BackendAuthCurrentUserResponse {
    tokenName?: string;
    tokenValue: string;
  }

  export interface RefreshTokenResult {
    data: string;
    status: number;
  }

  /** 注册接口参数 */
  export interface SignupParams {
    email: string;
    orgName: string;
    password: string;
    slug: string;
    turnstileToken?: string;
  }

  /** 注册结果：账号已建，等待邮箱验证 */
  export interface SignupResult {
    email: string;
    emailVerificationRequired: boolean;
    organizationSlug: string;
  }

  export interface CheckSlugResult {
    available: boolean;
    slug: string;
  }

  /** 当前账号可切换的组织 */
  export interface OrganizationItem {
    id: string;
    isCurrent: boolean;
    isDefault: boolean;
    name: string;
    slug?: null | string;
  }
}

/**
 * 登录
 */
export async function loginApi(data: AuthApi.LoginParams) {
  const response = await requestClient.post<AuthApi.BackendAuthLoginResponse>(
    '/v1/auth/login',
    data,
  );
  return {
    accessToken: response.tokenValue,
    displayName: response.displayName,
    organizationId: response.tenantId,
    tokenName: response.tokenName || 'Authorization',
    userId: response.userId,
    username: response.username,
  };
}

/**
 * 刷新accessToken
 */
export async function refreshTokenApi() {
  return baseRequestClient.post<AuthApi.RefreshTokenResult>(
    '/v1/auth/refresh',
    {
      withCredentials: true,
    },
  );
}

/**
 * 退出登录
 */
export async function logoutApi() {
  return requestClient.post<boolean>('/v1/auth/logout');
}

/**
 * 获取用户权限码
 */
export async function getAccessCodesApi() {
  const response =
    await requestClient.get<AuthApi.BackendAuthCurrentUserResponse>(
      '/v1/auth/me',
    );
  return response.permissions ?? [];
}

/**
 * 注册新组织（自助开通）
 */
export async function signupApi(data: AuthApi.SignupParams) {
  return requestClient.post<AuthApi.SignupResult>('/v1/auth/signup', data);
}

/**
 * 校验组织标识是否可用
 */
export async function checkSlugApi(slug: string) {
  return requestClient.get<AuthApi.CheckSlugResult>(
    '/v1/auth/signup/check-slug',
    {
      params: { slug },
    },
  );
}

/**
 * 验证邮箱
 */
export async function verifyEmailApi(token: string) {
  return requestClient.post<boolean>('/v1/auth/signup/verify', { token });
}

/**
 * 重新发送验证邮件
 */
export async function resendVerificationApi(email: string) {
  return requestClient.post<boolean>('/v1/auth/signup/resend', { email });
}

/**
 * 当前账号可切换的组织列表
 */
export async function getOrganizationsApi() {
  return requestClient.get<AuthApi.OrganizationItem[]>('/v1/auth/organizations');
}

/**
 * 切换当前组织，返回切换后的组织身份
 */
export async function switchOrganizationApi(organizationSlug: string) {
  return requestClient.post<AuthApi.BackendAuthCurrentUserResponse>(
    '/v1/auth/switch-organization',
    { organizationSlug },
  );
}
