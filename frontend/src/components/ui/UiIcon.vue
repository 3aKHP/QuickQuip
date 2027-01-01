<template>
  <component
    :is="resolved"
    :size="size"
    :stroke-width="strokeWidth"
    :class="motion ? `qq-ico qq-ico--${motion}` : undefined"
  />
</template>

<script setup lang="ts">
import {
  ChartColumn, ToggleLeft, Users, Brain, FileText, MessageCircle,
  Drama, BookUser, SlidersHorizontal, Zap, BookOpen, Newspaper,
  Settings, Stethoscope, Server, Clock, ShieldCheck, Coins, Swords,
  LoaderCircle, CircleX, Info, LogOut, Menu, Bot, Sun, Moon, ChevronRight,
  Search, Plus, Trash, Pencil, RotateCw, Upload, ExternalLink,
  Check, X, ChevronDown, FolderOpen, Lock, RefreshCw, LayoutDashboard,
  MessagesSquare, BrainCircuit, ServerCog, Gamepad2, Gauge, Network,
  Cloud, ArrowRight, ChevronUp, Send, FileCode, ListChecks,
  TriangleAlert, Play, Save, ChevronLeft, Download, Sparkles,
  BellRing, Radar, Wrench, ListTree, Eraser, Activity,
  CalendarRange, CalendarDays, Copy, MousePointerClick, ShieldAlert,
  Quote, ZapOff, AlarmClock, Mail, Layers, Image, CircleQuestionMark,
  Database, Hourglass, RotateCcwClock, Pause,
  Route, Palette, Power, MessageSquare, CalendarClock, Rocket,
  ArrowLeftRight, Boxes, RotateCcw, ArrowUp, ArrowDown, GitCompareArrows,
  Tag, ArrowUpRight, ListPlus, Smile, Pin, Ban, ContactRound, MoonStar
} from '@lucide/vue'
import { computed } from 'vue'
import type { Component } from 'vue'

type IconName =
  | 'BarChart3' | 'ToggleLeft' | 'Users' | 'Brain' | 'FileText'
  | 'MessageCircle' | 'Drama' | 'BookUser' | 'SlidersHorizontal'
  | 'Zap' | 'BookOpen' | 'Newspaper' | 'Settings' | 'Stethoscope'
  | 'Server' | 'Clock' | 'ShieldCheck' | 'Coins' | 'Swords'
  | 'Loader2' | 'CircleX' | 'Info' | 'LogOut' | 'Menu' | 'Bot'
  | 'Sun' | 'Moon' | 'ChevronRight' | 'Search' | 'Plus' | 'Trash2'
  | 'Pencil' | 'RotateCw' | 'Upload' | 'ExternalLink' | 'Check'
  | 'X' | 'ChevronDown' | 'FolderOpen' | 'Lock' | 'RefreshCw'
  | 'LayoutDashboard' | 'MessagesSquare' | 'BrainCircuit' | 'ServerCog'
  | 'Gamepad2' | 'Gauge' | 'Network' | 'Cloud' | 'ArrowRight'
  | 'ChevronUp' | 'Send' | 'FileCode' | 'ListChecks' | 'AlertTriangle'
  | 'Play' | 'Save' | 'ChevronLeft' | 'Download' | 'Sparkles'
  | 'BellRing' | 'Radar' | 'Wrench' | 'ListTree' | 'Eraser' | 'Activity'
  | 'CalendarRange' | 'CalendarDays' | 'Copy' | 'MousePointerClick' | 'ShieldAlert'
  | 'Quote' | 'ZapOff' | 'AlarmClock' | 'Mail' | 'Layers' | 'Image' | 'CircleHelp'
  | 'Database' | 'Hourglass' | 'History' | 'Pause'
  | 'Route' | 'Palette' | 'Power' | 'MessageSquare' | 'CalendarClock' | 'Rocket'
  | 'ArrowLeftRight' | 'Boxes' | 'RotateCcw' | 'ArrowUp' | 'ArrowDown' | 'GitCompareArrows'
  | 'Tag' | 'ArrowUpRight' | 'ListPlus' | 'Smile' | 'Pin' | 'Ban' | 'ContactRound' | 'MoonStar'

const ICON_MAP: Record<IconName, Component> = {
  BarChart3: ChartColumn, ToggleLeft, Users, Brain, FileText,
  MessageCircle, Drama, BookUser, SlidersHorizontal,
  Zap, BookOpen, Newspaper, Settings, Stethoscope,
  Server, Clock, ShieldCheck, Coins, Swords,
  Loader2: LoaderCircle, CircleX, Info, LogOut, Menu, Bot,
  Sun, Moon, ChevronRight, Search, Plus, Trash2: Trash,
  Pencil, RotateCw, Upload, ExternalLink, Check,
  X, ChevronDown, FolderOpen, Lock, RefreshCw, LayoutDashboard,
  MessagesSquare, BrainCircuit, ServerCog, Gamepad2, Gauge, Network,
  Cloud, ArrowRight, ChevronUp, Send, FileCode, ListChecks,
  AlertTriangle: TriangleAlert, Play, Save, ChevronLeft, Download, Sparkles,
  BellRing, Radar, Wrench, ListTree, Eraser, Activity,
  CalendarRange, CalendarDays, Copy, MousePointerClick, ShieldAlert,
  Quote, ZapOff, AlarmClock, Mail, Layers, Image, CircleHelp: CircleQuestionMark,
  Database, Hourglass, History: RotateCcwClock, Pause,
  Route, Palette, Power, MessageSquare, CalendarClock, Rocket,
  ArrowLeftRight, Boxes, RotateCcw, ArrowUp, ArrowDown, GitCompareArrows,
  Tag, ArrowUpRight, ListPlus, Smile, Pin, Ban, ContactRound, MoonStar,
}

const props = defineProps<{
  name: IconName | string
  size?: number
  strokeWidth?: number
  /** 微动效：父级 hover 时触发（spin 旋转 / nudge 前移），见 transitions.css */
  motion?: 'spin' | 'nudge'
}>()

const resolved = computed(() => {
  const c = ICON_MAP[props.name as IconName]
  return c || Info
})
</script>
