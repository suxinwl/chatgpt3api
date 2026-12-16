<template>
  <div class="space-y-3">
    <ImportModePanel
      title="网页登录授权（OAuth）"
      description="跳转浏览器或复制链接到任意浏览器/无痕窗口完成 OpenAI 授权；入池后保存 Refresh Token 用于自动续期，并立即探测生图额度。"
    />

    <div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
      <label class="block text-xs">
        <span class="ui-field-label">OAuth 授权模式</span>
        <GroupedSelectMenu
          :model-value="oauthMode"
          :options="oauthModeOptions"
          :disabled="busy"
          aria-label="OAuth 授权模式"
          selected-indicator="none"
          block
          @update:model-value="emit('update:oauthMode', $event as 'codex' | 'platform')"
        />
      </label>

      <label class="block text-xs">
        <span class="ui-field-label">账号邮箱提示（可选）</span>
        <Input
          :model-value="emailHint"
          type="email"
          block
          placeholder="name@example.com"
          :disabled="busy"
          @update:model-value="emit('update:emailHint', $event.trim())"
        />
      </label>
    </div>

    <SurfaceBox tone="muted" density="compact" class="space-y-2.5 text-xs">
      <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <label class="block">
          <span class="ui-field-label">换取令牌与同步代理</span>
          <GroupedSelectMenu
            :model-value="proxyMode"
            :options="proxyModeOptions"
            :disabled="busy"
            aria-label="OAuth 代理模式"
            selected-indicator="none"
            block
            @update:model-value="emit('update:proxyMode', $event)"
          />
        </label>

        <label v-if="proxyMode === 'group'" class="block">
          <span class="ui-field-label">代理组（多节点）</span>
          <GroupedSelectMenu
            :model-value="proxyGroupId"
            :options="proxyGroupOptions"
            :disabled="busy || groupsLoading"
            aria-label="OAuth 代理组"
            selected-indicator="none"
            block
            @update:model-value="emit('update:proxyGroupId', $event)"
          />
        </label>

        <label v-else-if="proxyMode === 'custom'" class="block">
          <span class="ui-field-label">自定义代理地址</span>
          <Input
            :model-value="customProxy"
            block
            root-class="font-mono"
            placeholder="http://127.0.0.1:7890"
            :disabled="busy"
            @update:model-value="emit('update:customProxy', $event.trim())"
          />
        </label>

        <div v-else class="flex items-end pb-1.5 text-muted-foreground">
          {{ proxyMode === 'direct' ? '本次 OAuth 换取令牌将强制直连。' : '留空将沿用平台默认出口。' }}
        </div>
      </div>

      <label v-if="proxyMode !== 'global'" class="inline-flex items-center gap-2 text-xs text-foreground">
        <Checkbox
          :model-value="bindProxyToAccount"
          :disabled="busy"
          @update:model-value="emit('update:bindProxyToAccount', Boolean($event))"
        />
        <span>同时将该代理绑定为导入账号的默认代理</span>
      </label>
    </SurfaceBox>

    <div class="flex flex-wrap gap-2">
      <Button size="xs" variant="primary" :disabled="busy" @click="emit('start')">
        {{ authorizeUrl ? '重新生成授权链接' : '生成授权链接' }}
      </Button>
      <Button v-if="authorizeUrl" size="xs" variant="outline" :disabled="busy" @click="emit('open')">
        打开网页授权
      </Button>
      <Button v-if="authorizeUrl" size="xs" variant="outline" :disabled="busy" @click="emit('copy')">
        复制链接
      </Button>
      <Button v-if="sessionId && sessionState === 'waiting'" size="xs" variant="outline" :disabled="busy" @click="emit('cancel')">
        取消会话
      </Button>
    </div>

    <div v-if="authorizeUrl" class="space-y-2.5">
      <label class="block text-xs">
        <span class="ui-field-label">授权链接（可复制到任意浏览器或无痕窗口打开）</span>
        <Input
          :model-value="authorizeUrl"
          readonly
          block
          root-class="font-mono text-xs"
          aria-label="生成的网页授权链接"
        />
      </label>

      <SurfaceBox tone="muted" density="compact" wrap class="space-y-1 text-xs">
        <div class="flex flex-wrap items-center gap-2">
          <StateBadge :tone="statusTone" size="xs">{{ statusBadgeText }}</StateBadge>
          <span v-if="redirectUriPrefix" class="font-mono text-[11px] text-muted-foreground">
            回调地址：{{ redirectUriPrefix }}
          </span>
        </div>
        <p class="text-muted-foreground">
          {{ statusDescription }}
        </p>
      </SurfaceBox>
    </div>

    <label class="block text-xs">
      <span class="ui-field-label">Callback URL / Code（远程部署、无痕窗口或未自动回传时粘贴此处）</span>
      <textarea
        :value="callbackText"
        rows="4"
        spellcheck="false"
        autocomplete="off"
        class="ui-textarea-sm font-mono"
        :placeholder="callbackPlaceholder"
        :disabled="busy || !sessionId || sessionState === 'done'"
        @input="emit('update:callbackText', ($event.target as HTMLTextAreaElement).value.trim())"
      ></textarea>
    </label>

    <div class="flex justify-end">
      <Button
        size="xs"
        variant="primary"
        :disabled="busy || !sessionId || !callbackText.trim() || sessionState === 'done'"
        @click="emit('finish')"
      >
        {{ busy ? '导入中...' : '提交回调并导入' }}
      </Button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { Button, Checkbox, GroupedSelectMenu, Input } from 'nanocat-ui'

import type { OAuthLoginMode, OAuthSessionState } from '@/api/accountImports'
import ImportModePanel from '@/components/ai/ImportModePanel.vue'
import StateBadge from '@/components/ai/StateBadge.vue'
import SurfaceBox from '@/components/ai/SurfaceBox.vue'

type SelectOption = {
  label: string
  value: string
}

const oauthModeOptions: readonly SelectOption[] = [
  { label: 'Codex 网页授权（支持本机 1455 自动回调）', value: 'codex' },
  { label: 'Platform 网页授权（手动粘贴回调）', value: 'platform' },
]

const props = defineProps<{
  oauthMode: OAuthLoginMode
  emailHint: string
  sessionId: string
  authorizeUrl: string
  redirectUriPrefix: string
  callbackText: string
  callbackListening: boolean
  callbackBlocked: string
  sessionState: OAuthSessionState | ''
  sessionSummary: string
  busy: boolean
  proxyMode: string
  proxyModeOptions: readonly SelectOption[]
  proxyGroupId: string
  proxyGroupOptions: readonly SelectOption[]
  customProxy: string
  bindProxyToAccount: boolean
  groupsLoading: boolean
}>()

const emit = defineEmits<{
  'update:oauthMode': [value: OAuthLoginMode]
  'update:emailHint': [value: string]
  'update:callbackText': [value: string]
  'update:proxyMode': [value: string]
  'update:proxyGroupId': [value: string]
  'update:customProxy': [value: string]
  'update:bindProxyToAccount': [value: boolean]
  start: []
  open: []
  copy: []
  cancel: []
  finish: []
}>()

const statusTone = computed(() => {
  if (props.sessionState === 'done') return 'success'
  if (props.sessionState === 'failed') return 'error'
  if (props.sessionState === 'canceled') return 'muted'
  if (props.oauthMode === 'codex' && props.callbackListening) return 'info'
  return 'warning'
})

const statusBadgeText = computed(() => {
  if (props.sessionState === 'done') return '授权成功'
  if (props.sessionState === 'failed') return '授权失败'
  if (props.sessionState === 'canceled') return '已取消'
  if (props.sessionState === 'exchanging') return '换取令牌中'
  if (props.oauthMode === 'codex' && props.callbackListening) return '本机自动回调监听中'
  return '等待粘贴回调地址'
})

const statusDescription = computed(() => {
  if (props.sessionSummary) return props.sessionSummary
  if (props.oauthMode === 'codex' && props.callbackListening) {
    return '本机正在监听 127.0.0.1:1455。打开上方链接完成登录后将自动回传并入池；若在其他设备/远程浏览器登录，也可直接将跳转后的完整回调地址粘贴到下方。'
  }
  if (props.oauthMode === 'codex' && !props.callbackListening) {
    const reason = props.callbackBlocked === 'reserved' ? '端口权限受限' : '端口 1455 被占用或非本机直连'
    return `本机自动回调未启用（${reason}）。完成登录后，请复制浏览器最终跳转到的 http://localhost:1455/auth/callback?code=... 地址并粘贴到下方提交。`
  }
  return 'Platform OAuth 模式：完成登录后，将浏览器最终跳转到的 https://platform.openai.com/auth/callback?code=... 地址（或仅 code）粘贴到下方提交。'
})

const callbackPlaceholder = computed(() => (
  props.oauthMode === 'codex'
    ? 'http://localhost:1455/auth/callback?code=...&state=... 或直接粘贴 code'
    : 'https://platform.openai.com/auth/callback?code=...&state=... 或直接粘贴 code'
))
</script>
