<script setup lang="ts">
import { computed, onScopeDispose, ref, watch } from 'vue'
import { request, type FeishuEvent, type FeishuEventPolicy, type Settings } from '../api/client'
import { errorMessage } from '../display'

const props = defineProps<{ policy: FeishuEventPolicy }>()
const emit = defineEmits<{ saved: [settings: Settings] }>()

const groups = [
  {
    id: 'results',
    title: '执行结果',
    items: [
      { id: 'instance_started', label: '有卡开机确认' },
      { id: 'instance_stopped', label: '关机确认' },
      { id: 'instance_rebooted', label: '重启确认' },
      { id: 'instance_created', label: '新实例有卡运行' },
      { id: 'instance_released', label: '释放确认' },
      { id: 'shutdown_registered', label: '关机预约已登记' },
    ],
  },
  {
    id: 'attention',
    title: '异常与提醒',
    items: [
      { id: 'operation_failed', label: '操作失败或过期' },
      { id: 'operation_review', label: '操作待人工核对' },
      { id: 'shutdown_attention', label: '关机预约异常' },
      { id: 'capacity_wait', label: '预约开机等卡过久' },
    ],
  },
] satisfies { id: string; title: string; items: { id: FeishuEvent; label: string }[] }[]

const events = ref<FeishuEvent[]>([])
const waitMinutes = ref<number>()
const pending = ref(false)
const error = ref('')
const saved = ref(false)
const baseline = ref<FeishuEventPolicy>()
let saveRequest: AbortController | undefined

const waitsEnabled = computed(() => events.value.includes('capacity_wait'))
const threshold = computed(() => waitsEnabled.value ? waitMinutes.value : baseline.value?.capacity_wait_minutes)
const dirty = computed(() => {
  const before = baseline.value
  return Boolean(before && (threshold.value !== before.capacity_wait_minutes
    || events.value.length !== before.events.length
    || events.value.some(event => !before.events.includes(event))))
})

function fill(policy: FeishuEventPolicy) {
  baseline.value = { events: [...policy.events], capacity_wait_minutes: policy.capacity_wait_minutes }
  events.value = [...policy.events]
  waitMinutes.value = policy.capacity_wait_minutes
}

watch(() => props.policy, policy => {
  if (!saveRequest && !dirty.value) fill(policy)
}, { immediate: true })

async function save() {
  if (saveRequest || !dirty.value) return
  const minutes = threshold.value
  saved.value = false
  if (minutes === undefined || !Number.isInteger(minutes) || minutes < 1 || minutes > 1440) {
    error.value = '请输入 1 至 1440 分钟的整数。'
    return
  }
  error.value = ''
  const controller = new AbortController()
  saveRequest = controller
  pending.value = true
  const policy: FeishuEventPolicy = { events: [...events.value], capacity_wait_minutes: minutes }
  try {
    const result = await request<Settings>('/settings', {
      method: 'PATCH', body: { feishu_event_policy: policy }, signal: controller.signal,
    })
    if (controller.signal.aborted) return
    fill(result.feishu_event_policy)
    emit('saved', result)
    saved.value = true
  } catch (fault) {
    if (!controller.signal.aborted) error.value = errorMessage(fault)
  } finally {
    saveRequest = undefined
    pending.value = false
  }
}

onScopeDispose(() => saveRequest?.abort())
</script>

<template>
  <ElForm class="feishu-policy" label-position="top" novalidate aria-labelledby="feishu-policy-heading"
    @submit.prevent="save">
    <h2 id="feishu-policy-heading">事件订阅</h2>
    <fieldset v-for="group in groups" :key="group.id">
      <legend>{{ group.title }}</legend>
      <ElCheckboxGroup v-model="events" class="feishu-event-options" :aria-label="group.title" :disabled="pending">
        <ElCheckbox v-for="item in group.items" :key="item.id" :value="item.id">{{ item.label }}</ElCheckbox>
      </ElCheckboxGroup>
      <ElFormItem v-if="group.id === 'attention' && waitsEnabled" class="wait-threshold"
        label="等卡提醒阈值（分钟）" for="feishu-wait-minutes">
        <ElInputNumber id="feishu-wait-minutes" v-model="waitMinutes" :min="1" :max="1440"
          :precision="0" :step="1" :disabled="pending" />
      </ElFormItem>
    </fieldset>
    <details class="disclosure">
      <summary>订阅范围</summary>
      <p class="status-line">保存后对所有项目的新事件生效。任务、自动化和库存可单独订阅，同一事件只生成一条飞书投递记录。等卡提醒每次运行最多发一次。</p>
    </details>
    <ElAlert v-if="error" title="保存飞书规则失败" :description="error" type="error" show-icon :closable="false" />
    <ElAlert v-else-if="saved && !dirty" title="飞书规则已保存" type="success" show-icon :closable="false" />
    <ElButton native-type="submit" type="primary" :loading="pending" :disabled="!dirty">保存飞书规则</ElButton>
  </ElForm>
</template>

<style scoped>
.feishu-policy { display: grid; gap: 16px; }
.feishu-policy h2, .feishu-policy p { margin: 0; }
.feishu-policy fieldset { min-width: 0; margin: 0; padding: 8px 12px; border: 1px solid var(--line); border-radius: 6px; }
.feishu-policy legend { padding-inline: 4px; color: var(--ink); }
.feishu-event-options { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 10rem), 1fr)); gap: 4px 12px; }
.feishu-event-options :deep(.el-checkbox) { margin: 0; }
.wait-threshold { margin: 8px 0 0; }
.feishu-policy > :deep(.el-button) { justify-self: start; }
</style>
