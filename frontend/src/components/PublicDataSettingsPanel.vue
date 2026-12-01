<script setup lang="ts">
import { computed, onMounted, onScopeDispose, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import 'element-plus/es/components/message/style/css'
import { request } from '../api/client'
import { copyText } from '../clipboard'
import { errorMessage, timeLabel } from '../display'

type KeyStatus = 'active' | 'expired' | 'revoked'
type DataKey = { id: string; name: string; status: KeyStatus; created_at: number; expires_at: number | null }
type IssuedKey = { key: DataKey; token: string }
type Operation = 'create' | 'rotate' | 'revoke'
type Duration = 7 | 30 | 90 | 'unlimited'

const base = '/public-keys'
const url = location.origin + '/api/public/v1'
const example = 'curl -fsS -H "Authorization: Bearer $GPU_DATA_API_KEY" ' + JSON.stringify(url + '/summary')
const labels = { active: '有效', expired: '已过期', revoked: '已撤销' }
const tags = { active: 'success', expired: 'warning', revoked: 'info' } as const
const actions = { create: '签发 Key', rotate: '轮换 Key', revoke: '撤销 Key' }

const keys = ref<DataKey[]>([])
const loading = ref(true)
const loadError = ref('')
const visible = ref(false)
const operation = ref<Operation>('create')
const target = ref<DataKey>()
const issued = ref<IssuedKey>()
const draft = ref<{ name: string; days: Duration }>({ name: '', days: 90 })
const sectionHeading = ref<HTMLElement>()
const saving = ref(false)
const saveError = ref('')
const title = computed(() => issued.value ? '复制数据开放 Key' : actions[operation.value])
let loadRequest: AbortController | undefined
let saveRequest: AbortController | undefined
let revoked = false

async function load() {
  loadRequest?.abort()
  const controller = new AbortController()
  loadRequest = controller
  loading.value = true
  loadError.value = ''
  try {
    const rows = await request<DataKey[]>(base, { signal: controller.signal })
    if (!controller.signal.aborted) keys.value = rows
  } catch (error) {
    if (!controller.signal.aborted) loadError.value = errorMessage(error)
  } finally {
    if (loadRequest === controller) {
      loadRequest = undefined
      loading.value = false
    }
  }
}

function open(action: Operation, key?: DataKey) {
  operation.value = action
  target.value = key
  draft.value = { name: key?.name ?? '', days: key?.expires_at === null ? 'unlimited' : 90 }
  revoked = false
  saveError.value = ''
  visible.value = true
}

async function save() {
  if (saveRequest || issued.value || !visible.value) return
  const action = operation.value
  const key = target.value
  const name = draft.value.name.trim()
  if (action === 'create' ? !name : !key || (action === 'rotate' && !name)) return
  const controller = new AbortController()
  saveRequest = controller
  saving.value = true
  saveError.value = ''
  try {
    if (action === 'revoke' && key) {
      await request<void>(base + '/' + key.id, { method: 'DELETE', signal: controller.signal })
      if (controller.signal.aborted) return
      keys.value = keys.value.map(row => row.id === key.id ? { ...row, status: 'revoked' } : row)
      revoked = true
      visible.value = false
      ElMessage.success('已撤销 Key')
      return
    }
    const result = await request<IssuedKey>(key ? base + '/' + key.id + '/rotate' : base, {
      method: 'POST', body: { name, days: draft.value.days === 'unlimited' ? null : draft.value.days }, signal: controller.signal,
    })
    if (controller.signal.aborted) return
    keys.value = [result.key, ...keys.value.filter(row => row.id !== result.key.id)]
    issued.value = result
  } catch (error) {
    if (!controller.signal.aborted) saveError.value = errorMessage(error)
  } finally {
    if (saveRequest === controller) {
      saveRequest = undefined
      saving.value = false
    }
  }
}

async function copy(value: string) {
  if (await copyText(value)) ElMessage.success('已复制')
  else ElMessage.error('复制失败，请手动复制')
}

watch(visible, value => {
  if (!value) issued.value = undefined
}, { flush: 'sync' })

function restoreFocus() {
  if (revoked) sectionHeading.value?.focus()
}

onMounted(load)
onScopeDispose(() => {
  loadRequest?.abort()
  saveRequest?.abort()
  issued.value = undefined
})
</script>

<template>
  <div class="public-data-settings">
    <section class="data-section" aria-labelledby="data-keys-heading">
      <div class="data-toolbar">
        <h2 id="data-keys-heading" ref="sectionHeading" tabindex="-1">数据开放 Key</h2>
        <div class="data-toolbar-actions">
          <ElButton type="primary" :disabled="loading || !!loadError" @click="open('create')">签发 Key</ElButton>
          <ElButton :loading="loading" :disabled="visible" @click="load">刷新</ElButton>
        </div>
      </div>
      <p class="status-line">每个 Key 可读取整个账号的费用、GPU 用量和实例监控。</p>
      <ElAlert v-if="loadError" :title="loadError" type="error" :closable="false" />
      <ElSkeleton v-if="loading && !keys.length" animated :rows="3" aria-label="正在读取数据开放 Key" />
      <ElEmpty v-if="!loading && !loadError && !keys.length" description="还没有签发数据开放 Key" />
      <ul v-if="keys.length" class="data-keys">
        <li v-for="key in keys" :key="key.id" class="data-key">
          <div class="key-label">
            <strong>{{ key.name }}</strong>
            <ElTag size="small" :type="tags[key.status]">{{ labels[key.status] }}</ElTag>
          </div>
          <dl>
            <div><dt>签发</dt><dd>{{ timeLabel(key.created_at) }}</dd></div>
            <div><dt>到期</dt><dd>{{ key.expires_at === null ? '长期有效' : timeLabel(key.expires_at) }}</dd></div>
          </dl>
          <div v-if="key.status !== 'revoked'" class="key-actions">
            <ElButton :disabled="loading || !!loadError" :aria-label="'轮换 ' + key.name" @click="open('rotate', key)">轮换</ElButton>
            <ElButton type="danger" plain :disabled="loading || !!loadError" :aria-label="'撤销 ' + key.name" @click="open('revoke', key)">撤销</ElButton>
          </div>
        </li>
      </ul>
    </section>
    <section class="data-section" aria-labelledby="data-connect-heading">
      <h2 id="data-connect-heading">接口接入</h2>
      <div class="data-address">
        <code>{{ url }}</code>
        <ElButton @click="copy(url)">复制地址</ElButton>
      </div>
      <pre>{{ example }}</pre>
      <p class="status-line">在接入项目的后端配置 Key。使用反代时，请将示例地址替换为后端可访问的地址。</p>
      <div class="section-actions">
        <ElButton @click="copy(example)">复制调用示例</ElButton>
        <ElButton @click="copy(url + '/openapi.json')">复制 OpenAPI 地址</ElButton>
      </div>
    </section>

    <ElDialog v-model="visible" :title="title" width="min(500px, 92vw)" destroy-on-close
      :show-close="!saving" :close-on-click-modal="false" :close-on-press-escape="!saving" @closed="restoreFocus">
      <div v-if="issued">
        <p>Key 只显示这一次，请保存到接入项目的凭据设置。</p>
        <ElInput :model-value="issued.token" readonly autocomplete="off" aria-label="新签发的数据开放 Key" />
      </div>
      <p v-else-if="operation === 'revoke'">撤销「{{ target?.name }}」后，使用该 Key 的请求将无法读取数据。</p>
      <ElForm v-else :model="draft" :disabled="saving" label-position="top" @submit.prevent="save">
        <p v-if="operation === 'rotate'">签发新 Key 后，「{{ target?.name }}」的旧 Key 将立即失效。</p>
        <ElFormItem label="名称" required>
          <ElInput v-model="draft.name" maxlength="64" placeholder="例如训练用量展示" />
        </ElFormItem>
        <ElFormItem label="有效期">
          <ElSelect v-model="draft.days">
            <ElOption label="7 天" :value="7" />
            <ElOption label="30 天" :value="30" />
            <ElOption label="90 天" :value="90" />
            <ElOption label="长期有效" value="unlimited" />
          </ElSelect>
        </ElFormItem>
        <button type="submit" hidden></button>
      </ElForm>
      <ElAlert v-if="saveError" :title="saveError" type="error" :closable="false" />
      <template #footer>
        <template v-if="issued">
          <ElButton @click="visible = false">完成</ElButton>
          <ElButton type="primary" @click="copy(issued.token)">复制 Key</ElButton>
        </template>
        <template v-else>
          <ElButton :disabled="saving" @click="visible = false">取消</ElButton>
          <ElButton :type="operation === 'revoke' ? 'danger' : 'primary'" :loading="saving"
            :disabled="operation !== 'revoke' && !draft.name.trim()" @click="save">{{ actions[operation] }}</ElButton>
        </template>
      </template>
    </ElDialog>
  </div>
</template>

<style scoped>
.public-data-settings {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
  gap: 16px;
  align-items: start;
}
.data-section { display: grid; min-width: 0; gap: 12px; padding: 16px; border: 1px solid var(--line); border-radius: 8px; }
.data-section h2, .data-section p { margin: 0; }
.data-section pre { margin: 0; padding: 10px; white-space: pre-wrap; overflow-wrap: anywhere; background: var(--el-fill-color-light); }
.data-keys { display: grid; gap: 8px; padding: 0; margin: 0; list-style: none; }
.data-key, .data-address, .key-label, .key-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.data-key { justify-content: space-between; border-top: 1px solid var(--line); padding: 10px 0 2px; }
.data-key dl { display: grid; gap: 3px; margin: 0; font-size: 0.85em; }
.data-key dl div { display: flex; gap: 6px; }
.data-key dd { margin: 0; }
.data-key strong, .data-address code { overflow-wrap: anywhere; }
.key-actions :deep(.el-button + .el-button) { margin-left: 0; }
@media (max-width: 1000px) {
  .public-data-settings { grid-template-columns: minmax(0, 1fr); }
}
</style>
