import { nextTick, onUnmounted, ref } from 'vue'

import { accountsApi, type AccountImportPayload, type AccountSourceType } from '@/api/accounts'
import {
  accountImportsApi,
  type CredentialImportPreviewResponse,
  type OAuthLoginMode,
  type OAuthSessionState,
  type RemoteAccountImportStarted,
} from '@/api/accountImports'
import { serializeProxyReference } from '@/api/proxy'
import { useConfirmDialog } from '@/composables/useConfirmDialog'
import { useToast } from '@/composables/useToast'
import type { useAccountBulkProgressRuntime } from './accountBulkProgressRuntime'
import {
  useRemoteAccountImportTrackingRuntime,
} from './remoteAccountImportTrackingRuntime'

export {
  remoteImportPollDelayMs,
  remoteImportTrackingWindowMs,
} from './remoteAccountImportTrackingRuntime'

export const ACCOUNT_IMPORT_MODE_CATALOG = [
  { label: '账号密码 / 2FA 批量导入', value: 'credential_batch' },
  { label: '网页登录授权（OAuth）', value: 'oauth_login' },
  { label: '导入完整备份文件', value: 'backup_json' },
  { label: '导入 Access Token', value: 'access_token' },
  { label: '导入 Session JSON', value: 'session_json' },
  { label: '导入 CPA JSON 文件', value: 'cpa_json' },
  { label: '导入 Sub2API JSON 文件', value: 'sub2api_json' },
  { label: '从远程 CPA 服务器导入', value: 'remote_cpa' },
  { label: '从 Sub2API 服务器导入', value: 'sub2api' },
] as const

export const MAX_CREDENTIAL_BATCH_BYTES = 1024 * 1024

export function resolveImportProxyReference(
  mode: string,
  groupId: string,
  customProxy: string,
): { ok: true; proxy: string } | { ok: false; error: string } {
  const normalized = String(mode || 'global').trim().toLowerCase()
  if (normalized === 'global') return { ok: true, proxy: '' }
  if (normalized === 'direct') return { ok: true, proxy: serializeProxyReference('direct') }
  if (normalized === 'group') {
    const cleanGroup = String(groupId || '').trim()
    if (!cleanGroup) return { ok: false, error: '请先选择一个代理组' }
    return { ok: true, proxy: serializeProxyReference('group', cleanGroup) }
  }
  const cleanCustom = String(customProxy || '').trim()
  if (!cleanCustom) return { ok: false, error: '请填写自定义代理地址，或切换回默认出口' }
  return { ok: true, proxy: serializeProxyReference('custom', cleanCustom) }
}

export type AccountImportMode = typeof ACCOUNT_IMPORT_MODE_CATALOG[number]['value']

const accountImportModes = new Set<string>(ACCOUNT_IMPORT_MODE_CATALOG.map((item) => item.value))

export function isAccountImportMode(value: string): value is AccountImportMode {
  return accountImportModes.has(value)
}

type AccountImportRuntimeOptions = {
  bulkProgress: ReturnType<typeof useAccountBulkProgressRuntime>
  normalizeErrorMessage: (error: unknown) => string
  setError: (prefix: string, error: unknown, notify?: boolean) => void
  loadData: (options?: { silentErrorToast?: boolean }) => Promise<void>
  loadGroups?: (options?: { silentErrorToast?: boolean }) => Promise<void>
  trackingWindowMs?: (total: number) => number
}

function uniqueTokens(tokens: string[]) {
  return Array.from(new Set(tokens.map((token) => token.trim()).filter(Boolean)))
}

function parseTokenLines(text: string) {
  return uniqueTokens(
    text
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter((line) => line && !line.startsWith('#')),
  )
}

export function parseAccountArchive(rawText: string, label: string) {
  const text = rawText.trim()
  if (!text) throw new Error(`${label} 是空文件`)
  const parsed = JSON.parse(text)
  const candidates = accountArchiveRows(parsed)
  const accounts = candidates
    .map(normalizeAccountImportPayload)
    .filter((item): item is AccountImportPayload => Boolean(item))
  if (!accounts.length) throw new Error(`${label} 中没有找到 access_token`)
  return accounts
}

const ACCOUNT_ARCHIVE_ROW_KEYS = ['accounts', 'items', 'results'] as const
const ACCOUNT_CREDENTIAL_CONTAINER_KEYS = ['credentials', 'credential', 'tokens', 'auth'] as const

function accountRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  return value as Record<string, unknown>
}

function accountArchiveRows(value: unknown) {
  if (Array.isArray(value)) return value
  const root = accountRecord(value)
  if (!root) return []
  if (normalizeAccountImportPayload(root)) return [root]

  const rows: unknown[] = []
  for (const key of ACCOUNT_ARCHIVE_ROW_KEYS) {
    if (Array.isArray(root[key])) rows.push(...root[key])
  }
  const data = root.data
  if (Array.isArray(data)) {
    rows.push(...data)
  } else {
    const dataRecord = accountRecord(data)
    if (dataRecord) {
      if (normalizeAccountImportPayload(dataRecord)) rows.push(dataRecord)
      for (const key of ACCOUNT_ARCHIVE_ROW_KEYS) {
        if (Array.isArray(dataRecord[key])) rows.push(...dataRecord[key])
      }
    }
  }
  return rows
}

function credentialText(sources: Record<string, unknown>[], aliases: string[]) {
  for (const source of sources) {
    for (const alias of aliases) {
      const value = String(source[alias] || '').trim()
      if (value) return value
    }
  }
  return ''
}

function normalizeAccountImportPayload(value: unknown): AccountImportPayload | null {
  const source = accountRecord(value)
  if (!source) return null
  const nestedSources = ACCOUNT_CREDENTIAL_CONTAINER_KEYS
    .map((key) => accountRecord(source[key]))
    .filter((item): item is Record<string, unknown> => Boolean(item))
  const credentialSources = [...nestedSources, source]
  const accessToken = credentialText(credentialSources, ['access_token', 'accessToken', 'token'])
  if (!accessToken) return null

  const refreshToken = credentialText(credentialSources, ['refresh_token', 'refreshToken'])
  const idToken = credentialText(credentialSources, ['id_token', 'idToken'])
  return {
    ...source,
    access_token: accessToken,
    ...(refreshToken ? { refresh_token: refreshToken } : {}),
    ...(idToken ? { id_token: idToken } : {}),
  }
}

export function parseSessionJsonPayload(rawText: string) {
  const text = rawText.trim()
  if (!text) throw new Error('请先粘贴 Session JSON')
  const parsed = JSON.parse(text)
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('Session JSON 格式不正确')
  }
  const payload = normalizeAccountImportPayload(parsed)
  if (!payload) throw new Error('Session JSON 中没有找到 accessToken')
  return payload
}

export function useAccountImportRuntime(options: AccountImportRuntimeOptions) {
  const importBusy = ref(false)
  const showImportModal = ref(false)
  const importMode = ref<AccountImportMode>('credential_batch')
  const importTargetGroupValue = ref('__preserve__')

  // Credential batch import draft state (strictly in-memory; never written to browser storage)
  const credentialBatchText = ref('')
  const credentialBatchFileLabel = ref('')
  const credentialBatchSkipInvalid = ref(false)
  const credentialBatchPreview = ref<CredentialImportPreviewResponse | null>(null)
  const credentialBatchPreviewSource = ref('')
  const credentialBatchPreviewLoading = ref(false)
  const credentialBatchPreviewDirty = ref(false)
  const credentialBatchProxyMode = ref('global')
  const credentialBatchProxyGroupId = ref('')
  const credentialBatchCustomProxy = ref('')
  const credentialBatchBindProxy = ref(false)
  const activeCancellableProgressId = ref('')

  // Enhanced Web OAuth state (Codex loopback + Platform manual)
  const oauthMode = ref<OAuthLoginMode>('codex')
  const oauthEmailHint = ref('')
  const oauthCallbackText = ref('')
  const oauthSessionId = ref('')
  const oauthAuthorizeUrl = ref('')
  const oauthRedirectUriPrefix = ref('')
  const oauthCallbackListening = ref(false)
  const oauthCallbackBlocked = ref('')
  const oauthSessionState = ref<OAuthSessionState | ''>('')
  const oauthSessionSummary = ref('')
  const oauthProxyMode = ref('global')
  const oauthProxyGroupId = ref('')
  const oauthCustomProxy = ref('')
  const oauthBindProxy = ref(false)
  let oauthPollTimer: ReturnType<typeof setTimeout> | null = null
  let oauthPollInFlight = false

  const manualTokenText = ref('')
  const sessionJsonText = ref('')
  const toast = useToast()
  const confirmDialog = useConfirmDialog()

  const importModeOptions = ACCOUNT_IMPORT_MODE_CATALOG
  const targetGroupId = () => (
    importTargetGroupValue.value === '__preserve__' ? null : importTargetGroupValue.value
  )

  function stopOAuthSessionPolling() {
    if (oauthPollTimer !== null) {
      clearTimeout(oauthPollTimer)
      oauthPollTimer = null
    }
  }

  function scheduleOAuthSessionPoll() {
    stopOAuthSessionPolling()
    if (
      !showImportModal.value
      || !oauthSessionId.value
      || oauthMode.value !== 'codex'
      || !oauthCallbackListening.value
      || (oauthSessionState.value !== 'waiting' && oauthSessionState.value !== 'exchanging')
    ) {
      return
    }
    oauthPollTimer = setTimeout(() => {
      void pollOAuthSessionOnce()
    }, 1000)
  }

  async function pollOAuthSessionOnce() {
    if (oauthPollInFlight) return
    const sid = oauthSessionId.value.trim()
    if (!sid || !showImportModal.value) {
      stopOAuthSessionPolling()
      return
    }
    oauthPollInFlight = true
    try {
      const status = await accountImportsApi.getOAuthLoginSession(sid)
      if (sid !== oauthSessionId.value.trim()) return
      oauthSessionState.value = status.state
      oauthCallbackListening.value = Boolean(status.callback_listening)
      oauthCallbackBlocked.value = String(status.callback_blocked || '')
      if (status.state === 'done') {
        stopOAuthSessionPolling()
        const label = status.account_label || status.account_id || '账号'
        const quotaPart = status.quota_label ? ` · 生图额度 ${status.quota_label}` : ''
        oauthSessionSummary.value = status.error
          ? `账号 ${label} 已入池，额度同步失败：${status.error}`
          : `账号 ${label} 已通过本机回调授权入池${quotaPart}`
        toast.success(`网页授权成功：${label}${quotaPart}`)
        refreshAccountListInBackground()
        return
      }
      if (status.state === 'failed') {
        stopOAuthSessionPolling()
        oauthSessionSummary.value = status.error || '网页授权失败，请重新生成授权链接'
        toast.error(oauthSessionSummary.value)
        return
      }
      if (status.state === 'canceled') {
        stopOAuthSessionPolling()
        oauthSessionSummary.value = status.error || '当前授权会话已取消'
        return
      }
      scheduleOAuthSessionPoll()
    } catch {
      // Transient poll error; keep polling only while session is active and modal is open.
      scheduleOAuthSessionPoll()
    } finally {
      oauthPollInFlight = false
    }
  }

  function resumeOAuthSessionPolling() {
    scheduleOAuthSessionPoll()
  }

  function setCredentialBatchText(value: string) {
    credentialBatchText.value = value
    credentialBatchPreviewDirty.value = (
      credentialBatchPreview.value !== null
      && value !== credentialBatchPreviewSource.value
    )
  }

  function clearCredentialBatch() {
    credentialBatchText.value = ''
    credentialBatchFileLabel.value = ''
    credentialBatchPreview.value = null
    credentialBatchPreviewSource.value = ''
    credentialBatchPreviewDirty.value = false
  }

  async function previewCredentialBatch() {
    const raw = credentialBatchText.value
    if (!raw.trim()) {
      toast.warning('请先选择 TXT 文件或在文本框输入账号列表')
      return null
    }
    if (new TextEncoder().encode(raw).length > MAX_CREDENTIAL_BATCH_BYTES) {
      toast.error('账号列表超过 1 MiB，请分批导入')
      return null
    }
    credentialBatchPreviewLoading.value = true
    try {
      const preview = await accountImportsApi.previewCredentialImport(raw)
      credentialBatchPreview.value = preview
      credentialBatchPreviewSource.value = raw
      credentialBatchPreviewDirty.value = false
      if (preview.error_count > 0 && !credentialBatchSkipInvalid.value) {
        toast.warning(`已检查：${preview.count} 条有效，${preview.error_count} 行格式错误，可直接修改或勾选跳过错误行`)
      } else if (preview.error_count > 0) {
        toast.info(`已检查：${preview.count} 条有效（将跳过 ${preview.error_count} 行错误）`)
      } else {
        toast.success(`格式检查通过：共 ${preview.count} 条有效账号${preview.duplicates ? `（去重 ${preview.duplicates} 条）` : ''}`)
      }
      return preview
    } catch (error) {
      credentialBatchPreview.value = null
      options.setError('检查账号格式失败', error)
      return null
    } finally {
      credentialBatchPreviewLoading.value = false
    }
  }

  async function loadCredentialBatchFile(file: File | null | undefined) {
    if (!file || importBusy.value) return
    if (file.size > MAX_CREDENTIAL_BATCH_BYTES) {
      toast.error('请选择小于 1 MiB 的 TXT 文件')
      return
    }
    if (!/\.txt$/i.test(file.name) && file.type !== 'text/plain') {
      toast.error('请使用 .txt 文本文件')
      return
    }
    try {
      const text = await file.text()
      credentialBatchFileLabel.value = `${file.name} · ${Math.max(1, Math.ceil(file.size / 1024))} KiB（已填入下方文本框，可直接编辑）`
      credentialBatchText.value = text
      credentialBatchPreviewDirty.value = true
      await previewCredentialBatch()
    } catch (error) {
      options.setError('读取 TXT 文件失败', error)
    }
  }

  async function requestCancelActiveImport() {
    const progressId = activeCancellableProgressId.value.trim()
    if (!progressId) return false
    try {
      await accountsApi.cancelOperation(progressId)
      toast.info('已请求停止导入，正在等待当前账号收尾...')
      return true
    } catch (error) {
      options.setError('停止导入失败', error)
      return false
    }
  }

  async function startCredentialBatchImport() {
    if (importBusy.value) return
    const text = credentialBatchText.value
    if (!text.trim()) {
      toast.warning('请先选择 TXT 文件或输入账号列表')
      return
    }
    const proxyCheck = resolveImportProxyReference(
      credentialBatchProxyMode.value,
      credentialBatchProxyGroupId.value,
      credentialBatchCustomProxy.value,
    )
    if (!proxyCheck.ok) {
      toast.warning(proxyCheck.error)
      return
    }

    let preview = credentialBatchPreview.value
    if (!preview || credentialBatchPreviewDirty.value || text !== credentialBatchPreviewSource.value) {
      preview = await previewCredentialBatch()
      if (!preview) return
    }
    if (!preview.count) {
      toast.warning('没有可导入的有效账号，请检查文本框内容')
      return
    }
    if (preview.error_count > 0 && !credentialBatchSkipInvalid.value) {
      toast.warning(`仍有 ${preview.error_count} 行格式错误：请直接修改，或勾选「跳过格式错误行，仅导入有效账号」`)
      return
    }

    importBusy.value = true
    showImportModal.value = false
    await options.bulkProgress.start('账号密码 / 2FA 批量导入', preview.count, 'import', {
      stoppable: true,
    })
    options.bulkProgress.update({
      total: preview.count,
      processed: 0,
      stage: 'read_credentials',
      stage_label: '准备后台登录与入池',
    })

    try {
      const started = await accountImportsApi.startCredentialImport({
        text,
        skip_invalid: credentialBatchSkipInvalid.value,
        proxy: proxyCheck.proxy,
        bind_proxy_to_accounts: credentialBatchProxyMode.value !== 'global' && credentialBatchBindProxy.value,
        target_group_id: targetGroupId(),
      })
      activeCancellableProgressId.value = started.progress_id
      const polled = await accountsApi.pollOperationById(
        started.progress_id,
        (progress) => {
          options.bulkProgress.update({
            ...progress,
            total: Math.max(1, Number(progress.total || started.total)),
            processed: Math.min(Number(progress.total || started.total), Number(progress.processed || 0)),
            done: false,
          })
        },
        { targetCount: started.total },
      )
      const finalProgress = polled.progress
      if (!finalProgress) throw new Error('批量导入响应缺少进度投影')
      options.bulkProgress.finish({
        ...finalProgress,
        total: Number(finalProgress.total || started.total),
        processed: Number(finalProgress.processed || started.total),
      })
      const failedCount = Array.isArray(finalProgress.result?.errors) ? finalProgress.result.errors.length : 0
      const cancelled = Boolean(finalProgress.cancelled || finalProgress.result?.cancelled)
      if (failedCount === 0 && !cancelled) {
        clearCredentialBatch()
      }
      refreshAccountListInBackground()
    } catch (error) {
      const message = options.normalizeErrorMessage(error)
      options.bulkProgress.fail(
        preview.count,
        Number(options.bulkProgress.refreshProgress.value?.processed || 0),
        message,
      )
      options.setError('账号批量导入失败', error, false)
      refreshAccountListInBackground()
    } finally {
      activeCancellableProgressId.value = ''
      importBusy.value = false
      options.bulkProgress.end()
    }
  }

  function setImportMode(mode: AccountImportMode) {
    importMode.value = mode
    if (mode === 'oauth_login') {
      scheduleOAuthSessionPoll()
    } else {
      stopOAuthSessionPolling()
    }
  }

  async function openImportModal(mode: AccountImportMode = 'credential_batch') {
    if (options.bulkProgress.batchBusy.value) {
      toast.warning('请等待当前账号任务完成')
      return
    }
    options.bulkProgress.close()
    showImportModal.value = true
    setImportMode(mode)
    void options.loadGroups?.({ silentErrorToast: true })
  }

  function closeImportModal() {
    if (importBusy.value) return
    stopOAuthSessionPolling()
    showImportModal.value = false
  }

  onUnmounted(() => {
    stopOAuthSessionPolling()
  })

  function refreshAccountListInBackground() {
    void options.loadData({ silentErrorToast: true }).catch(() => {})
  }

  const remoteImportTracking = useRemoteAccountImportTrackingRuntime({
    bulkProgress: options.bulkProgress,
    onFinished: refreshAccountListInBackground,
    trackingWindowMs: options.trackingWindowMs,
  })

  async function promptRemoveImportedAbnormalAccounts(importedAccountIds: string[], errorCount: number) {
    if (
      errorCount <= 0
      || importedAccountIds.length === 0
    ) return

    let preview: Awaited<ReturnType<typeof accountsApi.cleanupImportedAbnormalAccounts>>
    try {
      preview = await accountsApi.cleanupImportedAbnormalAccounts(importedAccountIds, false)
    } catch (error) {
      options.setError('检查本次确认失效账号失败，已先保留', error)
      return
    }

    if (!preview.abnormal) {
      toast.info('本次导入有同步失败，但没有确认失效账号；暂时检测失败的账号会保留')
      return
    }

    const confirmed = await confirmDialog.ask({
      title: '移除本次确认失效账号？',
      message: `本次导入同步失败 ${errorCount} 个。\n后端确认其中 ${preview.abnormal} 个账号鉴权已经失效，是否直接删除？\n\n只会删除本次导入且已确认失效的账号；正常、限流、暂时检测失败和历史账号都会保留。`,
      confirmText: `删除 ${preview.abnormal} 个`,
      cancelText: '先保留',
    })

    if (!confirmed) return

    try {
      const result = await accountsApi.cleanupImportedAbnormalAccounts(importedAccountIds, true)
      options.bulkProgress.appendEvents(result.events || [])
    } catch (error) {
      options.setError('移除本次确认失效账号失败', error, false)
    } finally {
      await options.loadData({ silentErrorToast: true })
    }
  }

  async function importTokenBatch(tokens: string[], sourceType: AccountSourceType, title: string) {
    const normalizedTokens = uniqueTokens(tokens)
    if (!normalizedTokens.length) {
      toast.warning('没有可导入的 access token')
      return
    }
    await importCredentialPayloadBatch(
      normalizedTokens.map((accessToken) => ({
        access_token: accessToken,
      })),
      sourceType,
      title,
    )
  }

  async function importCredentialPayloadBatch(
    accountPayloads: AccountImportPayload[],
    sourceType: AccountSourceType,
    title: string,
  ) {
    const result = await importAccountPayloadBatch(
      accountPayloads.map((payload) => ({ ...payload, source_type: sourceType })),
      sourceType,
      title,
      true,
    )
    if (!result) return
    if (result.added + result.skipped + result.synced > 0) {
      manualTokenText.value = ''
      sessionJsonText.value = ''
    }
    if (result.errors.length > 0) {
      await promptRemoveImportedAbnormalAccounts(result.importedAccountIds, result.errors.length)
    }
  }

  function operationErrorText(value: unknown) {
    if (typeof value === 'string') return value.trim()
    if (!value || typeof value !== 'object') return ''
    const item = value as { id?: unknown; code?: unknown; message?: unknown }
    return [item.id, item.code, item.message]
      .map((part) => String(part || '').trim())
      .filter(Boolean)
      .join(': ')
  }

  async function importAccountPayloadBatch(
    accountPayloads: AccountImportPayload[],
    sourceType: AccountSourceType,
    title: string,
    syncAfterImport = false,
    restore = false,
    alreadyConfirmed = false,
    progressAlreadyStarted = false,
  ) {
    const behavior = restore
      ? '完整备份会恢复凭据、配置与状态；已存在账号会覆盖更新。'
      : syncAfterImport
        ? '已存在账号会更新凭据；导入后同步账号与额度。'
        : '已存在账号会更新凭据和配置。'
    if (!alreadyConfirmed) {
      const confirmed = await confirmDialog.ask({
        title,
        message: `即将导入 ${accountPayloads.length} 个账号。${behavior}是否继续？`,
        confirmText: '确认导入',
        cancelText: '取消',
      })
      if (!confirmed) return
    }

    importBusy.value = true
    showImportModal.value = false
    const total = accountPayloads.length
    if (!progressAlreadyStarted) {
      await options.bulkProgress.start(title, total, 'import')
    }
    options.bulkProgress.update({
      total,
      processed: 0,
      stage: 'read_credentials',
      stage_label: '读取凭据',
    })
    let added = 0
    let skipped = 0
    let synced = 0
    let importedAccountIds: string[] = []
    const errors: string[] = []
    let accountsSaved = false
    try {
      options.bulkProgress.update({
        total,
        processed: 0,
        stage: 'save_accounts',
        stage_label: '保存账号',
      })
      const result = await accountsApi.importAccounts(accountPayloads, sourceType, {
        syncAfterImport: false,
        restore,
        returnItems: false,
        targetGroupId: targetGroupId(),
      })
      accountsSaved = true
      added = Math.max(0, Number(result.added || 0))
      skipped = Math.max(0, Number(result.skipped || 0))
      importedAccountIds = Array.from(new Set(result.updated_ids || []))
      errors.push(...(Array.isArray(result.errors) ? result.errors.filter(Boolean) : []))
      options.bulkProgress.appendEvents(result.events || [])

      if (syncAfterImport && importedAccountIds.length > 0) {
        options.bulkProgress.update({
          total,
          processed: 0,
          stage: 'sync_accounts',
          stage_label: '同步账号与额度',
        })
        const syncResult = await accountsApi.syncAccountsWithProgress(
          importedAccountIds,
          (progress) => {
            options.bulkProgress.update({
              ...progress,
              total,
              processed: Math.min(total, Number(progress.processed || 0)),
              done: false,
              stage: 'sync_accounts',
              stage_label: '同步账号与额度',
            })
          },
          importedAccountIds.length,
        )
        synced = Math.max(0, Number(syncResult.progress?.result?.synced || 0))
        errors.push(
          ...(syncResult.progress?.result?.errors || [])
            .map(operationErrorText)
            .filter(Boolean),
        )
      }

      const importResult = { added, skipped, synced, failed: errors.length }
      options.bulkProgress.finish({
        total,
        processed: total,
        stage: 'completed',
        stage_label: '完成',
        import_result: importResult,
      })
      refreshAccountListInBackground()
      return { ...importResult, errors, importedAccountIds }
    } catch (error) {
      const message = options.normalizeErrorMessage(error)
      if (accountsSaved) {
        errors.push(message)
      }
      options.bulkProgress.finish({
        total,
        processed: accountsSaved
          ? Math.max(0, Number(options.bulkProgress.refreshProgress.value?.processed || 0))
          : 0,
        stage: 'completed',
        stage_label: '完成',
        error: accountsSaved ? `账号已保存，后续同步未完成：${message}` : message,
        import_result: {
          added,
          skipped,
          synced,
          failed: Math.max(1, errors.length),
        },
      })
      options.setError(accountsSaved ? `${title}已保存，但同步失败` : `${title}失败`, error, false)
      if (accountsSaved) {
        refreshAccountListInBackground()
        return {
          added,
          skipped,
          synced,
          failed: Math.max(1, errors.length),
          errors,
          importedAccountIds,
        }
      }
    } finally {
      importBusy.value = false
      options.bulkProgress.end()
    }
  }

  async function importManualTokenText() {
    await importTokenBatch(parseTokenLines(manualTokenText.value), 'web', '导入 Access Token')
  }

  async function importTokenTextFile(file: File | null | undefined) {
    if (!file) return
    importBusy.value = true
    try {
      const text = await file.text()
      manualTokenText.value = text
    } catch (error) {
      options.setError('读取 Access Token 文件失败', error)
      return
    } finally {
      importBusy.value = false
    }
    await importManualTokenText()
  }

  async function importSessionJson() {
    try {
      await importCredentialPayloadBatch(
        [parseSessionJsonPayload(sessionJsonText.value)],
        'web',
        '导入 Session JSON',
      )
    } catch (error) {
      options.setError('解析 Session JSON 失败', error)
    }
  }

  async function startOAuthLogin() {
    const proxyCheck = resolveImportProxyReference(
      oauthProxyMode.value,
      oauthProxyGroupId.value,
      oauthCustomProxy.value,
    )
    if (!proxyCheck.ok) {
      toast.warning(proxyCheck.error)
      return
    }
    stopOAuthSessionPolling()
    importBusy.value = true
    try {
      const result = await accountImportsApi.startOAuthLogin({
        mode: oauthMode.value,
        email_hint: oauthEmailHint.value,
        proxy: proxyCheck.proxy,
        bind_proxy_to_account: oauthProxyMode.value !== 'global' && oauthBindProxy.value,
        target_group_id: targetGroupId(),
      })
      oauthSessionId.value = String(result.session_id || '')
      oauthAuthorizeUrl.value = String(result.authorize_url || '')
      oauthRedirectUriPrefix.value = String(result.redirect_uri_prefix || '')
      oauthCallbackListening.value = Boolean(result.callback_listening)
      oauthCallbackBlocked.value = String(result.callback_blocked || '')
      oauthSessionState.value = 'waiting'
      oauthSessionSummary.value = ''
      oauthCallbackText.value = ''
      if (!oauthSessionId.value || !oauthAuthorizeUrl.value) {
        throw new Error('后端没有返回完整的 OAuth 授权会话')
      }
      toast.success(
        result.mode === 'codex' && result.callback_listening
          ? '授权链接已生成（已开启本机 1455 自动回调监听）'
          : 'OAuth 授权链接已生成，可点击打开或复制链接',
      )
      scheduleOAuthSessionPoll()
    } catch (error) {
      options.setError('生成 OAuth 授权链接失败', error)
    } finally {
      importBusy.value = false
    }
  }

  async function cancelOAuthLogin() {
    stopOAuthSessionPolling()
    const sid = oauthSessionId.value.trim()
    if (!sid) return
    try {
      await accountImportsApi.cancelOAuthLogin(sid)
    } catch {
      // Session may have already expired or completed.
    }
    oauthSessionId.value = ''
    oauthAuthorizeUrl.value = ''
    oauthRedirectUriPrefix.value = ''
    oauthCallbackListening.value = false
    oauthCallbackBlocked.value = ''
    oauthSessionState.value = 'canceled'
    oauthSessionSummary.value = '已取消当前网页授权会话'
    oauthCallbackText.value = ''
  }

  function openOAuthAuthorizeUrl() {
    if (!oauthAuthorizeUrl.value) {
      void startOAuthLogin()
      return
    }
    window.open(oauthAuthorizeUrl.value, '_blank', 'noopener,noreferrer')
  }

  async function copyOAuthAuthorizeUrl() {
    const value = oauthAuthorizeUrl.value.trim()
    if (!value) {
      toast.warning('请先生成 OAuth 授权链接')
      return
    }
    try {
      await navigator.clipboard.writeText(value)
      toast.success('授权链接已复制')
    } catch (error) {
      options.setError('复制 OAuth 授权链接失败', error)
    }
  }

  async function finishOAuthLogin() {
    const sessionId = oauthSessionId.value.trim()
    const callback = oauthCallbackText.value.trim()
    if (!sessionId) {
      toast.warning('请先生成 OAuth 授权链接')
      return
    }
    if (!callback) {
      toast.warning('请先粘贴 callback URL 或 code')
      return
    }
    const proxyCheck = resolveImportProxyReference(
      oauthProxyMode.value,
      oauthProxyGroupId.value,
      oauthCustomProxy.value,
    )
    if (!proxyCheck.ok) {
      toast.warning(proxyCheck.error)
      return
    }

    stopOAuthSessionPolling()
    importBusy.value = true
    showImportModal.value = false
    await options.bulkProgress.start('网页 OAuth 登录导入', 1, 'import')
    options.bulkProgress.update({
      total: 1,
      processed: 0,
      stage: 'save_accounts',
      stage_label: '换取令牌并同步生图额度',
    })
    let added = 0
    let skipped = 0
    let synced = 0
    let accountIds: string[] = []
    const errors: string[] = []
    let credentialsSaved = false
    try {
      const result = await accountImportsApi.finishOAuthLogin({
        session_id: sessionId,
        callback,
        target_group_id: targetGroupId(),
        proxy: proxyCheck.proxy,
        bind_proxy_to_account: oauthProxyMode.value !== 'global' && oauthBindProxy.value,
      })
      credentialsSaved = true
      added = Math.max(0, Number(result.added || 0))
      skipped = Math.max(0, Number(result.skipped || 0))
      synced = Math.max(0, Number(result.synced || 0))
      accountIds = Array.from(new Set(result.updated_ids || []))
      options.bulkProgress.appendEvents(result.events || [])
      errors.push(
        ...(result.errors || [])
          .map(operationErrorText)
          .filter(Boolean),
      )

      if (synced === 0 && errors.length === 0 && accountIds.length > 0) {
        options.bulkProgress.update({
          total: 1,
          processed: 0,
          stage: 'sync_accounts',
          stage_label: '同步账号与额度',
        })
        const syncResult = await accountsApi.syncAccountsWithProgress(
          accountIds,
          (progress) => {
            options.bulkProgress.update({
              ...progress,
              total: 1,
              processed: Math.min(1, Number(progress.processed || 0)),
              done: false,
              stage: 'sync_accounts',
              stage_label: '同步账号与额度',
            })
          },
          accountIds.length,
        )
        synced = Math.max(0, Number(syncResult.progress?.result?.synced || 0))
        errors.push(
          ...(syncResult.progress?.result?.errors || [])
            .map(operationErrorText)
            .filter(Boolean),
        )
      }

      options.bulkProgress.finish({
        total: 1,
        processed: 1,
        stage: 'completed',
        stage_label: '完成',
        import_result: { added, skipped, synced, failed: errors.length },
      })
      oauthEmailHint.value = ''
      oauthCallbackText.value = ''
      oauthSessionId.value = ''
      oauthAuthorizeUrl.value = ''
      oauthRedirectUriPrefix.value = ''
      oauthCallbackListening.value = false
      oauthCallbackBlocked.value = ''
      oauthSessionState.value = ''
      oauthSessionSummary.value = ''
      refreshAccountListInBackground()
    } catch (error) {
      const message = options.normalizeErrorMessage(error)
      if (credentialsSaved) {
        errors.push(message)
      }
      options.bulkProgress.finish({
        total: 1,
        processed: credentialsSaved ? 1 : 0,
        stage: 'completed',
        stage_label: '完成',
        error: credentialsSaved ? `凭据已保存，后续同步未完成：${message}` : message,
        import_result: {
          added,
          skipped,
          synced,
          failed: Math.max(1, errors.length),
        },
      })
      options.setError(credentialsSaved ? 'OAuth 凭据已保存，但同步失败' : 'OAuth 登录导入失败', error, false)
      if (credentialsSaved) {
        oauthEmailHint.value = ''
        oauthCallbackText.value = ''
        oauthSessionId.value = ''
        oauthAuthorizeUrl.value = ''
        oauthRedirectUriPrefix.value = ''
        oauthCallbackListening.value = false
        oauthCallbackBlocked.value = ''
        oauthSessionState.value = ''
        oauthSessionSummary.value = ''
        refreshAccountListInBackground()
      }
    } finally {
      importBusy.value = false
      options.bulkProgress.end()
    }
  }

  const updateRemoteImportProgress = remoteImportTracking.updateProgress
  async function startRemoteImportTracking(request: RemoteAccountImportStarted) {
    showImportModal.value = false
    await remoteImportTracking.start(request)
  }
  const stopRemoteImportTracking = remoteImportTracking.stop
  const resumeRemoteImportTracking = remoteImportTracking.resume

  async function importLocalAccountFiles(files: FileList | File[] | null | undefined) {
    const fileList = Array.from(files || [])
    if (!fileList.length) return
    const restoringBackup = importMode.value === 'backup_json'
    const importingSub2API = importMode.value === 'sub2api_json'
    const title = restoringBackup
      ? '导入完整备份文件'
      : importingSub2API
        ? '导入 Sub2API JSON 文件'
        : '导入 CPA JSON 文件'
    const confirmed = await confirmDialog.ask({
      title,
      message: restoringBackup
        ? `即将读取 ${fileList.length} 个备份文件并恢复其中的账号凭据、配置与状态。是否继续？`
        : `即将读取 ${fileList.length} 个 ${importingSub2API ? 'Sub2API' : 'CPA'} JSON 文件，保存账号后同步账号与额度。是否继续？`,
      confirmText: '确认导入',
      cancelText: '取消',
    })
    if (!confirmed) return

    importBusy.value = true
    showImportModal.value = false
    await options.bulkProgress.start(title, fileList.length, 'import')
    options.bulkProgress.update({
      total: fileList.length,
      processed: 0,
      stage: 'read_credentials',
      stage_label: '读取凭据',
    })
    await nextTick()
    try {
      const accountPayloads: AccountImportPayload[] = []
      for (const [index, file] of fileList.entries()) {
        const text = await file.text()
        accountPayloads.push(...parseAccountArchive(text, file.name))
        options.bulkProgress.update({
          total: fileList.length,
          processed: index + 1,
          stage: 'read_credentials',
          stage_label: '读取凭据',
        })
        await nextTick()
      }
      if (restoringBackup) {
        await importAccountPayloadBatch(
          accountPayloads,
          'codex',
          title,
          false,
          true,
          true,
          true,
        )
      } else {
        await importAccountPayloadBatch(accountPayloads, 'codex', title, true, false, true, true)
      }
    } catch (error) {
      const message = options.normalizeErrorMessage(error)
      options.bulkProgress.finish({
        total: fileList.length,
        processed: Math.max(0, Number(options.bulkProgress.refreshProgress.value?.processed || 0)),
        stage: 'completed',
        stage_label: '完成',
        error: message,
        import_result: { added: 0, skipped: 0, synced: 0, failed: 1 },
      })
      options.bulkProgress.end()
      options.setError(`${title}失败`, error, false)
    } finally {
      importBusy.value = false
    }
  }

  return {
    importBusy,
    showImportModal,
    importMode,
    importModeOptions,
    importTargetGroupValue,
    credentialBatchText,
    credentialBatchFileLabel,
    credentialBatchSkipInvalid,
    credentialBatchPreview,
    credentialBatchPreviewLoading,
    credentialBatchPreviewDirty,
    credentialBatchProxyMode,
    credentialBatchProxyGroupId,
    credentialBatchCustomProxy,
    credentialBatchBindProxy,
    oauthMode,
    oauthEmailHint,
    oauthCallbackText,
    oauthSessionId,
    oauthAuthorizeUrl,
    oauthRedirectUriPrefix,
    oauthCallbackListening,
    oauthCallbackBlocked,
    oauthSessionState,
    oauthSessionSummary,
    oauthProxyMode,
    oauthProxyGroupId,
    oauthCustomProxy,
    oauthBindProxy,
    manualTokenText,
    sessionJsonText,
    setImportMode,
    openImportModal,
    closeImportModal,
    setCredentialBatchText,
    loadCredentialBatchFile,
    previewCredentialBatch,
    clearCredentialBatch,
    startCredentialBatchImport,
    requestCancelActiveImport,
    importManualTokenText,
    importTokenTextFile,
    importSessionJson,
    startOAuthLogin,
    cancelOAuthLogin,
    openOAuthAuthorizeUrl,
    copyOAuthAuthorizeUrl,
    finishOAuthLogin,
    stopOAuthSessionPolling,
    resumeOAuthSessionPolling,
    importLocalAccountFiles,
    updateRemoteImportProgress,
    startRemoteImportTracking,
    stopRemoteImportTracking,
    resumeRemoteImportTracking,
  }
}
