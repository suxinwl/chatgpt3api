<template>
  <div class="space-y-3">
    <ImportModePanel
      title="账号密码 / 2FA 批量导入"
      description="选择或拖入 TXT 文件后内容会直接填入下方文本框，可就地改错并检查格式；全程后台 HTTP 自动登录（不弹浏览器），成功后立即入池并探测生图额度。"
    />

    <SurfaceBox tone="muted" density="compact" class="space-y-1.5 text-xs">
      <p class="font-medium text-foreground">
        支持格式（每行一条，分隔符兼容 <code class="font-mono">----</code> 与 <code class="font-mono">---</code>，单批最多 {{ maxAccounts }} 条）：
      </p>
      <ul class="space-y-1 text-muted-foreground">
        <li><span class="font-medium text-foreground">标准三字段：</span><code class="font-mono">邮箱----密码----2FA密钥</code></li>
        <li><span class="font-medium text-foreground">带邮箱链接：</span><code class="font-mono">邮箱----密码----2FA密钥----https://mail.xxx/...</code>（仅用前三段登录，不访问链接）</li>
        <li><span class="font-medium text-foreground">带 Token / 五字段：</span><code class="font-mono">邮箱----密码----2FA密钥----eyJhbGci...[----rt_...]</code>（有效 Token 优先复用，过期自动重登）</li>
        <li><span class="font-medium text-foreground">无 2FA：</span><code class="font-mono">邮箱----密码</code>（若账号要求额外验证可能失败）</li>
      </ul>
    </SurfaceBox>

    <div
      class="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-dashed px-4 py-3 text-xs transition-colors"
      :class="[
        dragging ? 'border-primary bg-primary/5' : 'border-border bg-muted/20',
        busy ? 'pointer-events-none opacity-60' : 'cursor-pointer hover:border-primary/60',
      ]"
      role="button"
      tabindex="0"
      aria-label="选择或拖入 TXT 账号文件"
      @click="openFilePicker"
      @keydown.enter.prevent="openFilePicker"
      @keydown.space.prevent="openFilePicker"
      @dragenter.prevent="dragging = true"
      @dragover.prevent="dragging = true"
      @dragleave.prevent="dragging = false"
      @drop.prevent="handleDrop"
    >
      <div class="min-w-0 flex-1 space-y-0.5">
        <p class="font-medium text-foreground">选择或拖入 .txt 账号文件（加载后可在下方直接编辑）</p>
        <p class="truncate text-muted-foreground" :title="fileLabel || undefined">
          {{ fileLabel || '文件内容会直接填入下方文本框，发现格式错误行可直接改好后再导入。' }}
        </p>
      </div>
      <Button
        size="xs"
        variant="outline"
        :disabled="busy"
        @click.stop="openFilePicker"
      >
        选择 TXT 文件
      </Button>
      <input
        ref="fileInputRef"
        type="file"
        accept=".txt,text/plain"
        class="hidden"
        @change="handleFileChange"
      />
    </div>

    <div class="space-y-1.5">
      <div class="flex items-center justify-between gap-2 text-xs">
        <label class="ui-field-label !mb-0" for="credential-batch-textarea">
          账号列表文本框（可直接粘贴或编辑修正）
        </label>
        <span class="tabular-nums text-muted-foreground">{{ nonEmptyLineCount }} 行有效文本</span>
      </div>
      <textarea
        id="credential-batch-textarea"
        :value="text"
        rows="8"
        spellcheck="false"
        autocomplete="off"
        autocapitalize="off"
        autocorrect="off"
        class="ui-textarea-sm font-mono"
        :disabled="busy"
        placeholder="user1@example.com----password----BASE32TOTPSECRET&#10;user2@example.com----password----BASE32TOTPSECRET----https://mail.xxx.store/...&#10;user3@example.com----password----BASE32TOTPSECRET----eyJhbGci...&#10;user4@example.com----password----BASE32TOTPSECRET----eyJhbGci...----rt_refresh_token"
        @input="emit('update:text', ($event.target as HTMLTextAreaElement).value)"
      ></textarea>
      <p class="text-[11px] leading-5 text-muted-foreground">
        预览、日志与操作事件仅显示脱敏邮箱；密码与 2FA 密钥仅保存在账号库供后台登录与 RT 失效自动重登，不会外传邮箱链接。
      </p>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <Button
          size="xs"
          variant="outline"
          :disabled="busy || previewLoading || !text.trim()"
          @click="emit('preview')"
        >
          {{ previewLoading ? '检查中...' : '检查账号格式' }}
        </Button>
        <Button
          size="xs"
          variant="outline"
          :disabled="busy || !text"
          @click="emit('clear')"
        >
          清空输入
        </Button>
      </div>
      <label class="inline-flex items-center gap-2 text-xs text-foreground">
        <Checkbox
          :model-value="skipInvalid"
          :disabled="busy"
          @update:model-value="emit('update:skipInvalid', Boolean($event))"
        />
        <span>跳过格式错误行，仅导入有效账号</span>
      </label>
    </div>

    <SurfaceBox tone="muted" density="compact" class="space-y-2.5 text-xs">
      <div class="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
        <label class="block">
          <span class="ui-field-label">本次导入代理</span>
          <GroupedSelectMenu
            :model-value="proxyMode"
            :options="proxyModeOptions"
            :disabled="busy"
            aria-label="批量导入代理模式"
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
            aria-label="批量导入代理组"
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
            placeholder="http://127.0.0.1:7890 或 socks5://host:port"
            :disabled="busy"
            @update:model-value="emit('update:customProxy', $event.trim())"
          />
        </label>

        <div v-else class="flex items-end pb-1.5 text-muted-foreground">
          {{ proxyMode === 'direct' ? '本次后台登录与额度检测将强制直连，忽略系统默认代理。' : '留空将沿用平台默认出口。' }}
        </div>
      </div>

      <label v-if="proxyMode !== 'global'" class="inline-flex items-center gap-2 text-xs text-foreground">
        <Checkbox
          :model-value="bindProxyToAccounts"
          :disabled="busy"
          @update:model-value="emit('update:bindProxyToAccounts', Boolean($event))"
        />
        <span>同时将该代理绑定为本次导入账号的默认代理</span>
      </label>
    </SurfaceBox>

    <div v-if="preview" class="space-y-2.5 rounded-xl border border-border bg-card p-3">
      <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
        <span class="font-medium text-foreground">格式检查预览</span>
        <div class="flex flex-wrap items-center gap-1.5">
          <StateBadge tone="success" size="xs">{{ preview.count }} 条有效</StateBadge>
          <StateBadge v-if="preview.duplicates > 0" tone="warning" size="xs">{{ preview.duplicates }} 条重复</StateBadge>
          <StateBadge v-if="preview.error_count > 0" tone="error" size="xs">{{ preview.error_count }} 条错误</StateBadge>
          <StateBadge v-if="previewDirty" tone="info" size="xs">文本已修改 · 提交前将自动重检</StateBadge>
        </div>
      </div>

      <SurfaceBox
        v-if="preview.errors.length > 0"
        tone="muted"
        density="compact"
        class="border-rose-500/30 bg-rose-500/5 text-xs text-rose-600 dark:text-rose-400"
      >
        <p class="font-medium">
          以下行存在格式错误，请直接在上方文本框修改，或勾选「跳过格式错误行，仅导入有效账号」：
        </p>
        <ul class="mt-1.5 max-h-32 list-disc space-y-0.5 overflow-y-auto pl-4">
          <li v-for="err in preview.errors.slice(0, 20)" :key="`${err.line}-${err.reason}`">
            第 {{ err.line }} 行：{{ err.reason }}
          </li>
        </ul>
      </SurfaceBox>

      <div v-if="preview.rows.length > 0" class="max-h-52 overflow-auto rounded-lg border border-border">
        <table class="w-full min-w-[34rem] border-collapse text-left text-xs">
          <thead class="sticky top-0 bg-muted/80 text-muted-foreground backdrop-blur-sm">
            <tr>
              <th class="px-2.5 py-1.5 font-medium">行号</th>
              <th class="px-2.5 py-1.5 font-medium">脱敏邮箱</th>
              <th class="px-2.5 py-1.5 font-medium">识别格式</th>
              <th class="px-2.5 py-1.5 font-medium">2FA</th>
              <th class="px-2.5 py-1.5 font-medium">待执行动作</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-border/70">
            <tr v-for="row in preview.rows" :key="row.line">
              <td class="px-2.5 py-1.5 tabular-nums text-muted-foreground">#{{ row.line }}</td>
              <td class="px-2.5 py-1.5 font-mono text-foreground">{{ row.masked_email }}</td>
              <td class="px-2.5 py-1.5 text-foreground">{{ row.format_label }}</td>
              <td class="px-2.5 py-1.5">
                <StateBadge :tone="row.has_2fa ? 'success' : 'muted'" size="xs">
                  {{ row.has_2fa ? '有' : '无' }}
                </StateBadge>
              </td>
              <td class="px-2.5 py-1.5 text-muted-foreground">{{ row.initial_status_label }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
      <p class="text-xs text-muted-foreground">
        {{ actionHint }}
      </p>
      <Button
        size="xs"
        variant="primary"
        :disabled="busy || previewLoading || !text.trim()"
        @click="emit('start')"
      >
        {{ busy ? '导入中...' : '导入并授权入池' }}
      </Button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button, Checkbox, GroupedSelectMenu, Input } from 'nanocat-ui'

import type { CredentialImportPreviewResponse } from '@/api/accountImports'
import ImportModePanel from '@/components/ai/ImportModePanel.vue'
import StateBadge from '@/components/ai/StateBadge.vue'
import SurfaceBox from '@/components/ai/SurfaceBox.vue'

type SelectOption = {
  label: string
  value: string
}

const props = defineProps<{
  text: string
  fileLabel: string
  skipInvalid: boolean
  preview: CredentialImportPreviewResponse | null
  previewLoading: boolean
  previewDirty: boolean
  busy: boolean
  proxyMode: string
  proxyModeOptions: readonly SelectOption[]
  proxyGroupId: string
  proxyGroupOptions: readonly SelectOption[]
  customProxy: string
  bindProxyToAccounts: boolean
  groupsLoading: boolean
}>()

const emit = defineEmits<{
  'update:text': [value: string]
  'update:skipInvalid': [value: boolean]
  'update:proxyMode': [value: string]
  'update:proxyGroupId': [value: string]
  'update:customProxy': [value: string]
  'update:bindProxyToAccounts': [value: boolean]
  loadFile: [file: File]
  preview: []
  clear: []
  start: []
}>()

const fileInputRef = ref<HTMLInputElement | null>(null)
const dragging = ref(false)
const maxAccounts = computed(() => props.preview?.max_accounts || 100)

const nonEmptyLineCount = computed(() => {
  let count = 0
  for (const raw of String(props.text || '').split(/\r?\n/)) {
    const trimmed = raw.trim()
    if (trimmed && !trimmed.startsWith('#') && !trimmed.startsWith('//')) {
      count += 1
    }
  }
  return count
})

const actionHint = computed(() => {
  if (!props.text.trim()) return '选择 TXT 文件或粘贴账号文本后即可检查格式并导入。'
  if (props.preview && props.preview.error_count > 0 && !props.skipInvalid && !props.previewDirty) {
    return `存在 ${props.preview.error_count} 行格式错误：请直接修改，或勾选「跳过格式错误行」。`
  }
  return '点击「导入并授权入池」将自动检查最新文本并在后台并发登录、入池与探测额度。'
})

function openFilePicker() {
  if (props.busy || !fileInputRef.value) return
  fileInputRef.value.value = ''
  fileInputRef.value.click()
}

function handleFileChange(event: Event) {
  const target = event.target as HTMLInputElement | null
  const file = target?.files?.[0]
  if (file) emit('loadFile', file)
  if (target) target.value = ''
}

function handleDrop(event: DragEvent) {
  dragging.value = false
  if (props.busy) return
  const file = event.dataTransfer?.files?.[0]
  if (file) emit('loadFile', file)
}
</script>
