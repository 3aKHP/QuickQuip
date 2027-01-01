import { computed, onBeforeUnmount, ref } from 'vue'
import {
  getAutoDreamRunDetail,
  getRuntimeAction,
  type AutoDreamRunDetailResponse,
} from '../api/autoDream'

export interface AutoDreamPollCallbacks {
  onGroupsRefresh: () => Promise<void>
  onRunFinished: (detail: AutoDreamRunDetailResponse, dryRun: boolean) => Promise<void> | void
  onNotify: (message: string, type: 'info' | 'error') => void
}

export interface AutoDreamPollingOptions {
  actionPollMs?: number
  runPollMs?: number
  maxActionAttempts?: number
  maxRunAttempts?: number
}

/**
 * Per-group non-blocking action -> run polling composable.
 *
 * Uses an explicit Map of active timers and per-group generation tokens so
 * concurrent triggers across different groups never clobber each other,
 * re-triggering the same group cancels the prior timer cleanly, and
 * component unmount cancels 100% of pending timers.
 */
export function useAutoDreamPolling(
  callbacks: AutoDreamPollCallbacks,
  options: AutoDreamPollingOptions = {},
) {
  const actionPollMs = options.actionPollMs ?? 1000
  const runPollMs = options.runPollMs ?? 2000
  const maxActionAttempts = options.maxActionAttempts ?? 30
  const maxRunAttempts = options.maxRunAttempts ?? 90

  const timers = new Map<string, ReturnType<typeof setTimeout>>()
  const generations = new Map<string, number>()
  const notices = ref<Record<string, string>>({})
  let unmounted = false

  const activePollNotice = computed(() => {
    const entries = Object.values(notices.value).filter(Boolean)
    return entries.join(' ｜ ')
  })

  function clearGroupTimer(groupId: string) {
    const handle = timers.get(groupId)
    if (handle !== undefined) {
      clearTimeout(handle)
      timers.delete(groupId)
    }
  }

  function clearGroupNotice(groupId: string) {
    if (!(groupId in notices.value)) return
    const next = { ...notices.value }
    delete next[groupId]
    notices.value = next
  }

  function setGroupNotice(groupId: string, text: string) {
    if (unmounted) return
    notices.value = { ...notices.value, [groupId]: text }
  }

  function isCurrent(groupId: string, gen: number): boolean {
    return !unmounted && generations.get(groupId) === gen
  }

  function waitForGroup(groupId: string, gen: number, ms: number): Promise<boolean> {
    return new Promise(resolve => {
      if (!isCurrent(groupId, gen)) {
        resolve(false)
        return
      }
      clearGroupTimer(groupId)
      const handle = setTimeout(() => {
        timers.delete(groupId)
        resolve(isCurrent(groupId, gen))
      }, ms)
      timers.set(groupId, handle)
    })
  }

  function cancelGroup(groupId: string) {
    generations.set(groupId, (generations.get(groupId) ?? 0) + 1)
    clearGroupTimer(groupId)
    clearGroupNotice(groupId)
  }

  function stopAll() {
    unmounted = true
    for (const handle of timers.values()) {
      clearTimeout(handle)
    }
    timers.clear()
    generations.clear()
    notices.value = {}
  }

  async function pollActionAndRun(actionId: string, groupId: string, dryRun: boolean) {
    if (unmounted) return
    const gen = (generations.get(groupId) ?? 0) + 1
    generations.set(groupId, gen)
    clearGroupTimer(groupId)

    const modeLabel = dryRun ? '试跑' : '整理'
    setGroupNotice(
      groupId,
      `群 ${groupId} 已入队${modeLabel}动作（${actionId.slice(0, 8)}），等待 Bot 接单…`,
    )

    let runId = ''
    for (let attempt = 0; attempt < maxActionAttempts && isCurrent(groupId, gen); attempt++) {
      try {
        const action = await getRuntimeAction(actionId)
        if (!isCurrent(groupId, gen)) return
        if (action.status === 'succeeded') {
          const res = action.result || {}
          if (res.ok && typeof res.run_id === 'string' && res.run_id) {
            runId = res.run_id
            break
          }
          const errMsg =
            typeof res.error === 'string' && res.error
              ? res.error
              : `派发被拒绝（${String(res.status || 'rejected')}）`
          clearGroupNotice(groupId)
          callbacks.onNotify(errMsg, 'error')
          await callbacks.onGroupsRefresh()
          return
        }
        if (action.status === 'failed') {
          clearGroupNotice(groupId)
          callbacks.onNotify(action.error || 'Bot 执行触发动作失败', 'error')
          await callbacks.onGroupsRefresh()
          return
        }
      } catch {
        // Transient network hiccup: retry until attempt budget exhausts
      }
      const keepGoing = await waitForGroup(groupId, gen, actionPollMs)
      if (!keepGoing) return
    }

    if (!isCurrent(groupId, gen)) return
    if (!runId) {
      clearGroupNotice(groupId)
      callbacks.onNotify('动作等待超时，请稍后在运行记录中查看结果', 'info')
      await callbacks.onGroupsRefresh()
      return
    }

    setGroupNotice(groupId, `群 ${groupId} 后台${modeLabel}运行中（Run ${runId.slice(0, 11)}）…`)
    for (let attempt = 0; attempt < maxRunAttempts && isCurrent(groupId, gen); attempt++) {
      try {
        const detail = await getAutoDreamRunDetail(runId)
        if (!isCurrent(groupId, gen)) return
        if (detail.run.status !== 'running') {
          clearGroupNotice(groupId)
          callbacks.onNotify(
            `群 ${groupId} ${modeLabel}已结束（${detail.run.status}）`,
            detail.run.status === 'completed' || detail.run.status === 'partial'
              ? 'info'
              : 'error',
          )
          await callbacks.onRunFinished(detail, dryRun)
          return
        }
      } catch {
        // Keep polling until terminal status
      }
      const keepGoing = await waitForGroup(groupId, gen, runPollMs)
      if (!keepGoing) return
    }

    if (isCurrent(groupId, gen)) {
      clearGroupNotice(groupId)
      callbacks.onNotify(`Run ${runId.slice(0, 11)} 仍在后台执行，可稍后在运行记录中查看`, 'info')
    }
  }

  onBeforeUnmount(() => {
    stopAll()
  })

  return {
    activePollNotice,
    activeGroupCount: computed(() => Object.keys(notices.value).length),
    pollActionAndRun,
    cancelGroup,
    stopAll,
  }
}
