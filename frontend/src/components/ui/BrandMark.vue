<template>
  <svg
    class="brand-mark-svg"
    :width="size"
    :height="size"
    viewBox="0 0 48 48"
    fill="none"
    aria-hidden="true"
  >
    <defs>
      <filter :id="shadowId" x="-30%" y="-30%" width="160%" height="160%">
        <feDropShadow dx="0" dy="2" stdDeviation="3" flood-color="#000000" flood-opacity="0.2" />
      </filter>
      <linearGradient :id="grad1Id" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" class="bm-stop bm-stop--primary" />
        <stop offset="100%" class="bm-stop bm-stop--deep" />
      </linearGradient>
      <linearGradient :id="grad2Id" x1="0%" y1="100%" x2="100%" y2="0%">
        <stop offset="0%" class="bm-stop bm-stop--deep" />
        <stop offset="100%" class="bm-stop bm-stop--ink" />
      </linearGradient>
      <linearGradient :id="gradTailId" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" class="bm-stop bm-stop--primary" />
        <stop offset="100%" class="bm-stop bm-stop--ink" />
      </linearGradient>
    </defs>
    <g :filter="`url(#${shadowId})`" transform="translate(24, 24) scale(0.82) translate(-24, -24)">
      <path d="M 24 42 A 18 18 0 1 0 11.27 11.27 A 22 22 0 1 1 24 42 Z" :fill="`url(#${grad2Id})`" opacity="0.95" />
      <path d="M 24 6 A 18 18 0 1 0 36.73 36.73 A 22 22 0 1 1 24 6 Z" :fill="`url(#${grad1Id})`" opacity="0.95" />
      <path d="M 22 26 C 28 26 38 34 44 44 C 38 40 30 32 24 30 C 22 29 20 27 22 26 Z" :fill="`url(#${gradTailId})`" opacity="0.95" />
    </g>
  </svg>
</template>

<script lang="ts">
let brandMarkUid = 0
</script>

<script setup lang="ts">
withDefaults(defineProps<{
  size?: number
}>(), {
  size: 34,
})

const id = ++brandMarkUid
const shadowId = `qq-bm-shadow-${id}`
const grad1Id = `qq-bm-g1-${id}`
const grad2Id = `qq-bm-g2-${id}`
const gradTailId = `qq-bm-tail-${id}`
</script>

<style scoped>
.brand-mark-svg {
  display: block;
  flex-shrink: 0;
}

.bm-stop {
  transition: stop-color var(--qq-transition-slow);
}

.bm-stop--primary {
  stop-color: var(--qq-active-domain, var(--qq-primary));
}

.bm-stop--deep {
  stop-color: var(--qq-active-domain-deep, var(--qq-cyan));
}

.bm-stop--ink {
  stop-color: var(--qq-active-domain-ink, var(--qq-primary-ink));
}

@media (prefers-reduced-motion: reduce) {
  .bm-stop {
    transition: none;
  }
}
</style>

<style>
html[data-motion="reduced"] .brand-mark-svg .bm-stop {
  transition: none;
}
</style>
