<template>
  <div class="gs-view">
    <UiPageHeader title="群组 LLM 设置" subtitle="按群覆盖 provider / model / persona / 触发方式等运行时参数">
      <template #actions>
        <UiButton icon="RefreshCw" :loading="loading" :disabled="loading" @click="onRefresh">刷新</UiButton>
        <UiButton variant="primary" icon="Plus" @click="startAdd">添加群</UiButton>
      </template>
    </UiPageHeader>

    <div v-if="loadError" class="soft-note soft-note--danger gs-banner" role="alert">{{ loadError }}</div>
    <p v-if="options && options.load_error" class="warn-text">
      <UiIcon name="AlertTriangle" :size="14" />
      LLM 配置 加载失败：{{ options.load_error }}；provider/persona 下拉可能为空
    </p>

    <div class="settings-shell">
      <aside class="group-panel">
        <div class="panel-head">
          <span class="panel-title">覆盖对象<UiInfoTip text="一条覆盖（override）是针对单个群或私聊会话的参数定制记录，未覆盖的字段一律沿用 LLM 配置 全局默认；私聊对象以 private:QQ号 形式标识。" /></span>
          <span class="panel-count">{{ filteredGroups.length }}<template v-if="groupSearch.trim()"> / {{ groupList.length }}</template></span>
        </div>

        <div class="panel-search">
          <input v-model="groupSearch" type="search" placeholder="筛选群号 / QQ / 模型 / 人格..." />
        </div>

        <UiLoading v-if="loading && !groupList.length" />
        <UiEmpty v-else-if="!groupList.length" icon="Users" title="尚无群级 override" />
        <UiEmpty v-else-if="!filteredGroups.length" compact icon="Search" title="无匹配对象" />
        <div v-else class="group-list">
          <button
            v-for="g in filteredGroups"
            :key="g.group_id"
            class="group-item qq-selectable"
            :class="{ active: g.group_id === selectedGroupId }"
            @click="selectGroup(g.group_id)"
          >
            <span class="group-item__top">
              <UiTag size="sm" :variant="g.type === 'private' ? 'success' : 'info'">
                {{ g.type === 'private' ? '私聊' : '群聊' }}
              </UiTag>
              <span class="mono group-id">{{ displayId(g.group_id) }}</span>
              <UiTag v-if="g.type === 'private'" size="sm" :variant="g.session_active ? 'success' : 'info'">
                {{ g.session_active ? '私聊响应中' : '私聊已暂停' }}
              </UiTag>
              <UiTag v-else-if="g.enabled === true" size="sm" variant="success">LLM 开</UiTag>
              <UiTag v-else-if="g.enabled === false" size="sm" variant="danger">LLM 关</UiTag>
            </span>
            <span class="group-item__meta">
              <template v-if="overrideCount(g) === 0">
                <span>使用全局默认</span>
              </template>
              <template v-else>
                <span v-if="g.persona_id" class="mono">{{ g.persona_id }}</span>
                <span v-if="g.provider_id" class="mono">{{ g.provider_id }}</span>
                <span v-if="g.model" class="mono">{{ g.model }}</span>
                <span v-if="!g.persona_id && !g.provider_id && !g.model">已覆盖 {{ overrideCount(g) }} 项开关/参数</span>
              </template>
            </span>
          </button>
        </div>
      </aside>

      <section class="editor-panel" aria-label="覆盖设置编辑器">
        <div v-if="!selectedGroupId" class="empty-editor">
          <UiEmpty icon="Settings" title="选择或添加一个群来编辑覆盖设置" />
        </div>

        <template v-else>
          <div class="editor-head">
            <div>
              <span class="editor-kicker">当前对象</span>
              <h3>
                <UiTag size="sm" :variant="selectedIsPrivate ? 'success' : 'info'">
                  {{ selectedIsPrivate ? '私聊' : '群聊' }}
                </UiTag>
                <span class="mono">{{ displayId(selectedGroupId) }}</span>
                <UiTag v-if="loadingDetail" size="sm" variant="info">加载中…</UiTag>
              </h3>
            </div>
            <div class="editor-actions">
              <UiButton
                v-if="!detailReady && !loadingDetail"
                variant="ghost"
                icon="RefreshCw"
                @click="loadOne(selectedGroupId)"
              >
                重试加载
              </UiButton>
              <UiButton
                variant="ghost"
                icon="RotateCcw"
                :disabled="!detailReady || !hasChanges || saving || loadingDetail"
                @click="onRevertDraft"
              >
                重置修改
              </UiButton>
              <UiButton
                variant="danger"
                icon="Trash2"
                :loading="clearing"
                :disabled="!detailReady || saving || loadingDetail"
                @click="onClear"
              >
                清空全部 override
              </UiButton>
              <UiButton
                variant="primary"
                icon="Save"
                :loading="saving && !clearing"
                :disabled="!detailReady || !hasChanges || loadingDetail || clearing"
                @click="onSave"
              >
                保存
              </UiButton>
            </div>
          </div>

          <p v-if="saveError" class="error">{{ saveError }}</p>

          <section class="default-strip">
            <div class="default-item">
              <span>默认 Provider</span>
              <strong>{{ defaults.provider_id || '未设置' }}</strong>
            </div>
            <div class="default-item">
              <span>默认 Persona</span>
              <strong>{{ defaults.persona_id || '未设置' }}</strong>
            </div>
            <div class="default-item">
              <span>默认触发前缀</span>
              <strong>{{ defaults.trigger_prefix || '/ai' }}</strong>
            </div>
            <div class="default-item">
              <span>默认历史</span>
              <strong>{{ defaults.history_limit ?? 10 }}</strong>
            </div>
          </section>

          <fieldset class="editor-fieldset" :class="{ 'editor-fieldset--loading': loadingDetail || !detailReady }" :disabled="loadingDetail || !detailReady || saving">
            <section class="form-section">
              <h4>运行状态</h4>
              <div v-if="selectedIsPrivate" class="field">
                <label>私聊响应：{{ selectedSessionActive ? '运行中' : '已暂停' }}</label>
                <div class="field-row">
                  <UiButton :loading="sessionSaving" :disabled="loadingDetail" @click="onToggleSession">
                    {{ selectedSessionActive ? '暂停响应' : '恢复响应' }}
                  </UiButton>
                </div>
                <small>暂停和恢复会保留会话历史；参数配置单独保存。</small>
              </div>
              <div class="form-grid">
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.enabled !== null }">
                  <label>
                    LLM 启用
                    <span v-if="draftTriState.enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="控制该会话是否响应 LLM 触发；选「跟随默认」即沿用 LLM 配置 [runtime] 的 enabled（出厂默认关）。本区所有开关都是三态：开/关/跟随默认。" />
                  </label>
                  <select v-model="draftTriState.enabled">
                    <option :value="null">跟随默认（{{ defaultHint('enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.memory_enabled !== null }">
                  <label>
                    记忆启用
                    <span v-if="draftTriState.memory_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="开启后回答前自动召回相关记忆，默认最多 5 条正文，并受输入预算限制；同时开启工具调用时，主模型可以维护条目。关闭后停止模型记忆读写，人工指令和管理页仍可使用。" />
                  </label>
                  <select v-model="draftTriState.memory_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('memory_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.history_enabled !== null }">
                  <label>
                    群历史查询
                    <span v-if="draftTriState.history_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="开启后模型可按需搜索并阅读本群已归档的历史消息（只读工具 search_group_history / read_group_history，等效群内 /llm history on）。查询结果仅参与当前回答，不写入长期记录；全局默认在 LLM 配置 [group_history] 的 enabled。" />
                  </label>
                  <select v-model="draftTriState.history_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('history_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.recalled_visible_to_llm !== null }">
                  <label>
                    归档已撤回消息可见
                    <span v-if="draftTriState.recalled_visible_to_llm !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="控制已撤回消息在归档消费侧（历史查询、摘要、播报、词云、人物志、/find）是否可见，等效群内 /llm recalled on|off|reset。开启时消息会显式标注 [已撤回]；实时对话上下文在撤回时仍立即移除。全局默认在 LLM 配置 [group_history] 的 recalled_visible_to_llm。" />
                  </label>
                  <select v-model="draftTriState.recalled_visible_to_llm">
                    <option :value="null">跟随默认（{{ defaultHint('recalled_visible_to_llm') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.stickers_enabled !== null }">
                  <label>
                    表情包功能
                    <span v-if="draftTriState.stickers_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="开启后该会话可由主模型在回复时检索、检视、发送与显式收藏表情包，等效 /llm stickers on|off|reset；全局默认在 LLM 配置 的表情包面板中设置。" />
                  </label>
                  <select v-model="draftTriState.stickers_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('stickers_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.stickers_auto_collect_enabled !== null }">
                  <label>
                    表情包自动采集
                    <span v-if="draftTriState.stickers_auto_collect_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="仅群聊可用（等效 /llm stickers auto on|off|reset）。开启后旁路会按热度门槛筛选群内高频表情并由低优 VLM 自动打标入库。" />
                  </label>
                  <select v-model="draftTriState.stickers_auto_collect_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('stickers_auto_collect_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.stickers_use_public_pool !== null }">
                  <label>
                    表情包公共池继承
                    <span v-if="draftTriState.stickers_use_public_pool !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="控制该会话是否能使用管理员维护的全局公共表情池（pub: 前缀），等效 /llm stickers public on|off|reset。" />
                  </label>
                  <select v-model="draftTriState.stickers_use_public_pool">
                    <option :value="null">跟随默认（{{ defaultHint('stickers_use_public_pool') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.member_profiles_enabled !== null }">
                  <label>
                    成员档案开关
                    <span v-if="draftTriState.member_profiles_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="仅群聊可用（等效 /llm profiles on|off|reset）。控制本群是否在 Turn Envelope 注入成员档案卡并开放 member_profile 工具；全局默认在 LLM 配置「对话与上下文 → 上下文与记忆」中设置。" />
                  </label>
                  <select v-model="draftTriState.member_profiles_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('member_profiles_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.member_profiles_archivist_write_enabled !== null }">
                  <label>
                    对话自动维护档案（Archivist）
                    <span v-if="draftTriState.member_profiles_archivist_write_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="仅群聊可用（等效 /llm profiles write on|off|reset）。控制本群对话期主模型是否允许委派 Archivist SubAgent 维护成员档案；关闭后仍可使用只读查人与人工 /member 指令或 Web 管理台。" />
                  </label>
                  <select v-model="draftTriState.member_profiles_archivist_write_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('member_profiles_archivist_write_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div v-if="!selectedIsPrivate" class="field" :class="{ 'field--overridden': draftTriState.auto_dream_enabled !== null }">
                  <label>
                    后台静默整理（Auto-Dream）
                    <span v-if="draftTriState.auto_dream_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="仅群聊可用（等效 /llm dream on|off|reset）。开启后按定时漏斗静默补录与整理本群长期记忆及低粘滞成员事实；全局默认关闭，可在 LLM 配置「对话与上下文 → 上下文与记忆」调整漏斗阈值。" />
                  </label>
                  <select v-model="draftTriState.auto_dream_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('auto_dream_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.agent_delivery_intermediate_enabled !== null }">
                  <label>
                    中间轮发送
                    <span v-if="draftTriState.agent_delivery_intermediate_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="开启后该会话的工具调用多轮回复中，非最终轮的正文照常作为消息发出（如「我先查一下…」这类过程文本）；关闭时中间轮只记录不发送。全局默认在 LLM 配置 的 agent_delivery_intermediate_enabled 配置。" />
                  </label>
                  <select v-model="draftTriState.agent_delivery_intermediate_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('agent_delivery_intermediate_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.agent_delivery_final_enabled !== null }">
                  <label>
                    最终轮分段
                    <span v-if="draftTriState.agent_delivery_final_enabled !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="开启后该会话的最终回复按自然段拆成多条消息发出；关闭时最终回复合并为一条。全局默认在 LLM 配置 的 agent_delivery_final_enabled 配置。" />
                  </label>
                  <select v-model="draftTriState.agent_delivery_final_enabled">
                    <option :value="null">跟随默认（{{ defaultHint('agent_delivery_final_enabled') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
              </div>
            </section>

            <section class="form-section">
              <h4>模型与人格<UiInfoTip text="本区字段选「跟随默认」即沿用 LLM 配置 的全局配置；按群覆盖后该会话才使用所选值。" /></h4>
              <div class="form-grid">
                <div class="field" :class="{ 'field--overridden': draftTriState.provider_id !== null }">
                  <label>
                    Provider
                    <span v-if="draftTriState.provider_id !== null" class="override-badge">已覆盖</span>
                  </label>
                  <select v-model="draftTriState.provider_id">
                    <option :value="null">跟随默认（{{ defaults.provider_id || '未设置' }}）</option>
                    <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.id }}</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.model !== null }">
                  <label>
                    Model
                    <span v-if="draftTriState.model !== null" class="override-badge">已覆盖</span>
                  </label>
                  <div class="field-row">
                    <input v-model="modelInput" :placeholder="modelPlaceholder" list="model-suggestions" />
                    <datalist id="model-suggestions">
                      <option v-for="m in modelSuggestions" :key="m" :value="m" />
                    </datalist>
                    <UiButton v-if="draftTriState.model !== null" size="sm" variant="ghost" icon="X" @click="clearModel">跟随</UiButton>
                  </div>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.persona_id !== null }">
                  <label>
                    Persona
                    <span v-if="draftTriState.persona_id !== null" class="override-badge">已覆盖</span>
                  </label>
                  <select v-model="draftTriState.persona_id">
                    <option :value="null">跟随默认（{{ defaults.persona_id || '未设置' }}）</option>
                    <option v-for="p in personas" :key="p.id" :value="p.id">
                      {{ p.display_name || p.id }}（{{ p.id }}）
                    </option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.reasoning_effort !== null }">
                  <label>
                    思考档位
                    <span v-if="draftTriState.reasoning_effort !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="该会话的思考档位覆盖（等效会话指令 /llm effort）：六档 low/medium/high/xhigh/max/ultra；选「跟随 provider 配置档」即沿用 LLM 配置 中生效 provider 的 reasoning_effort，provider 留空时回模型默认档（不发送思考参数）。若切换后出现 400 等 4xx 错误，说明该渠道或模型不支持此档位，切回「跟随 provider 配置档」（或在对应会话发送 /llm effort default）即可恢复。" />
                  </label>
                  <select v-model="draftTriState.reasoning_effort">
                    <option :value="null">跟随 provider 配置档（当前：{{ effortFollowHint }}）</option>
                    <option v-for="e in EFFORT_CHOICES" :key="e" :value="e">{{ e }}</option>
                  </select>
                </div>
              </div>
            </section>

            <section class="form-section">
              <h4>触发方式</h4>
              <div class="form-grid">
                <div class="field" :class="{ 'field--overridden': draftTriState.trigger_prefix !== null }">
                  <label>
                    触发前缀
                    <span v-if="draftTriState.trigger_prefix !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="以该前缀开头的消息会触发 LLM 回复。全局默认 /ai，可在 LLM 配置 的 [triggers] 调整。" />
                  </label>
                  <div class="field-row">
                    <input v-model="prefixInput" :placeholder="defaults.trigger_prefix || '/ai'" />
                    <UiButton v-if="draftTriState.trigger_prefix !== null" size="sm" variant="ghost" icon="X" @click="clearPrefix">跟随</UiButton>
                  </div>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.allow_prefix !== null }">
                  <label>
                    允许前缀触发
                    <span v-if="draftTriState.allow_prefix !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="关闭后即使消息以触发前缀开头也不进入 LLM，仅保留 @ 触发等方式。" />
                  </label>
                  <select v-model="draftTriState.allow_prefix">
                    <option :value="null">跟随默认（{{ defaultHint('allow_prefix') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.allow_at !== null }">
                  <label>
                    允许 @ 触发
                    <span v-if="draftTriState.allow_at !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="开启后 @机器人 的消息直接触发 LLM 回复，无需前缀。" />
                  </label>
                  <select v-model="draftTriState.allow_at">
                    <option :value="null">跟随默认（{{ defaultHint('allow_at') }}）</option>
                    <option :value="true">开</option>
                    <option :value="false">关</option>
                  </select>
                </div>
                <div class="field" :class="{ 'field--overridden': draftTriState.history_limit !== null }">
                  <label>
                    历史条数
                    <span v-if="draftTriState.history_limit !== null" class="override-badge">已覆盖</span>
                    <UiInfoTip text="留空（跟随默认）时上下文由会话纪元自动管理；设置后该会话退化为固定保留最新 n 行的滚动窗，等效群内指令 /llm context_limit。范围 0–200 整数。" />
                  </label>
                  <div class="field-row">
                    <input v-model.number="historyInput" type="number" min="0" max="200" step="1" :placeholder="String(defaults.history_limit ?? 10)" />
                    <UiButton v-if="draftTriState.history_limit !== null" size="sm" variant="ghost" icon="X" @click="clearHistory">跟随</UiButton>
                  </div>
                </div>
              </div>
            </section>
          </fieldset>
        </template>
      </section>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import UiButton from '../components/ui/UiButton.vue'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiIcon from '../components/ui/UiIcon.vue'
import UiInfoTip from '../components/ui/UiInfoTip.vue'
import UiLoading from '../components/ui/UiLoading.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiTag from '../components/ui/UiTag.vue'
import {
  clearGroupSettings,
  fetchGroupSettings,
  fetchOptions,
  listGroupSettings,
  saveGroupSettings,
  setPrivateSessionState,
} from '../api/groupSettings'
import type {
  GroupOverrideEntry,
  GroupSettingsDefaults,
  GroupSettingsOptions,
} from '../api/groupSettings'
import { GROUP_OVERRIDE_FIELDS, useGroupOverrideDraft } from '../composables/useGroupOverrideDraft'
import { toast } from '../toast'

const options = ref<GroupSettingsOptions | null>(null)
const groupList = ref<GroupOverrideEntry[]>([])
const loading = ref(false)
const loadingDetail = ref(false)
const detailReady = ref(false)
const loadError = ref<string | null>(null)
const selectedGroupId = ref('')
const selectedSessionActiveOverride = ref<boolean | null>(null)
const groupSearch = ref('')
const saving = ref(false)
const clearing = ref(false)
const saveError = ref<string | null>(null)
const sessionSaving = ref(false)
let loadSeq = 0

const {
  draft: draftTriState,
  hasChanges,
  modelInput,
  prefixInput,
  historyInput,
  clearModel,
  clearPrefix,
  clearHistory,
  applyData,
  resetDraft,
  revertDraft,
  buildPatch,
} = useGroupOverrideDraft()

function displayId(key: string): string {
  if (!key) return ''
  return key.startsWith('private:') ? key.slice('private:'.length) : key
}

function overrideCount(entry: GroupOverrideEntry): number {
  let count = 0
  for (const field of GROUP_OVERRIDE_FIELDS) {
    if (entry[field] !== null && entry[field] !== undefined) count++
  }
  return count
}

const filteredGroups = computed(() => {
  const q = groupSearch.value.trim().toLowerCase()
  if (!q) return groupList.value
  return groupList.value.filter((g) => {
    const id = displayId(g.group_id).toLowerCase()
    return (
      g.group_id.toLowerCase().includes(q)
      || id.includes(q)
      || (g.persona_id || '').toLowerCase().includes(q)
      || (g.provider_id || '').toLowerCase().includes(q)
      || (g.model || '').toLowerCase().includes(q)
    )
  })
})

const selectedIsPrivate = computed(() => selectedGroupId.value.startsWith('private:'))
const selectedSessionActive = computed(() => {
  if (selectedSessionActiveOverride.value !== null) return selectedSessionActiveOverride.value
  return groupList.value.find((entry) => entry.group_id === selectedGroupId.value)?.session_active ?? false
})

async function onToggleSession() {
  const gid = selectedGroupId.value
  if (!gid) return
  const nextActive = !selectedSessionActive.value
  sessionSaving.value = true
  try {
    const res = await setPrivateSessionState(displayId(gid), nextActive)
    if (selectedGroupId.value === gid) {
      selectedSessionActiveOverride.value = typeof res?.active === 'boolean' ? res.active : nextActive
    }
    groupList.value = (await listGroupSettings()).groups || []
  } catch (error: unknown) {
    toast((error as Error).message, 'error')
  } finally {
    sessionSaving.value = false
  }
}

const providers = computed(() => options.value?.providers || [])
const personas = computed(() => options.value?.personas || [])
const defaults = computed(() => options.value?.defaults || {})

/** 六档词表：与后端 REASONING_EFFORT_CHOICES（llm/config.py）保持一致 */
const EFFORT_CHOICES = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra']

const effectiveProvider = computed(() => {
  const providerId = draftTriState.value.provider_id ?? defaults.value.provider_id
  return providers.value.find(p => p.id === providerId)
})

const effortFollowHint = computed(() => effectiveProvider.value?.reasoning_effort || '默认')

function defaultHint(field: keyof GroupSettingsDefaults): string {
  const value = defaults.value[field]
  if (value === true) return '开'
  if (value === false) return '关'
  if (value == null) return '未设置'
  return String(value)
}

const modelPlaceholder = computed(() => effectiveProvider.value?.default_model || '默认 model')

const modelSuggestions = computed(() => effectiveProvider.value?.models || [])

function onRefresh() {
  if (hasChanges.value && !confirm('当前修改未保存，刷新会丢失。是否继续？')) return
  reloadAll()
}

async function reloadAll() {
  loading.value = true
  loadError.value = null
  try {
    const [optsData, listData] = await Promise.all([
      fetchOptions(),
      listGroupSettings(),
    ])
    options.value = optsData
    groupList.value = listData.groups || []
    if (selectedGroupId.value) {
      await loadOne(selectedGroupId.value)
    }
  } catch (e: unknown) {
    loadError.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

function onRevertDraft() {
  saveError.value = null
  revertDraft()
}

async function loadOne(groupId: string) {
  const seq = ++loadSeq
  loadingDetail.value = true
  detailReady.value = false
  saveError.value = null
  selectedSessionActiveOverride.value = null
  resetDraft()
  try {
    const data = await fetchGroupSettings(groupId)
    if (seq !== loadSeq || selectedGroupId.value !== groupId) return
    applyData(data)
    detailReady.value = true
    if (typeof data.session_active === 'boolean') {
      selectedSessionActiveOverride.value = data.session_active
      const entry = groupList.value.find((e) => e.group_id === groupId)
      if (entry) entry.session_active = data.session_active
    }
  } catch (e: unknown) {
    if (seq !== loadSeq || selectedGroupId.value !== groupId) return
    saveError.value = (e as Error).message
  } finally {
    if (seq === loadSeq) loadingDetail.value = false
  }
}

async function selectGroup(groupId: string) {
  if (groupId === selectedGroupId.value) return
  if (hasChanges.value && !confirm('当前群的修改未保存，切换会丢失。是否继续？')) return
  selectedGroupId.value = groupId
  await loadOne(groupId)
}

async function startAdd() {
  const raw = prompt('新增覆盖对象：\n- 群聊请填 5-12 位群号\n- 私聊请填 private:USER_ID（例 private:123456789）')
  if (!raw) return
  const key = raw.trim()
  if (!/^(?:\d{5,12}|private:\d{5,15})$/.test(key)) {
    toast('格式不合法', 'error')
    return
  }
  if (hasChanges.value && !confirm('当前修改未保存，切换会丢失。是否继续？')) return
  selectedGroupId.value = key
  await loadOne(key)
}

async function onSave() {
  const gid = selectedGroupId.value
  if (!gid) return
  const limit = draftTriState.value.history_limit
  if (limit !== null && (!Number.isInteger(limit) || limit < 0 || limit > 200)) {
    saveError.value = '历史条数必须为 0–200 的整数'
    toast(saveError.value, 'error')
    return
  }
  const diff = buildPatch()
  if (gid.startsWith('private:')) {
    delete diff.enabled
    delete diff.history_enabled
    delete diff.recalled_visible_to_llm
    delete diff.stickers_auto_collect_enabled
    delete diff.member_profiles_enabled
    delete diff.member_profiles_archivist_write_enabled
  }
  if (!Object.keys(diff).length) return
  saving.value = true
  saveError.value = null
  try {
    await saveGroupSettings(gid, diff)
    toast('已保存')
    await reloadAll()
  } catch (e: unknown) {
    saveError.value = (e as Error).message
    toast('保存失败', 'error')
  } finally {
    saving.value = false
  }
}

async function onClear() {
  const gid = selectedGroupId.value
  if (!gid) return
  const label = (gid.startsWith('private:') ? '私聊 ' : '群 ') + displayId(gid)
  if (!confirm(`清空 ${label} 的全部 override？该会话将恢复到默认配置。`)) return
  saving.value = true
  clearing.value = true
  saveError.value = null
  try {
    await clearGroupSettings(gid)
    toast('已清空')
    if (selectedGroupId.value === gid) {
      selectedGroupId.value = ''
      selectedSessionActiveOverride.value = null
      resetDraft()
    }
    await reloadAll()
  } catch (e: unknown) {
    toast((e as Error).message, 'error')
  } finally {
    clearing.value = false
    saving.value = false
  }
}

function handleBeforeUnload(e: BeforeUnloadEvent) {
  if (!hasChanges.value) return
  e.preventDefault()
  e.returnValue = ''
}

onMounted(() => {
  window.addEventListener('beforeunload', handleBeforeUnload)
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', handleBeforeUnload)
})

onBeforeRouteLeave(() => !hasChanges.value || confirm('当前群 LLM 设置有未保存修改，确定离开？'))

watch(selectedGroupId, () => {
  saveError.value = null
  selectedSessionActiveOverride.value = null
})

reloadAll()
</script>

<style scoped>
.gs-view {
  display: flex;
  min-height: 0;
  flex: 1;
  flex-direction: column;
}

.gs-banner {
  margin-bottom: var(--qq-gap-md);
}

.error {
  color: var(--qq-danger);
  font-size: var(--qq-text-sm);
}

.warn-text {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--qq-warn);
  font-size: var(--qq-text-sm);
  margin-bottom: var(--qq-gap-sm);
}

.mono {
  font-family: var(--qq-font-mono);
}

.settings-shell {
  display: grid;
  min-height: 0;
  flex: 1;
  grid-template-columns: 300px minmax(0, 1fr);
  gap: var(--qq-gap-md);
}

.group-panel,
.editor-panel {
  min-width: 0;
  min-height: 0;
  background: var(--qq-surface);
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-card);
  box-shadow: var(--qq-shadow-card);
}

.group-panel {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 48px;
  flex-shrink: 0;
  padding: 0 var(--qq-gap-md);
  border-bottom: 1px solid var(--qq-border);
}

.panel-title {
  color: var(--qq-text);
  font-size: var(--qq-text-sm);
  font-weight: 700;
}

.panel-count {
  color: var(--qq-text-muted);
  font-family: var(--qq-font-mono);
  font-size: var(--qq-text-xs);
}

.panel-search {
  padding: var(--qq-gap-xs) var(--qq-gap-sm);
  border-bottom: 1px solid var(--qq-border);
  flex-shrink: 0;
}

.panel-search input {
  width: 100%;
  height: 32px;
  min-height: 32px;
  font-size: var(--qq-text-sm);
}

.group-list {
  display: flex;
  flex: 1;
  min-height: 0;
  flex-direction: column;
  overflow-y: auto;
}

.group-item {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: var(--qq-gap-sm) var(--qq-gap-md);
  border: 0;
  border-bottom: 1px solid var(--qq-border);
  background: transparent;
  color: var(--qq-text);
  cursor: pointer;
  font-family: var(--qq-font-base);
  text-align: left;
  transition: background var(--qq-transition-fast);
}

.group-item__top {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-xs);
  min-width: 0;
}

.group-id {
  min-width: 0;
  color: var(--qq-text);
  font-size: var(--qq-text-base);
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.group-item__meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--qq-gap-xs);
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.editor-panel {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
  overflow-y: auto;
  padding: var(--qq-gap-md);
}

.editor-fieldset {
  border: 0;
  padding: 0;
  margin: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-md);
  transition: opacity var(--qq-transition-fast);
}

.editor-fieldset--loading {
  opacity: 0.55;
  pointer-events: none;
}

.empty-editor {
  display: flex;
  min-height: 320px;
  flex: 1;
  align-items: center;
  justify-content: center;
}

.editor-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--qq-gap-md);
  padding-bottom: var(--qq-gap-md);
  border-bottom: 1px solid var(--qq-border);
}

.editor-kicker {
  display: block;
  margin-bottom: 4px;
  color: var(--qq-primary);
  font-size: var(--qq-text-xs);
  font-weight: 700;
}

.editor-head h3 {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-sm);
  margin: 0;
  color: var(--qq-text);
  font-size: var(--qq-text-lg);
}

.editor-actions {
  display: flex;
  gap: var(--qq-gap-sm);
  flex-wrap: wrap;
}

.default-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--qq-gap-sm);
}

.default-item {
  min-width: 0;
  padding: var(--qq-gap-sm);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-surface-strong);
}

.default-item span {
  display: block;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
}

.default-item strong {
  display: block;
  color: var(--qq-text);
  font-family: var(--qq-font-mono);
  font-size: var(--qq-text-sm);
  font-weight: 700;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.form-section {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-sm);
}

.form-section h4 {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin: 0;
  color: var(--qq-text);
  font-size: var(--qq-text-base);
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: var(--qq-gap-md);
}

.field {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: var(--qq-gap-xs);
}

.field--overridden {
  padding-left: var(--qq-gap-sm);
  border-left: 2px solid var(--qq-primary);
}

.override-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: var(--qq-radius-full);
  background: var(--qq-primary-soft);
  color: var(--qq-primary-ink);
  font-size: 11px;
  font-weight: 600;
  line-height: 1.4;
}

.field label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--qq-text-muted);
  font-size: var(--qq-text-xs);
  font-weight: 600;
}

.field-row {
  display: flex;
  align-items: center;
  gap: var(--qq-gap-xs);
}

.field-row input {
  flex: 1;
  min-width: 0;
}

@media (max-width: 1100px) {
  .settings-shell {
    grid-template-columns: 1fr;
  }

  .group-panel {
    max-height: 260px;
    overflow-y: auto;
  }
}

@media (max-width: 767px) {
  .editor-head {
    align-items: flex-start;
    flex-direction: column;
  }

  .default-strip,
  .form-grid {
    grid-template-columns: 1fr;
  }
}
</style>
