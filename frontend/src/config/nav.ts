import type { RouteComponent } from 'vue-router'
import DashboardView from '../views/DashboardView.vue'

export interface NavItem {
  /** 路由构建的唯一真值源：router 以 `/${key}` 生成路径与 name；path 仅用于展示/链接 */
  key: string
  path: string
  label: string
  icon: string
  section: string
  /** 二级菜单内的可选分组小标题（用于页面较多且包含双主题的工作域） */
  group?: string
  /** 首页静态引入保证落地即用；其余页面均为路由级动态 import，按路由分包、首访时才加载 */
  component: RouteComponent | (() => Promise<RouteComponent>)
}

export interface NavItemGroup {
  group?: string
  items: NavItem[]
}

export interface NavSection {
  key: string
  label: string
  icon: string
  description: string
}

export const NAV_SECTIONS: NavSection[] = [
  { key: 'overview', label: '总览',     icon: 'LayoutDashboard', description: '运行态、全局入口与核心指标大盘' },
  { key: 'ops',      label: '群聊运营', icon: 'MessagesSquare',  description: '功能群组、群 LLM 覆盖、规则开关与定时消息' },
  { key: 'llm',      label: 'LLM 工坊', icon: 'BrainCircuit',    description: '全局配置、人格与技能、群语境资产与对话记录' },
  { key: 'content',  label: '内容流',   icon: 'Newspaper',       description: '群聊总结、名言语录、群词云、表情包与贴吧帖子池' },
  { key: 'observe',  label: '观测诊断', icon: 'Radar',           description: 'LLM 排障追踪、运行日志与实时监控' },
  { key: 'games',    label: '游戏',     icon: 'Gamepad2',        description: '金币经济、牛牛大作战与群内玩法' },
  { key: 'system',   label: '系统安全', icon: 'ServerCog',       description: '环境变量、底层 TOML 配置与后台审计' },
]

export const NAV_ITEMS: NavItem[] = [
  // 总览
  { key: 'home',               path: '/',                   label: '概览',       icon: 'LayoutDashboard',   section: 'overview', component: DashboardView },
  { key: 'stats',              path: '/stats',              label: '消息统计',   icon: 'BarChart3',         section: 'overview', component: () => import('../views/StatsView.vue') },
  { key: 'llm-usage',          path: '/llm-usage',          label: 'LLM 用量',   icon: 'Activity',          section: 'overview', component: () => import('../views/LlmUsageView.vue') },

  // 群聊运营
  { key: 'groups',             path: '/groups',             label: '功能群组',   icon: 'Users',             section: 'ops',      group: '群控与触发', component: () => import('../views/GroupsView.vue') },
  { key: 'group-settings',     path: '/group-settings',     label: '群 LLM',     icon: 'SlidersHorizontal', section: 'ops',      group: '群控与触发', component: () => import('../views/GroupSettingsView.vue') },
  { key: 'rules',              path: '/rules',              label: '规则开关',   icon: 'ToggleLeft',        section: 'ops',      group: '群控与触发', component: () => import('../views/RulesView.vue') },
  { key: 'awakening',          path: '/awakening',          label: '唤醒管理',   icon: 'BellRing',          section: 'ops',      group: '群控与触发', component: () => import('../views/AwakeningView.vue') },
  { key: 'scheduled-messages', path: '/scheduled-messages', label: '定时消息',   icon: 'AlarmClock',        section: 'ops',      group: '自动化',     component: () => import('../views/ScheduledMessagesView.vue') },

  // LLM 工坊
  { key: 'llm-config',         path: '/llm-config',         label: 'LLM 配置',   icon: 'SlidersHorizontal', section: 'llm',      group: '配置与能力', component: () => import('../views/LlmConfigView.vue') },
  { key: 'personas',           path: '/personas',           label: '人格',       icon: 'Drama',             section: 'llm',      group: '配置与能力', component: () => import('../views/PersonasView.vue') },
  { key: 'skills',             path: '/skills',             label: 'Skill',      icon: 'Sparkles',          section: 'llm',      group: '配置与能力', component: () => import('../views/SkillsView.vue') },
  { key: 'members',            path: '/members',            label: '成员档案',   icon: 'ContactRound',      section: 'llm',      group: '语境与会话', component: () => import('../views/MemberProfilesView.vue') },
  { key: 'llm-about',          path: '/llm-about',          label: '群黑话词表', icon: 'BookUser',          section: 'llm',      group: '语境与会话', component: () => import('../views/LlmAboutView.vue') },
  { key: 'memory',             path: '/memory',             label: '长期记忆',   icon: 'Brain',             section: 'llm',      group: '语境与会话', component: () => import('../views/MemoryView.vue') },
  { key: 'auto-dream',         path: '/auto-dream',         label: '后台整理',   icon: 'MoonStar',          section: 'llm',      group: '语境与会话', component: () => import('../views/AutoDreamView.vue') },
  { key: 'conversations',      path: '/conversations',      label: '对话记录',   icon: 'MessageCircle',     section: 'llm',      group: '语境与会话', component: () => import('../views/ConversationsView.vue') },

  // 内容流
  { key: 'summary',            path: '/summary',            label: '群聊总结',   icon: 'FileText',          section: 'content',  component: () => import('../views/SummaryView.vue') },
  { key: 'quotes',             path: '/quotes',             label: '名言语录',   icon: 'Quote',             section: 'content',  component: () => import('../views/QuotesView.vue') },
  { key: 'wordcloud',          path: '/wordcloud',          label: '群词云',     icon: 'Cloud',             section: 'content',  component: () => import('../views/WordcloudView.vue') },
  { key: 'stickers',           path: '/stickers',           label: '表情包',     icon: 'Smile',             section: 'content',  component: () => import('../views/StickersView.vue') },
  { key: 'tieba',              path: '/tieba',              label: '贴吧帖子',   icon: 'BookOpen',          section: 'content',  component: () => import('../views/TiebaView.vue') },

  // 观测诊断
  { key: 'diagnostics',        path: '/diagnostics',        label: '运维诊断',   icon: 'Stethoscope',       section: 'observe',  group: 'LLM 排障',   component: () => import('../views/DiagnosticsView.vue') },
  { key: 'epochs',             path: '/epochs',             label: '纪元看板',   icon: 'Hourglass',         section: 'observe',  group: 'LLM 排障',   component: () => import('../views/EpochsView.vue') },
  { key: 'logs-trace',         path: '/logs-trace',         label: 'LLM Trace',  icon: 'FileCode',          section: 'observe',  group: 'LLM 排障',   component: () => import('../views/LogsTraceView.vue') },
  { key: 'logs-live',          path: '/logs-live',          label: '实时日志',   icon: 'Server',            section: 'observe',  group: '运行监控',   component: () => import('../views/LogsLiveView.vue') },
  { key: 'logs-archive',       path: '/logs-archive',       label: '日志归档',   icon: 'FolderOpen',        section: 'observe',  group: '运行监控',   component: () => import('../views/LogsArchiveView.vue') },
  { key: 'rate-limit',         path: '/rate-limit',         label: '限流状态',   icon: 'Gauge',             section: 'observe',  group: '运行监控',   component: () => import('../views/RateLimitView.vue') },
  { key: 'cron-dashboard',     path: '/cron-dashboard',     label: '调度器监控', icon: 'Clock',             section: 'observe',  group: '运行监控',   component: () => import('../views/CronDashboardView.vue') },

  // 游戏
  { key: 'game-economy',       path: '/game-economy',       label: '金币经济',   icon: 'Coins',             section: 'games',    component: () => import('../views/GameEconomyView.vue') },
  { key: 'niuniu',             path: '/niuniu',             label: '牛牛大作战', icon: 'Swords',            section: 'games',    component: () => import('../views/NiuNiuView.vue') },

  // 系统安全
  { key: 'environment',        path: '/environment',        label: '环境变量',   icon: 'Lock',              section: 'system',   component: () => import('../views/EnvironmentView.vue') },
  { key: 'config',             path: '/config',             label: 'TOML 配置',  icon: 'Settings',          section: 'system',   component: () => import('../views/ConfigView.vue') },
  { key: 'audit',              path: '/audit',              label: '审计日志',   icon: 'ShieldCheck',       section: 'system',   component: () => import('../views/AuditView.vue') },
]

/** 按连续相同的 group 字段将同域页面聚合成渲染分组，保持原声明顺序 */
export function groupNavItems(items: NavItem[]): NavItemGroup[] {
  const groups: NavItemGroup[] = []
  for (const item of items) {
    const group = item.group || undefined
    const last = groups[groups.length - 1]
    if (last && last.group === group) {
      last.items.push(item)
    } else {
      groups.push({ group, items: [item] })
    }
  }
  return groups
}
