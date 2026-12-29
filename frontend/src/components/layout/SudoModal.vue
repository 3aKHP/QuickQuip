<template>
  <Teleport to="body">
    <Transition name="sudo-modal-fade">
      <div
        v-if="sudoModalOpen"
        class="sudo-overlay"
        role="dialog"
        aria-modal="true"
        aria-labelledby="sudo-modal-title"
        @click.self="handleCancel"
        @keydown.esc.prevent="handleCancel"
      >
        <div class="sudo-dialog">
          <div class="sudo-dialog__head">
            <span class="sudo-dialog__icon" aria-hidden="true">
              <UiIcon name="ShieldCheck" :size="18" />
            </span>
            <div class="sudo-dialog__titles">
              <h3 id="sudo-modal-title">需要 Sudo 验证</h3>
              <p>输入认证器中的 6 位 TOTP 动态码以临时解锁高权限操作。</p>
            </div>
            <UiButton
              size="sm"
              variant="ghost"
              icon="X"
              aria-label="取消 Sudo 验证"
              :disabled="sudoSubmitting"
              @click="handleCancel"
            />
          </div>

          <form class="sudo-dialog__form" @submit.prevent="handleSubmit">
            <label class="sudo-dialog__label" for="sudo-totp-input">TOTP 验证码</label>
            <input
              id="sudo-totp-input"
              ref="inputRef"
              v-model="code"
              type="text"
              inputmode="numeric"
              autocomplete="one-time-code"
              maxlength="12"
              placeholder="输入 6 位数字验证码"
              class="sudo-dialog__input"
              :disabled="sudoSubmitting"
            />
            <p class="sudo-dialog__hint">
              验证通过后，本会话将在有效期内自动放行高危操作，并继续执行刚才的请求。
            </p>
            <p v-if="displayError" class="sudo-dialog__error" role="alert">
              {{ displayError }}
            </p>
            <div class="sudo-dialog__actions">
              <UiButton
                type="button"
                variant="ghost"
                :disabled="sudoSubmitting"
                @click="handleCancel"
              >
                取消
              </UiButton>
              <UiButton
                type="submit"
                variant="primary"
                icon="ShieldCheck"
                :loading="sudoSubmitting"
                :disabled="!code.trim() || retryCountdown > 0"
              >
                {{ retryCountdown > 0 ? `请等待 ${retryCountdown}s` : '验证并继续' }}
              </UiButton>
            </div>
          </form>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import UiButton from '../ui/UiButton.vue'
import UiIcon from '../ui/UiIcon.vue'
import { useSudo } from '../../composables/useSudo'

const {
  sudoModalOpen,
  sudoSubmitting,
  sudoModalError,
  sudoModalRetryAfter,
  submitSudoCode,
  cancelSudoModal,
} = useSudo()

const code = ref('')
const inputRef = ref<HTMLInputElement | null>(null)
const retryCountdown = ref(0)
let retryTimer: ReturnType<typeof setInterval> | null = null

function stopRetryTimer() {
  if (retryTimer !== null) {
    clearInterval(retryTimer)
    retryTimer = null
  }
}

const displayError = computed(() => {
  if (retryCountdown.value > 0) {
    return `验证尝试过于频繁，请在 ${retryCountdown.value} 秒后重试。`
  }
  return sudoModalError.value
})

watch(sudoModalRetryAfter, (seconds) => {
  stopRetryTimer()
  const initial = typeof seconds === 'number' && seconds > 0 ? Math.ceil(seconds) : 0
  retryCountdown.value = initial
  if (initial > 0) {
    retryTimer = setInterval(() => {
      retryCountdown.value = Math.max(0, retryCountdown.value - 1)
      if (retryCountdown.value <= 0) {
        stopRetryTimer()
      }
    }, 1000)
  }
})

watch(sudoModalOpen, async (open) => {
  if (!open) {
    stopRetryTimer()
    retryCountdown.value = 0
    return
  }
  code.value = ''
  await nextTick()
  inputRef.value?.focus()
})

onBeforeUnmount(stopRetryTimer)

async function handleSubmit() {
  const ok = await submitSudoCode(code.value)
  if (!ok && sudoModalOpen.value) {
    code.value = ''
    await nextTick()
    inputRef.value?.focus()
  }
}

function handleCancel() {
  if (sudoSubmitting.value) return
  code.value = ''
  cancelSudoModal()
}
</script>

<style scoped>
.sudo-overlay {
  position: fixed;
  inset: 0;
  z-index: calc(var(--qq-z-toast, 200) - 5);
  display: grid;
  place-items: center;
  padding: var(--qq-gap-md);
  background: rgba(8, 16, 28, 0.56);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
}

.sudo-dialog {
  width: min(100%, 420px);
  padding: var(--qq-gap-lg);
  border: 1px solid var(--qq-shell-glass-border, var(--qq-border));
  border-radius: var(--qq-radius-xl, var(--qq-radius-card));
  background:
    linear-gradient(180deg, var(--qq-shell-glass-highlight, transparent), transparent 48%),
    var(--qq-shell-drawer-bg, var(--qq-surface));
  box-shadow: var(--qq-shadow-lg);
  color: var(--qq-text);
}

.sudo-dialog__head {
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr) auto;
  align-items: start;
  gap: var(--qq-gap-sm);
  margin-bottom: var(--qq-gap-md);
}

.sudo-dialog__icon {
  width: 36px;
  height: 36px;
  display: grid;
  place-items: center;
  border-radius: var(--qq-radius-sm);
  background: var(--qq-primary-soft);
  color: var(--qq-primary-ink, var(--qq-primary));
}

.sudo-dialog__titles h3 {
  margin: 0 0 4px;
  font-size: var(--qq-text-md);
  font-weight: 600;
  color: var(--qq-text);
}

.sudo-dialog__titles p {
  margin: 0;
  font-size: var(--qq-text-xs);
  line-height: 1.5;
  color: var(--qq-text-muted);
}

.sudo-dialog__form {
  display: flex;
  flex-direction: column;
  gap: var(--qq-gap-sm);
}

.sudo-dialog__label {
  font-size: var(--qq-text-xs);
  font-weight: 600;
  color: var(--qq-text-muted);
}

.sudo-dialog__input {
  width: 100%;
  height: 44px;
  padding: 0 12px;
  border: 1px solid var(--qq-border);
  border-radius: var(--qq-radius-md, var(--qq-radius-sm));
  background: var(--qq-surface-strong);
  color: var(--qq-text);
  font-family: var(--qq-font-mono);
  font-size: var(--qq-text-md);
  letter-spacing: 0.16em;
}

.sudo-dialog__input:focus {
  outline: none;
  border-color: var(--qq-primary);
  box-shadow: 0 0 0 3px var(--qq-primary-soft);
}

.sudo-dialog__hint {
  margin: 0;
  font-size: var(--qq-text-xs);
  line-height: 1.5;
  color: var(--qq-text-muted);
}

.sudo-dialog__error {
  margin: 0;
  padding: 8px 10px;
  border: 1px solid var(--qq-danger-border);
  border-radius: var(--qq-radius-sm);
  background: var(--qq-danger-soft);
  color: var(--qq-danger);
  font-size: var(--qq-text-xs);
}

.sudo-dialog__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--qq-gap-sm);
  margin-top: var(--qq-gap-xs);
}

.sudo-modal-fade-enter-active,
.sudo-modal-fade-leave-active {
  transition: opacity 160ms var(--qq-ease-out);
}

.sudo-modal-fade-enter-from,
.sudo-modal-fade-leave-to {
  opacity: 0;
}
</style>
