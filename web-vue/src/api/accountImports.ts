import apiClient from './client'
import type {
  AccountMutationResponse,
  AccountOperationEvent,
  AccountOperationSummaryItem,
  AccountOperationTone,
} from './accounts'

export type OAuthLoginMode = 'codex' | 'platform'
export type OAuthSessionState = 'waiting' | 'exchanging' | 'done' | 'failed' | 'canceled'
export type CredentialImportFormat = 'standard' | 'mail_link' | 'access_token' | 'no_2fa'
export type CredentialTokenState =
  | 'unexpired_unverified'
  | 'expired'
  | 'not_yet_valid'
  | 'unknown'
  | 'invalid'

export interface CredentialImportPreviewRow {
  line: number
  masked_email: string
  format: CredentialImportFormat
  format_label: string
  has_2fa: boolean
  has_mail_link: boolean
  has_refresh_token: boolean
  token_state: CredentialTokenState | null
  token_state_label: string
  initial_status_label: string
}

export interface CredentialImportPreviewError {
  line: number
  reason: string
}

export interface CredentialImportPreviewResponse {
  count: number
  duplicates: number
  error_count: number
  max_accounts: number
  rows: CredentialImportPreviewRow[]
  errors: CredentialImportPreviewError[]
}

export interface CredentialImportStartPayload {
  text: string
  skip_invalid: boolean
  proxy: string
  bind_proxy_to_accounts: boolean
  target_group_id: string | null
}

export interface CredentialImportStartResponse {
  progress_id: string
  total: number
  skipped_invalid: number
  duplicates: number
  preview: CredentialImportPreviewResponse
}

export interface OAuthLoginStartPayload {
  mode?: OAuthLoginMode
  email_hint?: string
  proxy?: string
  bind_proxy_to_account?: boolean
  target_group_id?: string | null
}

export interface OAuthLoginStartResponse {
  session_id: string
  mode: OAuthLoginMode
  authorize_url: string
  expires_in: string
  redirect_uri_prefix: string
  callback_listening: boolean
  callback_blocked: string
}

export interface OAuthLoginSessionStatusResponse {
  session_id: string
  mode: OAuthLoginMode
  state: OAuthSessionState
  authorize_url: string
  redirect_uri_prefix: string
  callback_listening: boolean
  callback_blocked: string
  account_id: string
  account_label: string
  plan_label: string
  quota_label: string
  added: number
  skipped: number
  synced: number
  error: string
  events: AccountOperationEvent[]
}

export interface OAuthLoginFinishPayload {
  session_id: string
  callback: string
  target_group_id?: string | null
  proxy?: string | null
  bind_proxy_to_account?: boolean | null
}

export interface CPAImportJob {
  job_id: string
  status: 'pending' | 'running' | 'completed' | 'failed'
  stage: 'read_credentials' | 'save_accounts' | 'sync_accounts' | 'completed'
  stage_label: string
  stage_total: number
  stage_completed: number
  terminal: boolean
  progress_total: number
  progress_completed: number
  status_label: string
  tone: AccountOperationTone
  error: string
  summary_items: AccountOperationSummaryItem[]
  result_message: string
  result_tone: AccountOperationTone
  created_at: string
  updated_at: string
  total: number
  completed: number
  added: number
  skipped: number
  synced: number
  failed: number
  failed_total: number
  errors: Array<{ stage: 'fetch' | 'sync'; name: string; error: string }>
  events?: AccountOperationEvent[]
}

export function remoteImportJobIsActive(job: CPAImportJob | null | undefined) {
  return job?.status === 'pending' || job?.status === 'running'
}

export type RemoteAccountImportMode = 'cpa' | 'sub2api'

export interface RemoteAccountImportStarted {
  mode: RemoteAccountImportMode
  source_id: string
  job: CPAImportJob
  title: string
  total: number
}

export interface CPAPool {
  id: string
  name: string
  base_url: string
  import_job?: CPAImportJob | null
}

export interface CPARemoteFile {
  name: string
  email: string
}

export interface Sub2APIServer {
  id: string
  name: string
  base_url: string
  email: string
  has_api_key: boolean
  group_id: string
  import_job?: CPAImportJob | null
}

export interface Sub2APIRemoteAccount {
  id: string
  name: string
  email: string
  plan_type: string
  status: string
  expires_at: string
  remote_group_id?: string
  remote_group_name?: string
  has_access_token?: boolean
}

export interface Sub2APIRemoteGroup {
  id: string
  name: string
  description: string
  platform: string
  status: string
  account_count: number
  active_account_count: number
}

export interface Sub2APIImportGroupBinding {
  remote_group_id: string
  name: string
  account_ids: string[]
}

export const accountImportsApi = {
  previewCredentialImport: (text: string) =>
    apiClient.post<{ text: string }, CredentialImportPreviewResponse>(
      '/api/accounts/credential-import/preview',
      { text },
    ),

  startCredentialImport: (payload: CredentialImportStartPayload) =>
    apiClient.post<CredentialImportStartPayload, CredentialImportStartResponse>(
      '/api/accounts/credential-import/start',
      payload,
    ),

  startOAuthLogin: (payloadOrEmailHint: string | OAuthLoginStartPayload = '') => {
    const payload: OAuthLoginStartPayload = typeof payloadOrEmailHint === 'string'
      ? { mode: 'codex', email_hint: payloadOrEmailHint }
      : {
          mode: payloadOrEmailHint.mode || 'codex',
          email_hint: payloadOrEmailHint.email_hint || '',
          proxy: payloadOrEmailHint.proxy || '',
          bind_proxy_to_account: Boolean(payloadOrEmailHint.bind_proxy_to_account),
          target_group_id: payloadOrEmailHint.target_group_id ?? null,
        }
    return apiClient.post<OAuthLoginStartPayload, OAuthLoginStartResponse>(
      '/api/accounts/oauth/start',
      payload,
    )
  },

  getOAuthLoginSession: (sessionId: string) =>
    apiClient.get<never, OAuthLoginSessionStatusResponse>(
      `/api/accounts/oauth/sessions/${encodeURIComponent(sessionId)}`,
    ),

  cancelOAuthLogin: (sessionId: string) =>
    apiClient.post<Record<string, never>, OAuthLoginSessionStatusResponse>(
      `/api/accounts/oauth/sessions/${encodeURIComponent(sessionId)}/cancel`,
      {},
    ),

  finishOAuthLogin: (
    sessionIdOrPayload: string | OAuthLoginFinishPayload,
    callback = '',
    targetGroupId: string | null = null,
  ) => {
    const payload: OAuthLoginFinishPayload = typeof sessionIdOrPayload === 'string'
      ? { session_id: sessionIdOrPayload, callback, target_group_id: targetGroupId }
      : sessionIdOrPayload
    return apiClient.post<OAuthLoginFinishPayload, AccountMutationResponse>(
      '/api/accounts/oauth/finish',
      payload,
    )
  },

  listCPAPools: () =>
    apiClient.get<never, { pools: CPAPool[] }>('/api/cpa/pools'),

  createCPAPool: (pool: { name: string; base_url: string; secret_key: string }) =>
    apiClient.post<{ name: string; base_url: string; secret_key: string }, { pool: CPAPool; pools: CPAPool[] }>(
      '/api/cpa/pools',
      pool,
    ),

  updateCPAPool: (poolId: string, updates: { name?: string; base_url?: string; secret_key?: string }) =>
    apiClient.post<{ name?: string; base_url?: string; secret_key?: string }, { pool: CPAPool; pools: CPAPool[] }>(
      `/api/cpa/pools/${encodeURIComponent(poolId)}`,
      updates,
    ),

  deleteCPAPool: (poolId: string) =>
    apiClient.delete<never, { pools: CPAPool[] }>(
      `/api/cpa/pools/${encodeURIComponent(poolId)}`,
    ),

  listCPAPoolFiles: (poolId: string) =>
    apiClient.get<never, { pool_id: string; files: CPARemoteFile[] }>(
      `/api/cpa/pools/${encodeURIComponent(poolId)}/files`,
    ),

  startCPAImport: (poolId: string, names: string[], targetGroupId: string | null = null) =>
    apiClient.post<{ names: string[]; target_group_id: string | null }, { import_job: CPAImportJob | null }>(
      `/api/cpa/pools/${encodeURIComponent(poolId)}/import`,
      { names, target_group_id: targetGroupId },
    ),

  getCPAImportJob: (poolId: string) =>
    apiClient.get<never, { import_job: CPAImportJob | null }>(
      `/api/cpa/pools/${encodeURIComponent(poolId)}/import`,
    ),

  listSub2APIServers: () =>
    apiClient.get<never, { servers: Sub2APIServer[] }>('/api/sub2api/servers'),

  createSub2APIServer: (server: {
    name: string
    base_url: string
    email: string
    password: string
    api_key: string
    group_id: string
  }) =>
    apiClient.post<
      { name: string; base_url: string; email: string; password: string; api_key: string; group_id: string },
      { server: Sub2APIServer; servers: Sub2APIServer[] }
    >('/api/sub2api/servers', server),

  updateSub2APIServer: (
    serverId: string,
    updates: {
      name?: string
      base_url?: string
      email?: string
      password?: string
      api_key?: string
      group_id?: string
    },
  ) =>
    apiClient.post<
      { name?: string; base_url?: string; email?: string; password?: string; api_key?: string; group_id?: string },
      { server: Sub2APIServer; servers: Sub2APIServer[] }
    >(`/api/sub2api/servers/${encodeURIComponent(serverId)}`, updates),

  deleteSub2APIServer: (serverId: string) =>
    apiClient.delete<never, { servers: Sub2APIServer[] }>(
      `/api/sub2api/servers/${encodeURIComponent(serverId)}`,
    ),

  listSub2APIServerGroups: (serverId: string) =>
    apiClient.get<never, { server_id: string; groups: Sub2APIRemoteGroup[] }>(
      `/api/sub2api/servers/${encodeURIComponent(serverId)}/groups`,
    ),

  listSub2APIServerAccounts: (serverId: string, groupId?: string | null) =>
    apiClient.get<never, { server_id: string; accounts: Sub2APIRemoteAccount[] }>(
      `/api/sub2api/servers/${encodeURIComponent(serverId)}/accounts`,
      groupId === undefined ? undefined : { params: { group_id: groupId ?? '' } },
    ),

  startSub2APIImport: (
    serverId: string,
    accountIds: string[],
    options: {
      group_bindings?: Sub2APIImportGroupBinding[]
      create_account_groups?: boolean
      target_group_id?: string | null
    } = {},
  ) =>
    apiClient.post<
      {
        account_ids: string[]
        group_bindings?: Sub2APIImportGroupBinding[]
        create_account_groups?: boolean
        target_group_id?: string | null
      },
      { import_job: CPAImportJob | null }
    >(
      `/api/sub2api/servers/${encodeURIComponent(serverId)}/import`,
      { account_ids: accountIds, ...options },
    ),

  getSub2APIImportJob: (serverId: string) =>
    apiClient.get<never, { import_job: CPAImportJob | null }>(
      `/api/sub2api/servers/${encodeURIComponent(serverId)}/import`,
    ),
}
