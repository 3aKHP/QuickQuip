<template>
  <div class="llm-about-view">
    <UiPageHeader title="群黑话词表" subtitle="管理全局与分群的群内黑话与缩写解释（vocab.yaml）">
      <template #actions>
        <span class="hint"><UiIcon name="Info" :size="14" />保存后点击「重载 LLM」或执行 /llm reload 生效</span>
        <span v-if="basePath" class="hint mono">{{ basePath }}</span>
        <UiButton variant="ghost" icon="RotateCw" :loading="reloading" :disabled="reloading" @click="onReloadLlm">重载 LLM</UiButton>
        <UiButton icon="RefreshCw" :disabled="listing" @click="onRefresh">刷新</UiButton>
        <UiButton variant="primary" icon="Plus" @click="startCreateGroup">新建群词表</UiButton>
      </template>
    </UiPageHeader>

    <div class="migration-banner" role="note">
      <div class="migration-banner__body">
        <UiIcon name="ContactRound" :size="16" class="migration-banner__icon" />
        <span>成员身份与档案已迁移至「成员档案」页面（支持多 QQ、别名、群级覆写与导入导出）；本页仅维护群黑话词表（<span class="mono">vocab.yaml</span>）。</span>
      </div>
      <UiButton size="sm" variant="secondary" icon="ArrowRight" @click="router.push('/members')">
        前往成员档案
      </UiButton>
    </div>

    <p v-if="listError" class="error">{{ listError }}</p>

    <div class="split">
      <nav class="list-panel">
        <UiLoading v-if="listing && !scopes.length" />
        <UiEmpty v-else-if="!scopes.length" icon="BookUser" title="暂无词表文件" />
        <div v-else class="list-scroll">
          <button
            v-for="scope in scopes"
            :key="scope.scope"
            class="list-item qq-selectable"
            :class="{ active: scope.scope === selectedScope }"
            @click="selectScope(scope.scope)"
          >
            <div class="list-item-head">
              <span>{{ scope.global ? '全局词表' : scope.label }}</span>
              <UiTag v-if="scope.global" size="sm" variant="info">全局</UiTag>
              <UiInfoTip v-if="scope.global" text="全局词表对所有群生效；群级 vocab.yaml 与全局合并，同名词条以群级为准。" />
              <UiTag v-if="!vocabFileOf(scope)?.exists" size="sm" variant="warn">缺失</UiTag>
              <UiInfoTip v-if="!vocabFileOf(scope)?.exists" text="该作用域尚未创建 vocab.yaml，编辑并保存后自动生成（支持空内容或 {}）。" />
            </div>
            <div class="list-item-meta">
              <span class="mono">{{ vocabFileOf(scope)?.path || `${scope.path}vocab.yaml` }}</span>
            </div>
          </button>
        </div>
      </nav>

      <div class="editor-col">
        <div v-if="!selectedScope" class="hint-panel">
          <UiEmpty icon="BookUser" title="从左侧选择全局或群级词表" />
        </div>
        <template v-else>
          <div class="editor-bar">
            <div class="editor-bar-title">
              <span class="mono">{{ currentPath }}</span>
              <UiTag size="sm" variant="info">vocab.yaml</UiTag>
              <UiTag v-if="dirty" size="sm" variant="warn">未保存</UiTag>
              <UiTag v-if="currentFile?.exists === false" size="sm" variant="warn">保存后创建</UiTag>
            </div>
            <div class="editor-bar-actions">
              <UiButton icon="RefreshCw" :disabled="saving || loadingContent" @click="onReset">重置</UiButton>
              <UiButton
                variant="primary"
                icon="Save"
                :loading="saving"
                :disabled="loadingContent || (!dirty && currentFile?.exists !== false)"
                @click="save"
              >
                保存
              </UiButton>
            </div>
          </div>
          <p v-if="loadError" class="error">{{ loadError }}</p>
          <p v-if="saveError" class="error">{{ saveError }}</p>
          <UiLoading v-if="loadingContent" />
          <div v-else class="editor-wrap">
            <textarea
              v-model="content"
              class="yaml-editor"
              placeholder="部分黑话解析:&#10;  示例词: &quot;解释说明&quot;"
              spellcheck="false"
              autocomplete="off"
            />
          </div>
        </template>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { onBeforeRouteLeave, useRouter } from 'vue-router'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiButton from '../components/ui/UiButton.vue'
import UiTag from '../components/ui/UiTag.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiInfoTip from '../components/ui/UiInfoTip.vue'
import { listLlmAbout, fetchLlmAboutFile, saveLlmAboutFile, createLlmAboutGroup } from '../api/llmAbout'
import { reloadLlmRuntime } from '../api/llmRuntime'
import { toast } from '../toast'

interface AboutFile {
  scope: string
  kind: string
  filename: string
  label: string
  path: string
  exists: boolean
}
interface AboutScope {
  scope: string
  label: string
  global: boolean
  path: string
  files: AboutFile[]
  existing_files: number
  total_files: number
}

const router = useRouter()

const basePath = ref('')
const scopes = ref<AboutScope[]>([])
const listing = ref(false)
const listError = ref<string | null>(null)
const selectedScope = ref('')
const loadingContent = ref(false)
const loadError = ref<string | null>(null)
const saveError = ref<string | null>(null)
const saving = ref(false)
const reloading = ref(false)
const content = ref('')
const originalContent = ref('')
let requestSeq = 0

function vocabFileOf(scope: AboutScope | null): AboutFile | null {
  if (!scope) return null
  return scope.files.find(f => f.kind === 'vocab') || null
}

const currentScope = computed(() => scopes.value.find(s => s.scope === selectedScope.value) || null)
const currentFile = computed(() => vocabFileOf(currentScope.value))
const currentPath = computed(() => currentFile.value?.path || (selectedScope.value === 'global' ? 'llm_about/vocab.yaml' : `llm_about/${selectedScope.value}/vocab.yaml`))
const dirty = computed(() => content.value !== originalContent.value)

function confirmDiscard(): boolean {
  if (!dirty.value) return true
  return confirm('未保存的修改将丢失。是否继续？')
}

async function loadList(reloadCurrent = true) {
  listing.value = true
  listError.value = null
  try {
    const data = await listLlmAbout()
    basePath.value = data.base_path || ''
    scopes.value = data.scopes || []
    if (!selectedScope.value && scopes.value.length) selectedScope.value = scopes.value[0].scope
    if (reloadCurrent && selectedScope.value) await loadFile()
  } catch (e: unknown) {
    listError.value = (e as Error).message
  } finally {
    listing.value = false
  }
}

async function onRefresh() {
  if (!confirmDiscard()) return
  await loadList(true)
}

async function selectScope(scope: string) {
  if (scope === selectedScope.value) return
  if (!confirmDiscard()) return
  selectedScope.value = scope
  await loadFile()
}

async function onReset() {
  if (!confirmDiscard()) return
  await loadFile()
}

async function loadFile() {
  if (!selectedScope.value) return
  const seq = ++requestSeq
  const scope = selectedScope.value
  loadingContent.value = true
  loadError.value = null
  saveError.value = null
  try {
    const data = await fetchLlmAboutFile(scope, 'vocab')
    if (seq !== requestSeq || selectedScope.value !== scope) return
    content.value = data.content || ''
    originalContent.value = data.content || ''
    if (currentFile.value) currentFile.value.exists = !data.missing
  } catch (e: unknown) {
    if (seq !== requestSeq || selectedScope.value !== scope) return
    loadError.value = (e as Error).message
  } finally {
    if (seq === requestSeq) loadingContent.value = false
  }
}

async function save() {
  if (!selectedScope.value || saving.value || loadingContent.value) return
  const scope = selectedScope.value
  const savedContent = content.value
  saving.value = true
  saveError.value = null
  try {
    await saveLlmAboutFile(scope, 'vocab', savedContent)
    if (selectedScope.value === scope) {
      originalContent.value = savedContent
      if (currentFile.value) currentFile.value.exists = true
    }
    toast('已保存')
    await loadList(false)
  } catch (e: unknown) {
    saveError.value = (e as Error).message
    toast('保存失败', 'error')
  } finally {
    saving.value = false
  }
}

async function startCreateGroup() {
  if (!confirmDiscard()) return
  const raw = prompt('群号（5-12 位数字）')
  if (!raw) return
  const gid = raw.trim()
  if (!/^\d{5,12}$/.test(gid)) {
    toast('格式不合法', 'error')
    return
  }
  if (scopes.value.some(s => s.scope === gid)) {
    toast('该群词表已存在', 'error')
    selectedScope.value = gid
    await loadFile()
    return
  }
  try {
    await createLlmAboutGroup(gid, true)
    toast('已创建')
    selectedScope.value = gid
    await loadList(true)
  } catch (e: unknown) {
    toast((e as Error).message, 'error')
  }
}

async function onReloadLlm() {
  reloading.value = true
  try {
    await reloadLlmRuntime()
    toast('已提交重载 LLM 任务')
  } catch (e: unknown) {
    toast((e as Error).message || '重载 LLM 失败', 'error')
  } finally {
    reloading.value = false
  }
}

function beforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value) {
    event.preventDefault()
    event.returnValue = ''
  }
}

function onKeydown(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    if (selectedScope.value && !saving.value && !loadingContent.value && (dirty.value || currentFile.value?.exists === false)) {
      void save()
    }
  }
}

onBeforeRouteLeave(() => !dirty.value || confirm('当前词表有未保存修改，是否离开？'))
onMounted(() => {
  void loadList(true)
  window.addEventListener('beforeunload', beforeUnload)
  window.addEventListener('keydown', onKeydown)
})
onUnmounted(() => {
  window.removeEventListener('beforeunload', beforeUnload)
  window.removeEventListener('keydown', onKeydown)
})
</script>

<style scoped>
.llm-about-view { display: flex; flex-direction: column; gap: var(--qq-gap-md); }
.error { color: var(--qq-danger); font-size: var(--qq-text-sm); }
.hint { display: inline-flex; align-items: center; gap: 6px; color: var(--qq-text-muted); font-size: var(--qq-text-xs); }
.split { display: flex; gap: var(--qq-gap-md); }

.migration-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  flex-wrap: wrap;
  padding: 10px 14px;
  border-radius: var(--qq-radius-card);
  border: 1px solid var(--qq-primary-border);
  background: var(--qq-primary-soft);
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
}
.migration-banner__body {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex: 1;
  min-width: 220px;
}
.migration-banner__icon {
  color: var(--qq-primary);
  flex-shrink: 0;
}

.list-panel { width: 280px; flex-shrink: 0; align-self: flex-start; position: sticky; top: var(--qq-gap-lg); max-height: calc(100vh - var(--qq-gap-lg) * 2); background: var(--qq-surface); border-radius: var(--qq-radius-card); box-shadow: var(--qq-shadow-card); overflow: hidden; display: flex; flex-direction: column; }
.list-scroll { overflow-y: auto; flex: 1; }
.list-item { display: block; width: 100%; text-align: left; padding: var(--qq-gap-sm) var(--qq-gap-md); border: none; background: transparent; cursor: pointer; font-family: var(--qq-font-base); transition: background var(--qq-transition-fast); }
.list-item-head { display: flex; align-items: center; gap: var(--qq-gap-xs); margin-bottom: 2px; color: var(--qq-text); font-size: var(--qq-text-base); font-weight: 500; }
.list-item-meta { font-size: var(--qq-text-xs); color: var(--qq-text-muted); display: flex; gap: var(--qq-gap-xs); }
.mono { font-family: var(--qq-font-mono); }

.editor-col { display: flex; flex-direction: column; flex: 1; min-width: 0; gap: var(--qq-gap-sm); }
.hint-panel { flex: 1; display: flex; align-items: center; justify-content: center; background: var(--qq-surface); border-radius: var(--qq-radius-card); box-shadow: var(--qq-shadow-card); }

.editor-bar { display: flex; align-items: center; justify-content: space-between; gap: var(--qq-gap-md); flex-wrap: wrap; }
.editor-bar-title { display: flex; align-items: center; gap: var(--qq-gap-sm); flex-wrap: wrap; color: var(--qq-text); font-size: var(--qq-text-base); }
.editor-bar-actions { display: flex; gap: var(--qq-gap-sm); }
.editor-wrap { border-radius: var(--qq-radius-card); overflow: hidden; box-shadow: var(--qq-shadow-card); }
.yaml-editor { display: block; width: 100%; min-height: 55vh; background: var(--qq-surface); color: var(--qq-text); font-family: var(--qq-font-mono); font-size: var(--qq-text-sm); line-height: 1.7; padding: var(--qq-gap-md); resize: none; outline: none; border: none; }
.yaml-editor:focus { box-shadow: inset 0 0 0 1px var(--qq-primary); }

@media (max-width: 900px) {
  .split { flex-direction: column; }
  .list-panel { width: 100%; position: static; max-height: none; }
}

@media (max-width: 767px) {
  .hint.mono { min-width: 0; overflow-wrap: anywhere; }
}
</style>
